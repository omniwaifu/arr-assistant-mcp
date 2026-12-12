"""MCP confirmation, preflight, write payloads and post-write verification."""

import asyncio
import json
from functools import partial

import httpx
import pytest
from fastmcp import Client

from arr_assistant_mcp import client, confirmation, main
from arr_assistant_mcp.client import ArrError, MediaServerAPI
from arr_assistant_mcp.library import Movie


@pytest.fixture
async def changes(arr, monkeypatch):
    """Simulate only the four permitted mutation routes. All other requests must be GETs."""
    series = {"id": 7, "tvdbId": 700, "title": "Series", "qualityProfileId": 3, "monitored": True}
    arr.routes["sonarr/series/7"] = series
    arr.routes["sonarr/episode/9"] = {
        "id": 9,
        "seriesId": 7,
        "series": series,
        "seasonNumber": 0,
        "episodeNumber": 1,
        "title": "Special",
        "monitored": True,
        "airDateUtc": "2020-01-02T03:04:05Z",
        "hasFile": False,
    }
    arr.routes["radarr/movie/9"] = {
        "id": 9,
        "tmdbId": 999,
        "title": "Movie",
        "monitored": True,
        "isAvailable": True,
        "hasFile": False,
        "qualityProfileId": 3,
    }
    for service in ("radarr", "sonarr"):
        arr.routes[f"{service}/command"] = []
        arr.routes[f"{service}/queue/details"] = []
        for profile_id in (3, 4, 6):
            arr.routes[f"{service}/qualityprofile/{profile_id}"] = {
                "id": profile_id,
                "name": f"Profile {profile_id}",
                "upgradeAllowed": True,
            }
    arr.writes = []
    arr.write_response = None
    arr.skip_update = False

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return await arr.handle(request)
        assert request.url.host == "media.test"
        service, path = request.url.path.lstrip("/").split("/api/v3/")
        assert request.headers["X-Api-Key"] == arr.config.api_key(service)
        assert "sensitive-" not in str(request.url)
        body = json.loads(request.content)
        arr.writes.append((request.method, service, path, body))
        if isinstance(arr.write_response, Exception):
            raise arr.write_response
        if arr.write_response is not None:
            return arr.write_response
        if path == "command":
            assert request.method == "POST"
            receipt = {
                "id": 321,
                "name": body["name"],
                "status": "queued",
                "result": "unknown",
                "body": body,
                "queued": "2026-01-10T00:00:00Z",
            }
            arr.routes[f"{service}/command/321"] = {
                **receipt,
                "status": "completed",
                "result": "successful",
                "message": "No results https://private/ sensitive-radarr-key",
                "exception": "private",
                "body": {"secret": "private"},
            }
            return httpx.Response(201, json=receipt)
        assert request.method == "PUT"
        key, route = {
            ("radarr", "movie/editor"): ("movieIds", "radarr/movie/9"),
            ("sonarr", "series/editor"): ("seriesIds", "sonarr/series/7"),
            ("sonarr", "episode/monitor"): ("episodeIds", "sonarr/episode/9"),
        }[(service, path)]
        assert body[key] == [arr.routes[route]["id"]]
        if not arr.skip_update:
            arr.routes[route].update({k: v for k, v in body.items() if k != key})
        return httpx.Response(202, json=[{"untrusted": "hidden"}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        monkeypatch.setattr(client, "MediaServerAPI", partial(MediaServerAPI, client=mock))
        yield arr


@pytest.mark.parametrize(
    ("tool", "args", "service", "path", "payload"),
    [
        (
            "set_monitoring",
            {"movie_id": 9, "monitored": False},
            "radarr",
            "movie/editor",
            {"movieIds": [9], "monitored": False},
        ),
        (
            "set_monitoring",
            {"episode_id": 9, "monitored": False},
            "sonarr",
            "episode/monitor",
            {"episodeIds": [9], "monitored": False},
        ),
        (
            "set_monitoring",
            {"series_id": 7, "monitored": False},
            "sonarr",
            "series/editor",
            {"seriesIds": [7], "monitored": False},
        ),
        (
            "set_quality_profile",
            {"movie_id": 9, "quality_profile_id": 6},
            "radarr",
            "movie/editor",
            {"movieIds": [9], "qualityProfileId": 6},
        ),
        (
            "set_quality_profile",
            {"series_id": 7, "quality_profile_id": 4},
            "sonarr",
            "series/editor",
            {"seriesIds": [7], "qualityProfileId": 4},
        ),
    ],
)
async def test_preview_apply_and_repeat_are_scoped_to_one_record(
    changes, tool, args, service, path, payload
):
    async with Client(main.mcp) as mcp:
        preview = (await mcp.call_tool(tool, args)).structured_content
        assert preview["status"] == "preview" and preview["expires_in_seconds"] == 300
        assert preview["target"]["monitored"] and preview["target"]["quality_profile_id"] == 3
        token = preview["confirmation_token"]
        assert token and not changes.writes
        if "quality_profile_id" in args:
            assert preview["profile"]["name"] == f"Profile {args['quality_profile_id']}"
        applied = (
            await mcp.call_tool(tool, {**args, "confirmation_token": token})
        ).structured_content
        assert applied["status"] == "applied" and not applied["confirmation_token"]
        assert applied["target"]["quality_profile_id"] == args.get("quality_profile_id", 3)
        assert applied["target"]["monitored"] is args.get("monitored", True)
        assert "hidden" not in str(applied)
        repeated = (await mcp.call_tool(tool, args)).structured_content
        assert repeated["status"] == "unchanged" and not repeated["confirmation_token"]
    assert changes.writes == [("PUT", service, path, payload)]


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("set_monitoring", {"monitored": True}),
        ("set_monitoring", {"movie_id": True, "monitored": False}),
        ("set_monitoring", {"series_id": 7, "season_number": 1, "monitored": True}),
        ("set_monitoring", {"series_id": 7, "monitored": "true"}),
        ("set_quality_profile", {"series_id": 7, "quality_profile_id": True}),
        ("retry_download", {"episode_id": True}),
        ("add_movie_by_id", {"tmdb_id": True}),
        ("add_show_by_tvdb_id", {"tvdb_id": True, "title": "Test"}),
        ("search_and_add_show", {"description": "Test", "auto_add": 1}),
        ("set_monitoring", {"movie_id": 9, "series_id": 7, "monitored": False}),
        ("set_quality_profile", {"movie_id": 9, "quality_profile_id": 0}),
        (
            "set_quality_profile",
            {"series_id": 7, "quality_profile_id": 3, "confirmation_token": ""},
        ),
        ("retry_download", {"movie_id": 9, "episode_id": 9}),
        ("search_upgrade", {"episode_id": -1}),
        ("get_command_status", {"service": "other", "command_id": 12}),
    ],
)
async def test_invalid_requests_never_reach_arr(changes, tool, args):
    async with Client(main.mcp) as mcp:
        assert (await mcp.call_tool(tool, args, raise_on_error=False)).is_error
    assert not changes.calls and not changes.writes


