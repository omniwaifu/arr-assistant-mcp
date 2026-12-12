"""Exercise confirmation on all three legacy entry points, with isolated transports."""

import json
from functools import partial

import httpx
import pytest
from fastmcp import Client

from arr_assistant_mcp import client, main
from arr_assistant_mcp.client import ArrError, MediaServerAPI
from arr_assistant_mcp.config import ServerConfig


@pytest.fixture
async def adds(arr, monkeypatch):
    arr.config.confirm_adds = True
    arr.config.sonarr_quality_profile_id = 6
    arr.writes = []
    arr.reply = None
    arr.before_return = None
    for name, idx, path in (("radarr", 1, "/movies"), ("sonarr", 6, "/shows")):
        arr.routes[f"{name}/rootfolder"] = [{"id": 3, "path": path, "accessible": True}]
        arr.routes[f"{name}/qualityprofile/{idx}"] = {
            "id": idx,
            "name": f"Profile {idx}",
            "upgradeAllowed": True,
        }
    arr.routes.update(
        {
            "radarr/movie": [],
            "sonarr/series": [],
            "radarr/movie/lookup/tmdb": {"tmdbId": 57, "title": "Film", "year": 2012},
            "sonarr/series/lookup": [{"tvdbId": 31, "title": "Series", "year": 2010}],
        }
    )

    async def handle(request: httpx.Request):
        if request.method == "GET":
            response = await arr.handle(request)
            if arr.before_return:
                arr.before_return(request.url.path)
            return response
        assert request.method == "POST"
        payload = json.loads(request.content)
        name, path = request.url.path.lstrip("/").split("/api/v3/")
        assert (name, path) in [("radarr", "movie"), ("sonarr", "series")]
        assert request.headers["X-Api-Key"] == arr.config.api_key(name)
        arr.writes.append((name, payload))
        if isinstance(arr.reply, Exception):
            raise arr.reply
        if arr.reply is not None:
            return arr.reply
        return httpx.Response(201, json={"id": 93, **payload})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        monkeypatch.setattr(client, "MediaServerAPI", partial(MediaServerAPI, client=mock))
        yield arr


@pytest.mark.parametrize(
    "tool,args,name,profile,root,lookup",
    [
        ("add_movie_by_id", {"tmdb_id": 57}, "radarr", 1, "/movies", {"tmdbId": "57"}),
        (
            "add_show_by_tvdb_id",
            {"tvdb_id": 31, "title": "Alias"},
            "sonarr",
            6,
            "/shows",
            {"term": "tvdb:31"},
        ),
        (
            "search_and_add_show",
            {"description": "Series", "auto_add": True},
            "sonarr",
            6,
            "/shows",
            {"term": "Series"},
        ),
    ],
)
async def test_confirm_adds_applies_to_every_mcp_entry_point(
    adds, tool, args, name, profile, root, lookup
):
    async with Client(main.mcp) as app:

        async def send(arguments):
            data = (await app.call_tool(tool, arguments)).structured_content
            return data.get("auto_add_result", data)

        result = await send(args)
        assert result["status"] == "preview" and not result["success"]
        assert result["expires_in_seconds"] == 300 and not adds.writes
        selection = result["selection"]
        assert selection["service"] == name and selection["profile_name"] == f"Profile {profile}"
        assert selection["title"] == ("Film" if name == "radarr" else "Series")
        assert selection["root_folder"] == root
        path = "radarr/movie/lookup/tmdb" if name == "radarr" else "sonarr/series/lookup"
        assert adds.calls[path] == lookup
        confirmed = {**args, "confirmation_token": result["confirmation_token"]}
        response = await send(confirmed)
        assert response["success"] and response["media_id"] == 93 and response["status"] == "added"
        assert not response["confirmation_token"] and response["selection"] == selection
        assert (await send(confirmed))["status"] == "blocked"
    assert len(adds.writes) == 1
    actual, payload = adds.writes[0]
    assert actual == name and payload["qualityProfileId"] == profile
    assert payload["title"] == selection["title"] and payload["rootFolderPath"] == root
    assert payload["monitored"] and list(payload["addOptions"].values()) == [True]


async def test_automatic_root_selection_skips_offline_mounts_and_rechecks_on_approval(adds):
    roots = adds.routes["radarr/rootfolder"]
    roots.insert(0, {"path": "/offline", "accessible": False})
    preview = await main.add_movie_by_id(57)
    assert preview.selection and preview.selection.root_folder == "/movies"
    assert preview.confirmation_token
    roots[0]["accessible"] = True
    with pytest.raises(ValueError, match="stale"):
        await main.add_movie_by_id(57, confirmation_token=preview.confirmation_token)
    assert not adds.writes


async def test_explicit_offline_folder_never_redirects_to_another_mount(adds):
    adds.routes["sonarr/rootfolder"].append({"path": "/offline", "accessible": False})
    with pytest.raises(ArrError, match="accessible root folder"):
        await main.add_show_by_tvdb_id(31, "Series", root_folder="/offline")
    assert not adds.writes