async def test_confirmation_bound_to_state_target_service_and_requested_value(changes):
    for alteration in ("service", "value", "state", "profile"):
        changes.routes["radarr/movie/9"]["tmdbId"] = 999
        changes.routes["radarr/qualityprofile/4"]["upgradeAllowed"] = True
        preview = await main.set_quality_profile(4, movie_id=9)
        movie_id, series_id, profile_id = 9, None, 4
        if alteration == "service":
            movie_id, series_id = None, 7
        elif alteration == "value":
            profile_id = 6
        elif alteration == "state":
            changes.routes["radarr/movie/9"]["tmdbId"] = 123
        else:
            changes.routes["radarr/qualityprofile/4"]["upgradeAllowed"] = False
        with pytest.raises(ValueError, match="stale"):
            await main.set_quality_profile(
                profile_id, movie_id, series_id, preview.confirmation_token
            )
    assert changes.writes == []


async def test_preview_expires_is_consumed_and_cannot_be_reused(changes, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(confirmation, "monotonic", lambda: now)
    expired = await main.set_monitoring(False, movie_id=9)
    now += confirmation.PREVIEW_SECONDS
    with pytest.raises(ValueError, match="expired"):
        await main.set_monitoring(False, movie_id=9, confirmation_token=expired.confirmation_token)
    ready = await main.set_monitoring(False, movie_id=9)
    await main.set_monitoring(False, movie_id=9, confirmation_token=ready.confirmation_token)
    changes.routes["radarr/movie/9"]["monitored"] = True
    with pytest.raises(ValueError, match="confirmation"):
        await main.set_monitoring(False, movie_id=9, confirmation_token=ready.confirmation_token)
    assert len(changes.writes) == 1


async def test_profile_change_refuses_wrong_profile_and_unknown_current_setting(changes):
    changes.routes["sonarr/qualityprofile/6"]["id"] = 4
    with pytest.raises(ArrError, match="different quality"):
        await main.set_quality_profile(6, series_id=7)
    changes.routes["sonarr/series/7"]["qualityProfileId"] = None
    assert (await main.set_quality_profile(6, series_id=7)).status == "blocked"
    changes.routes["sonarr/series/7"]["monitored"] = None
    assert (await main.set_monitoring(False, series_id=7)).status == "blocked"
    assert not changes.writes


async def test_episode_monitoring_shows_parent_setting_without_changing_it(changes):
    changes.routes["sonarr/series/7"]["monitored"] = False
    changes.routes["sonarr/episode/9"]["monitored"] = False
    plan = await main.set_monitoring(True, episode_id=9)
    assert "parent series" in plan.message
    result = await main.set_monitoring(
        True, episode_id=9, confirmation_token=plan.confirmation_token
    )
    assert result.status == "applied"
    assert not changes.routes["sonarr/series/7"]["monitored"]


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (None, "unconfirmed"),
        (httpx.Response(400, text="sensitive-radarr-key"), "blocked"),
        (httpx.Response(408), "unconfirmed"),
        (httpx.Response(502, text="sensitive-radarr-key"), "unconfirmed"),
        (httpx.ReadTimeout("sensitive-radarr-key"), "unconfirmed"),
    ],
)
async def test_ambiguous_writes_are_never_replayed_or_reported_as_applied(
    changes, response, expected
):
    preview = await main.set_monitoring(False, movie_id=9)
    changes.write_response = response
    changes.skip_update = True
    result = await main.set_monitoring(
        False, movie_id=9, confirmation_token=preview.confirmation_token
    )
    assert result.status == expected and "sensitive" not in str(result)
    assert len(changes.writes) == 1


async def test_read_only_rejects_all_actions_before_preflight_or_transport(changes):
    changes.config.read_only = True
    for call in (
        main.set_monitoring(False, series_id=7),
        main.set_quality_profile(4, movie_id=9),
        main.retry_download(movie_id=9),
        main.search_upgrade(episode_id=9),
    ):
        with pytest.raises(ArrError, match="read-only"):
            await call
    assert changes.calls == {} and not changes.writes


def existing_file(changes, service):
    route, prefix = (
        ("radarr/movie/9", "movie") if service == "radarr" else ("sonarr/episode/9", "episode")
    )
    record = changes.routes[route]
    record.update(
        {
            "hasFile": True,
            f"{prefix}FileId": 18,
            f"{prefix}File": {
                "id": 18,
                "quality": {"quality": {"name": "720p"}},
                "qualityCutoffNotMet": True,
            },
        }
    )
    return record


@pytest.mark.parametrize(
    ("service", "key", "name", "field"),
    [
        ("radarr", "movie_id", "MoviesSearch", "movieIds"),
        ("sonarr", "episode_id", "EpisodeSearch", "episodeIds"),
    ],
)
@pytest.mark.parametrize("tool", ["retry_download", "search_upgrade"])
async def test_search_tools_submit_one_specific_command_and_return_status(
    changes, service, key, name, field, tool
):
    if tool == "search_upgrade":
        existing_file(changes, service)
    async with Client(main.mcp) as mcp:
        preview = (await mcp.call_tool(tool, {key: 9})).structured_content
        assert preview["status"] == "preview" and not changes.writes
        if tool == "search_upgrade":
            assert preview["profile"]["profile_id"] == 3
            assert (
                "replacement" in preview["message"]
                and preview["target"]["file"]["quality"] == "720p"
            )
        result = (
            await mcp.call_tool(tool, {key: 9, "confirmation_token": preview["confirmation_token"]})
        ).structured_content
        assert result["status"] == "submitted" and result["command"]["status"] == "queued"
        assert not result["confirmation_token"]
        command = (
            await mcp.call_tool(
                "get_command_status",
                {"service": service, "command_id": result["command"]["command_id"]},
            )
        ).structured_content
        assert command["status"] == "completed" and command["result"] == "successful"
        assert command["queued_at"] == "2026-01-10T00:00:00Z"
        assert "private" not in str(command) and "sensitive-" not in str(command)
        assert command["message"].startswith("No results")
        assert (await mcp.call_tool(tool, {key: 9})).structured_content["status"] == "blocked"
    assert changes.writes == [("POST", service, "command", {"name": name, field: [9]})]
    param = "movieId" if service == "radarr" else "episodeIds"
    assert changes.calls[f"{service}/queue/details"] == {param: "9"}