async def test_existing_media_and_race_on_confirmation_are_blocked(adds):
    token = (await main.add_movie_by_id(57)).confirmation_token

    def concurrent_add(path):
        if path.endswith("/movie/lookup/tmdb"):
            adds.routes["radarr/movie"] = [{"id": 1, "tmdbId": 57, "title": "Film"}]

    adds.before_return = concurrent_add
    result = await main.add_movie_by_id(57, confirmation_token=token)
    assert result.status == "blocked" and "during" in result.message
    adds.calls.clear()
    assert (await main.add_movie_by_id(57)).status == "blocked"
    assert list(adds.calls) == ["radarr/movie"] and not adds.writes
    adds.before_return = None
    adds.routes["radarr/movie"] = []
    with pytest.raises(ValueError, match="stale"):
        await main.add_movie_by_id(57, confirmation_token=token)


@pytest.mark.parametrize(
    "target,change",
    [
        ("profile", {"name": "Different"}),
        ("movie", {"tmdbId": 58}),
        ("movie", {"tmdbId": True}),
        ("movie", {"title": "Remake"}),
        ("movie", {"title": " "}),
        ("movie", {"year": 2020}),
        ("root", {"path": "/other"}),
        ("root", {"accessible": False}),
    ],
)
async def test_changed_plan_or_unknown_catalog_is_never_submitted(adds, target, change):
    token = (await main.add_movie_by_id(57)).confirmation_token
    data = {
        "profile": adds.routes["radarr/qualityprofile/1"],
        "movie": adds.routes["radarr/movie/lookup/tmdb"],
        "root": adds.routes["radarr/rootfolder"][0],
    }[target]
    data.update(change)
    with pytest.raises((ArrError, ValueError)):
        await main.add_movie_by_id(57, confirmation_token=token)
    assert not adds.writes


async def test_changed_search_does_not_leave_a_reusable_approval(adds):
    result = await main.search_and_add_show("Title", True)
    assert result.auto_add_result and result.auto_add_result.confirmation_token
    token = result.auto_add_result.confirmation_token
    adds.routes["sonarr/series/lookup"].append({"tvdbId": 32, "title": "Another"})
    result = await main.search_and_add_show("Title", True, confirmation_token=token)
    assert result.auto_add_result and not result.auto_add_result.success
    adds.routes["sonarr/series/lookup"].pop()
    with pytest.raises(ValueError, match="stale"):
        await main.search_and_add_show("Title", True, confirmation_token=token)
    assert not adds.writes


async def test_auto_add_cannot_authorize_a_different_tool_or_query(adds):
    for use_direct in (True, False):
        result = await main.search_and_add_show("Title", True)
        assert result.auto_add_result
        token = result.auto_add_result.confirmation_token
        with pytest.raises(ValueError, match="stale"):
            if use_direct:
                await main.add_show_by_tvdb_id(31, "Series", confirmation_token=token)
            else:
                await main.search_and_add_show("Alias", True, confirmation_token=token)
    assert not adds.writes


@pytest.mark.parametrize(
    "reply,expected",
    [
        (httpx.Response(201, json={"id": 1, "tmdbId": 58}), "unconfirmed"),
        (httpx.Response(201, json={"id": False}), "unconfirmed"),
        (httpx.Response(201, json={}), "unconfirmed"),
        (httpx.Response(400, text="hidden"), "rejected"),
        (httpx.Response(504, text="hidden"), "unconfirmed"),
        (httpx.ReadTimeout("hidden"), "unconfirmed"),
    ],
)
async def test_failed_adds_have_no_automatic_replay(adds, reply, expected):
    adds.reply = reply
    token = (await main.add_movie_by_id(57)).confirmation_token
    result = await main.add_movie_by_id(57, confirmation_token=token)
    assert result.status == expected and not result.success and "hidden" not in result.message
    assert len(adds.writes) == 1
    assert (await main.add_movie_by_id(57)).status == (
        "preview" if expected == "rejected" else "blocked"
    )


async def test_stale_token_is_not_a_legacy_immediate_add(adds):
    token = (await main.add_movie_by_id(57)).confirmation_token
    adds.config.confirm_adds = False
    with pytest.raises(ValueError, match="disabled"):
        await main.add_movie_by_id(57, confirmation_token=token)
    assert not adds.writes


async def test_read_only_show_search_works_without_any_add_tool(adds):
    adds.config.read_only = True
    async with Client(main.create_server(read_only=True)) as app:
        data = (await app.call_tool("search_shows", {"title": "Series"})).structured_content
        assert data["results"][0]["tvdb_id"] == 31 and not data["auto_add_requested"]
        invalid = await app.call_tool(
            "search_shows", {"title": "Series", "auto_add": True}, raise_on_error=False
        )
        assert invalid.is_error
    assert not adds.writes
    with pytest.raises(ArrError, match="read-only"):
        await main.add_movie_by_id(57)


def test_add_confirmation_environment_rejects_typos(monkeypatch):
    assert not ServerConfig.from_env().confirm_adds
    monkeypatch.setenv("ARR_MCP_CONFIRM_ADDS", "1")
    assert ServerConfig.from_env().confirm_adds
    monkeypatch.setenv("ARR_MCP_CONFIRM_ADDS", "yes")
    with pytest.raises(ValueError, match="ARR_MCP_CONFIRM_ADDS"):
        ServerConfig.from_env()