@pytest.mark.parametrize(
    ("key", "field", "value"),
    [
        ("movie", "monitored", False),
        ("movie", "isAvailable", None),
        ("movie", "isAvailable", False),
        ("movie", "hasFile", True),
        ("movie", "hasFile", None),
        ("movie", "movieFileId", 42),
        ("movie", "movieFile", {"id": 42}),
        ("movie", "movieFileId", -1),
        ("movie", "movieFileId", "0"),
        ("movie", "hasFile", "false"),
        ("episode", "monitored", False),
        ("episode", "airDateUtc", "2099-03-04T00:00:00Z"),
        ("episode", "airDateUtc", None),
        ("episode", "hasFile", True),
        ("episode", "episodeFileId", 42),
        ("episode", "episodeFile", {"id": 42}),
        ("episode", "series", {"id": 7, "monitored": False}),
    ],
)
async def test_retry_requires_a_missing_available_monitored_item(changes, key, field, value):
    if key == "movie":
        changes.routes["radarr/movie/9"][field] = value
        result = await main.retry_download(movie_id=9)
    else:
        changes.routes["sonarr/episode/9"][field] = value
        result = await main.retry_download(episode_id=9)
    assert result.status == "blocked" and result.confirmation_token is None
    assert not changes.writes and len(changes.calls) == 1


@pytest.mark.parametrize(
    "problem", ["no_file", "met", "unknown", "disabled", "no_profile", "no_file_id"]
)
async def test_upgrade_rechecks_file_and_profile(changes, problem):
    if problem != "no_file":
        row = existing_file(changes, "radarr")
        if problem == "disabled":
            changes.routes["radarr/qualityprofile/3"]["upgradeAllowed"] = False
        elif problem == "no_profile":
            row["qualityProfileId"] = None
        elif problem == "no_file_id":
            del row["movieFileId"]
            del row["movieFile"]["id"]
        else:
            row["movieFile"]["qualityCutoffNotMet"] = False if problem == "met" else None
    result = await main.search_upgrade(movie_id=9)
    assert result.status == "blocked" and not result.confirmation_token and not changes.writes


@pytest.mark.parametrize("date", [None, "2099-01-01T00:00:00Z"])
async def test_an_existing_file_does_not_prove_an_episode_has_aired(changes, date):
    row = existing_file(changes, "sonarr")
    row["airDateUtc"] = date
    result = await main.search_upgrade(episode_id=9)
    assert result.status == "blocked" and not result.confirmation_token and not changes.writes


async def test_inconsistent_file_evidence_prevents_using_an_earlier_preview(changes):
    plan = await main.retry_download(movie_id=9)
    changes.routes["radarr/movie/9"]["movieFileId"] = 123
    result = await main.retry_download(movie_id=9, confirmation_token=plan.confirmation_token)
    assert result.status == "blocked" and isinstance(result.target, Movie)
    assert result.target.has_file is None
    assert not changes.writes


@pytest.mark.parametrize(
    "event",
    [
        {"name": "EpisodeSearch", "status": "queued", "body": {"episodeIds": [2, 9]}},
        {"name": "SeriesSearch", "status": "started", "body": {"seriesId": 7}},
        {"name": "SeasonSearch", "status": "started", "body": {"seriesId": 7, "seasonNumber": 0}},
        {"name": "MissingEpisodeSearch", "status": "started", "body": {}},
        {"name": "EpisodeSearch", "status": "started"},
        {"name": "EpisodeSearch", "status": "queued", "body": {"episodeIds": ["9"]}},
        {"name": "SeriesSearch", "status": "started", "body": {"seriesId": "7"}},
        {"name": "SeasonSearch", "status": "started", "body": {"seriesId": 7, "seasonNumber": "0"}},
    ],
)
async def test_retry_rechecks_active_commands_after_preview(changes, event):
    changes.routes["sonarr/command"] = [
        {"name": "EpisodeSearch", "status": "completed", "body": {"episodeIds": [9]}},
        {"name": "EpisodeSearch", "status": "started", "body": {"episodeIds": [5]}},
        {"name": "SeriesSearch", "status": "queued", "body": {"seriesId": 3}},
        {"name": "SeasonSearch", "status": "started", "body": {"seriesId": 7, "seasonNumber": 1}},
        {"name": "RefreshSeries", "status": "started"},
    ]
    plan = await main.retry_download(episode_id=9)
    assert plan.status == "preview"
    changes.routes["sonarr/command"].append(event)
    result = await main.retry_download(episode_id=9, confirmation_token=plan.confirmation_token)
    assert result.status == "blocked" and not changes.writes


async def test_movie_command_guard_and_import_block_never_remove_downloads(changes):
    changes.routes["radarr/command"] = [
        {"name": "MoviesSearch", "status": "queued", "body": {"movieIds": [9]}}
    ]
    assert (await main.retry_download(movie_id=9)).status == "blocked"
    changes.routes["radarr/command"][0]["body"]["movieIds"] = [11]
    plan = await main.retry_download(movie_id=9)
    assert plan.status == "preview"
    changes.routes["radarr/queue/details"] = [
        {"movieId": 9, "trackedDownloadState": "importBlocked"}
    ]
    after = await main.retry_download(movie_id=9, confirmation_token=plan.confirmation_token)
    assert after.status == "blocked" and "queue" in after.message
    assert not changes.writes


@pytest.mark.parametrize(
    "data",
    [
        httpx.ReadTimeout("private"),
        httpx.Response(408),
        httpx.Response(503, text="private"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={"id": 2, "name": "Other"}),
        httpx.Response(200, json={"id": 2, "name": "MoviesSearch", "body": {"movieIds": [3]}}),
        httpx.Response(200, json={"id": 2, "name": "MoviesSearch", "status": {"private": 1}}),
    ],
)
async def test_uncertain_command_does_not_trigger_a_second_post(changes, data):
    plan = await main.retry_download(movie_id=9)
    changes.write_response = data
    result = await main.retry_download(movie_id=9, confirmation_token=plan.confirmation_token)
    assert result.status == "unconfirmed" and "private" not in str(result)
    assert (await main.retry_download(movie_id=9)).status == "blocked"
    assert len(changes.writes) == 1


async def test_queue_or_command_failure_never_allows_a_blind_search(changes):
    changes.routes["radarr/queue/details"] = [{}]
    assert (await main.retry_download(movie_id=9)).status == "blocked"
    for endpoint in ("queue/details", "command"):
        changes.routes["radarr/queue/details"] = []
        changes.routes[f"radarr/{endpoint}"] = httpx.Response(503)
        with pytest.raises(ArrError, match="503"):
            await main.retry_download(movie_id=9)
    assert not changes.writes


async def test_concurrent_previews_cannot_race_to_post_two_searches(changes, monkeypatch):
    first = await main.retry_download(movie_id=9)
    other = await main.retry_download(movie_id=9)
    started = asyncio.Event()
    release = asyncio.Event()
    update = MediaServerAPI.update

    async def slow_update(self, service, path, payload):
        started.set()
        await release.wait()
        return await update(self, service, path, payload)

    monkeypatch.setattr(MediaServerAPI, "update", slow_update)
    async with asyncio.timeout(5):
        request = asyncio.create_task(
            main.retry_download(movie_id=9, confirmation_token=first.confirmation_token)
        )
        await started.wait()
        try:
            with pytest.raises(ValueError, match="in progress"):
                await main.retry_download(movie_id=9, confirmation_token=other.confirmation_token)
        finally:
            release.set()
        assert (await request).status == "submitted"
    assert len(changes.writes) == 1


async def test_command_status_checks_local_id_and_ignores_exception_fields(changes):
    changes.routes["sonarr/command/4"] = {
        "id": 3,
        "name": "EpisodeSearch",
        "status": "failed",
        "exception": "private",
    }
    with pytest.raises(ArrError, match="different command"):
        await main.get_command_status("sonarr", 4)
    changes.routes["sonarr/command/4"]["id"] = 4
    result = await main.get_command_status("sonarr", 4)
    assert result.status == "failed" and "private" not in str(result)


async def test_explicit_rejection_allows_a_new_preview_but_consumes_original(changes):
    plan = await main.retry_download(movie_id=9)
    changes.write_response = httpx.Response(400, json={"errorMessage": "private"})
    result = await main.retry_download(movie_id=9, confirmation_token=plan.confirmation_token)
    assert result.status == "blocked" and "private" not in result.message
    assert (await main.retry_download(movie_id=9)).status == "preview"
    with pytest.raises(ValueError, match="confirmation"):
        await main.retry_download(movie_id=9, confirmation_token=plan.confirmation_token)
    assert len(changes.writes) == 1


async def test_blocked_confirmation_cannot_run_after_the_queue_clears(changes):
    preview = await main.retry_download(movie_id=9)
    changes.routes["radarr/queue/details"] = [{"movieId": 9}]
    token = preview.confirmation_token
    blocked = await main.retry_download(movie_id=9, confirmation_token=token)
    assert blocked.status == "blocked"
    changes.routes["radarr/queue/details"] = []
    with pytest.raises(ValueError, match="confirmation"):
        await main.retry_download(movie_id=9, confirmation_token=token)
    assert not changes.writes


async def test_duplicate_approvals_are_invalidated_past_the_cooldown(changes, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(confirmation, "monotonic", lambda: now)
    first = await main.retry_download(movie_id=9)
    other = await main.retry_download(movie_id=9)
    independent = await main.retry_download(episode_id=9)
    result = await main.retry_download(movie_id=9, confirmation_token=first.confirmation_token)
    assert result.status == "submitted"
    now += confirmation.ACTION_COOLDOWN_SECONDS
    with pytest.raises(ValueError, match="confirmation"):
        await main.retry_download(movie_id=9, confirmation_token=other.confirmation_token)
    assert len(changes.writes) == 1
    assert (await main.retry_download(movie_id=9)).status == "preview"
    result = await main.retry_download(
        episode_id=9, confirmation_token=independent.confirmation_token
    )
    assert result.status == "submitted"


async def test_pending_previews_evict_oldest_and_expire_on_reconfiguration(changes, monkeypatch):
    monkeypatch.setattr(confirmation, "MAX_PREVIEWS", 2)
    old = await main.set_monitoring(False, movie_id=9)
    recent = await main.set_monitoring(False, series_id=7)
    last = await main.set_monitoring(False, episode_id=9)
    with pytest.raises(ValueError, match="confirmation"):
        await main.set_monitoring(False, movie_id=9, confirmation_token=old.confirmation_token)
    applied = await main.set_monitoring(
        False, series_id=7, confirmation_token=recent.confirmation_token
    )
    assert applied.status == "applied"
    changes.routes["sonarr/series/7"]["monitored"] = True
    changes.config.confirmations = confirmation.Confirmations()
    with pytest.raises(ValueError, match="confirmation"):
        await main.set_monitoring(False, episode_id=9, confirmation_token=last.confirmation_token)
    assert len(changes.writes) == 1


@pytest.mark.parametrize("event", ["file_arrived", "profile_changed", "parent_unmonitored"])
async def test_search_rechecks_the_target_after_waiting_for_queue_and_commands(
    changes, monkeypatch, event
):
    tool = main.retry_download
    if event == "profile_changed":
        existing_file(changes, "sonarr")
        tool = main.search_upgrade
    preview = await tool(episode_id=9)
    assert preview.status == "preview"
    get_list = MediaServerAPI.get_list

    async def change_during_checks(self, service, path, **params):
        records = await get_list(self, service, path, **params)
        if path == "command":
            if event == "file_arrived":
                existing_file(changes, "sonarr")
            elif event == "profile_changed":
                changes.routes["sonarr/series/7"]["qualityProfileId"] = 4
            else:
                changes.routes["sonarr/series/7"]["monitored"] = False
        return records

    monkeypatch.setattr(MediaServerAPI, "get_list", change_during_checks)
    response = await tool(episode_id=9, confirmation_token=preview.confirmation_token)
    assert response.status == "blocked" and "changed" in response.message
    assert not changes.writes


async def test_profile_edit_does_not_overwrite_a_change_made_during_profile_lookup(
    changes, monkeypatch
):
    preview = await main.set_quality_profile(4, movie_id=9)
    get_object = MediaServerAPI.get_object

    async def external_edit(self, service, path, **params):
        obj = await get_object(self, service, path, **params)
        if path == "qualityprofile/4":
            changes.routes["radarr/movie/9"]["qualityProfileId"] = 6
        return obj

    monkeypatch.setattr(MediaServerAPI, "get_object", external_edit)
    response = await main.set_quality_profile(
        4, movie_id=9, confirmation_token=preview.confirmation_token
    )
    assert response.status == "blocked" and response.target.quality_profile_id == 6
    assert not changes.writes


@pytest.mark.parametrize(
    "args",
    [
        {"targets": []},
        {"targets": [{"movie_id": n} for n in range(1, 12)]},
        {"targets": [{"movie_id": 9}, {"movie_id": 9}]},
        {"targets": [{"movie_id": 9, "series_id": 7}]},
        {"targets": [{"movie_id": 9, "all": True}]},
        {"targets": [{"episode_id": True}]},
        {"targets": [{"series_id": 7}, {"episode_id": 9}]},
        {"monitored": "true"},
        {"operation": "remove"},
        {
            "operation": "set_quality_profile",
            "monitored": None,
            "quality_profile_id": 4,
            "targets": [{"movie_id": 9}, {"series_id": 7}],
        },
        {
            "operation": "set_quality_profile",
            "monitored": None,
            "quality_profile_id": 4,
            "targets": [{"episode_id": 9}],
        },
        {"operation": "search_upgrade", "monitored": None, "targets": [{"series_id": 7}]},
        {"operation": "retry_download"},
        {"operation": "set_monitoring", "monitored": None},
    ],
)
async def test_invalid_batches_do_nothing(changes, args):
    base = {"operation": "set_monitoring", "monitored": False, "targets": [{"movie_id": 9}]}
    async with Client(main.mcp) as c:
        call = await c.call_tool("preview_bulk_action", base | args, raise_on_error=False)
        assert call.is_error
    assert not changes.calls and not changes.writes


async def test_bulk_confirmation_cannot_widen_or_reuse_a_partial_plan(changes):
    changes.routes["radarr/movie/12"] = {"id": 12, "monitored": False}
    changes.routes["radarr/movie/13"] = httpx.Response(503, text="secret")
    targets = [{"movie_id": n} for n in [9, 12, 13]] + [{"episode_id": 9}]
    args = {"operation": "set_monitoring", "monitored": False, "targets": targets}
    async with Client(main.mcp) as c:
        ready = (await c.call_tool("preview_bulk_action", args)).structured_content
        assert ready["counts"] == {"preview": 2, "unchanged": 1, "blocked": 1}
        assert all(
            not row["action"] or not row["action"]["confirmation_token"] for row in ready["results"]
        )
        token = ready["confirmation_token"]
        assert token and not changes.writes and "secret" not in str(ready)
        changes.routes["radarr/movie/12"]["monitored"] = True
        changes.routes["radarr/movie/13"] = {"id": 13, "monitored": True}
        changes.routes["radarr/movie/9"]["tmdbId"] = 123
        invalid = await c.call_tool(
            "apply_bulk_action",
            {"confirmation_token": token, "targets": targets},
            raise_on_error=False,
        )
        assert invalid.is_error
        result = (
            await c.call_tool("apply_bulk_action", {"confirmation_token": token})
        ).structured_content
        assert result["counts"] == {"blocked": 1, "applied": 1}
        assert len(result["results"]) == 2 and not result["confirmation_token"]
        repeat = await c.call_tool(
            "apply_bulk_action", {"confirmation_token": token}, raise_on_error=False
        )
        assert repeat.is_error
    assert changes.writes == [
        ("PUT", "sonarr", "episode/monitor", {"episodeIds": [9], "monitored": False})
    ]


async def test_bulk_search_uses_single_target_guards_and_cooldowns(changes):
    from arr_assistant_mcp.bulk import Target

    plan = await main.preview_bulk_action(
        "retry_download", [Target(movie_id=9), Target(episode_id=9)]
    )
    assert plan.confirmation_token
    changes.routes["sonarr/queue/details"] = [{"episodeId": 9}]
    result = await main.apply_bulk_action(plan.confirmation_token)
    assert result.counts == {"submitted": 1, "blocked": 1}
    assert changes.writes == [
        ("POST", "radarr", "command", {"name": "MoviesSearch", "movieIds": [9]})
    ]
    blocked = await main.preview_bulk_action("retry_download", [Target(movie_id=9)])
    assert blocked.confirmation_token is None and blocked.counts == {"blocked": 1}


async def test_bulk_profile_unconfirmed_and_read_only(changes):
    from arr_assistant_mcp.bulk import Target

    plan = await main.preview_bulk_action(
        "set_quality_profile", [Target(series_id=7)], quality_profile_id=4
    )
    assert plan.confirmation_token
    changes.config.read_only = True
    with pytest.raises(ArrError, match="read-only"):
        await main.apply_bulk_action(plan.confirmation_token)
    changes.config.read_only = False
    changes.write_response = httpx.ReadTimeout("sensitive")
    outcome = await main.apply_bulk_action(plan.confirmation_token)
    assert outcome.counts == {"unconfirmed": 1} and len(changes.writes) == 1


async def test_bulk_expiry_and_isolation_from_single_confirmation_tokens(changes, monkeypatch):
    from arr_assistant_mcp.bulk import Target

    now = 100
    monkeypatch.setattr(confirmation, "monotonic", lambda: now)
    single = await main.set_monitoring(False, movie_id=9)
    group = await main.preview_bulk_action("set_monitoring", [Target(movie_id=9)], monitored=False)
    assert single.confirmation_token and group.confirmation_token
    with pytest.raises(ValueError, match="confirmation"):
        await main.apply_bulk_action(single.confirmation_token)
    with pytest.raises(ValueError, match="confirmation"):
        await main.set_monitoring(False, movie_id=9, confirmation_token=group.confirmation_token)
    now += confirmation.PREVIEW_SECONDS
    with pytest.raises(ValueError, match="confirmation"):
        await main.apply_bulk_action(group.confirmation_token)
    assert not changes.writes
