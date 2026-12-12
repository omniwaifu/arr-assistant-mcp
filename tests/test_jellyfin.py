"""Read-only Jellyfin bridge, including ID collisions, viewer scope and partial failures."""

from functools import partial

import httpx
import pytest
from fastmcp import Client

from arr_assistant_mcp import client, main
from arr_assistant_mcp.client import ArrError, MediaServerAPI

USER_ID = "12345678-abcd-4455-8888-123456789abc"
MOVIE = {"Name": "Demo", "Type": "Movie", "Id": "movie1", "ProviderIds": {"Tmdb": "603"}}
SHOW = {"Name": "Demo", "Type": "Series", "Id": "show1", "ProviderIds": {"Tvdb": "123"}}
EPISODE = {
    "Name": "Special",
    "Type": "Episode",
    "Id": "ep1",
    "SeriesId": "show1",
    "ParentIndexNumber": 0,
    "IndexNumber": 3,
    "ProviderIds": {"Tvdb": "333"},
}


def page(*items, start=0, total=None):
    return {
        "Items": list(items),
        "StartIndex": start,
        "TotalRecordCount": len(items) if total is None else total,
    }


@pytest.fixture
async def jelly(arr, monkeypatch):
    arr.config.jellyfin_url = "https://stream.test/prefix"
    arr.config.jellyfin_api_key = "private-jellyfin-token"
    arr.config.jellyfin_user_id = USER_ID
    arr.jelly_calls = []
    arr.responses = []
    series = {"id": 9, "tvdbId": 123, "title": "Demo", "monitored": True}
    arr.routes.update(
        {
            "radarr/movie/7": {"id": 7, "tmdbId": 603, "title": "Demo", "hasFile": True},
            "sonarr/series/9": series,
            "sonarr/episode/10": {
                "id": 10,
                "seriesId": 9,
                "series": series,
                "tvdbId": 333,
                "seasonNumber": 0,
                "episodeNumber": 3,
                "title": "Special",
                "hasFile": True,
            },
            "radarr/queue/details": [],
            "radarr/history": {"records": []},
            "sonarr/queue/details": [],
            "sonarr/history": {"records": []},
            "sonarr/system/status": {"version": "4"},
            "radarr/system/status": {"version": "7"},
        }
    )

    async def handle(request):
        assert request.method == "GET"
        if request.url.host == "media.test":
            assert "Authorization" not in request.headers
            return await arr.handle(request)
        assert request.url.host == "stream.test" and request.url.path == "/prefix/Items"
        assert "X-Api-Key" not in request.headers and "sensitive-" not in str(request.headers.raw)
        assert "private" not in str(request.url)
        auth = request.headers["Authorization"]
        assert auth.startswith("MediaBrowser ") and 'Token="private-jellyfin-token"' in auth
        params = dict(request.url.params)
        assert params["enableImages"] == params["enableUserData"] == "false"
        assert params["recursive"] == "true" and params["fields"] == "ProviderIds"
        assert params.get("userId") == (
            USER_ID.replace("-", "") if arr.config.jellyfin_user_id else None
        )
        arr.jelly_calls.append(params)
        data = arr.responses.pop(0)
        if isinstance(data, Exception):
            raise data
        if isinstance(data, httpx.Response):
            return data
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), follow_redirects=True
    ) as mock:
        monkeypatch.setattr(client, "MediaServerAPI", partial(MediaServerAPI, client=mock))
        yield arr


async def test_search_jellyfin_through_mcp_filters_and_limits_fields(jelly):
    jelly.responses.append(
        page(
            {
                **MOVIE,
                "Path": "/private/path",
                "Overview": "private",
                "UserData": {"Played": True},
                "MediaSources": [{"DirectStreamUrl": "private"}],
                "ProviderIds": {"TMDB": 603, "Imdb": "private"},
                "ProductionYear": 1999,
                "LocationType": "FileSystem",
            },
            start=2,
            total=5,
        )
    )
    async with Client(main.mcp) as mcp:
        values = {"query": " Demo ", "year": 1999, "media_type": "movie", "page": 2, "page_size": 2}
        result = (await mcp.call_tool("search_jellyfin", values)).structured_content
    assert result["page"] == 2 and result["total"] == 5 and result["has_more"]
    item = result["items"][0]
    assert item["tmdb_id"] == 603 and item["year"] == 1999 and item["item_id"] == "movie1"
    assert "private" not in str(result) and "Played" not in str(result)
    assert not jelly.calls
    args = jelly.jelly_calls[0]
    assert args["includeItemTypes"] == "Movie" and args["searchTerm"] == "Demo"
    assert args["startIndex"] == "2" and args["limit"] == "2" and args["years"] == "1999"


@pytest.mark.parametrize(
    ("items", "expected"),
    [
        ([MOVIE], "indexed"),
        ([{**MOVIE, "LocationType": "Virtual"}], "placeholder"),
        ([{**MOVIE, "IsPlaceHolder": True}], "placeholder"),
        ([{**MOVIE, "ProviderIds": {"Tmdb": "604"}}], "no_match"),
        ([{**MOVIE, "ProviderIds": {}}], "unverified"),
        ([MOVIE, {**MOVIE, "Id": "movie2"}], "ambiguous"),
        ([], "no_match"),
    ],
)
async def test_movie_identity_requires_a_provider_id_and_reports_placeholders(
    jelly, items, expected
):
    jelly.responses.append(page(*items))
    result = await main.check_jellyfin(movie_id=7)
    assert result.state == expected and result.arr_has_file
    if expected in ("indexed", "placeholder"):
        assert result.item and result.item.tmdb_id == 603 and result.matched_by == "tmdb"
    else:
        assert result.item is None


async def test_year_fallback_finds_an_alternate_title_and_retains_no_user_history(jelly):
    jelly.config.jellyfin_user_id = ""
    jelly.routes["radarr/movie/7"]["year"] = 1999
    jelly.responses.extend([page(), page({**MOVIE, "Name": "Another title"})])
    result = await main.check_jellyfin(movie_id=7)
    assert result.item and result.item.title == "Another title"
    assert jelly.jelly_calls[1]["years"] == "1999"
    assert "searchTerm" not in jelly.jelly_calls[1]


async def test_incomplete_search_never_claims_absence(jelly):
    jelly.responses = [page({**SHOW, "ProviderIds": {"Tvdb": "456"}}, total=101)]
    result = await main.check_jellyfin(series_id=9)
    assert result.state == "unverified" and result.truncated
    jelly.routes["sonarr/series/9"]["tvdbId"] = None
    assert (await main.check_jellyfin(series_id=9)).state == "unverified"
    assert len(jelly.jelly_calls) == 1


@pytest.mark.parametrize(
    ("changes", "expected", "match"),
    [
        ({}, "indexed", "tvdb"),
        ({"SeriesId": "unrelated"}, "no_match", None),
        ({"SeriesId": None}, "unverified", None),
        ({"ParentIndexNumber": None}, "unverified", None),
        ({"IndexNumber": None, "ProviderIds": {}}, "unverified", None),
        ({"IndexNumberEnd": 1, "ProviderIds": {}}, "unverified", None),
        ({"ParentIndexNumber": 1}, "no_match", None),
        ({"ProviderIds": {"Tvdb": "555"}}, "unverified", None),
        ({"ProviderIds": {}}, "indexed", "series_tvdb_and_number"),
        (
            {"IndexNumber": 2, "IndexNumberEnd": 3, "ProviderIds": {}},
            "indexed",
            "series_tvdb_and_number",
        ),
        ({"IndexNumber": 2, "ProviderIds": {}}, "no_match", None),
    ],
)
async def test_episode_identity_uses_correct_series_and_handles_specials(
    jelly, changes, expected, match
):
    jelly.responses.extend([page(SHOW), page({**EPISODE, **changes})])
    result = await main.check_jellyfin(episode_id=10)
    assert result.state == expected and result.matched_by == match
    query = jelly.jelly_calls[1]
    assert query["parentId"] == "show1" and query["parentIndexNumber"] == "0"
    assert query["includeItemTypes"] == "Episode"


async def test_large_season_checks_episode_number_and_loads_absent_parent(jelly):
    jelly.routes["sonarr/episode/10"].pop("series")
    jelly.responses.extend([page(SHOW), page(total=120), page(EPISODE)])
    result = await main.check_jellyfin(episode_id=10)
    assert result.item and result.item.item_id == "ep1" and result.truncated
    assert "sonarr/series/9" in jelly.calls
    assert jelly.jelly_calls[-1]["indexNumber"] == "3"


@pytest.mark.parametrize(
    "bad",
    [
        httpx.Response(401, text="private"),
        httpx.Response(302, headers={"Location": "https://other.test/private"}),
        httpx.Response(200, text="private"),
        httpx.ConnectError("private"),
        page({**MOVIE, "Name": {"private": "value"}}),
        page({**MOVIE, "Id": None}),
        page({**MOVIE, "ProviderIds": "private"}),
        page(SHOW),
        page(MOVIE, total=0),
        page(MOVIE, start=2),
        {"Items": ["private"], "TotalRecordCount": 1},
        [],
        {},
    ],
)
async def test_jellyfin_failure_is_isolated_and_never_exposes_upstream_content(jelly, bad):
    jelly.responses.append(bad)
    result = await main.diagnose_media(movie_id=7)
    assert list(result.errors) == ["jellyfin"] and result.jellyfin is None
    assert result.state == "present" and result.queue_total == 0
    assert "private" not in str(result) and "sensitive-" not in str(result)
    assert len(jelly.jelly_calls) == 1


async def test_diagnosis_explains_index_gap_and_honors_opt_out(jelly):
    jelly.responses.append(page())
    async with Client(main.mcp) as mcp:
        result = (await mcp.call_tool("diagnose_media", {"movie_id": 7})).structured_content
        assert result["state"] == "present" and result["jellyfin"]["state"] == "no_match"
        assert "Jellyfin" in result["next_step"]
        opt_out = (
            await mcp.call_tool("diagnose_media", {"movie_id": 7, "include_jellyfin": False})
        ).structured_content
        assert opt_out["jellyfin"] is None and not opt_out["errors"]
    assert len(jelly.jelly_calls) == 1


async def test_jellyfin_evidence_does_not_hide_an_arr_import_problem(jelly):
    jelly.routes["radarr/queue/details"] = [
        {"movieId": 7, "trackedDownloadState": "importBlocked", "errorMessage": "Permission denied"}
    ]
    jelly.responses.append(page({**MOVIE, "LocationType": "Virtual"}))
    result = await main.diagnose_media(movie_id=7)
    assert result.jellyfin and result.jellyfin.state == "placeholder"
    assert (
        "permission error" in result.summary and result.next_step and "access" in result.next_step
    )


async def test_unconfigured_jellyfin_never_contacts_arr_or_a_default_url(arr):
    with pytest.raises(ArrError, match="JELLYFIN_URL"):
        await main.check_jellyfin(movie_id=10)
    with pytest.raises(ArrError, match="JELLYFIN_API_KEY"):
        await main.search_jellyfin("Demo")
    assert not arr.calls
    arr.routes.update({"radarr/system/status": {}, "sonarr/system/status": {}})
    status = await main.test_config()
    assert status["jellyfin_connectivity"] == "not_configured"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("jellyfin_url", ""),
        ("jellyfin_url", "https://private@stream.test/prefix"),
        ("jellyfin_url", "https://stream.test?auth=private"),
        ("jellyfin_url", "file:///private"),
        ("jellyfin_user_id", "private"),
        ("jellyfin_user_id", "0" * 32),
        ("jellyfin_api_key", 'a"\nprivate'),
        ("jellyfin_api_key", ""),
    ],
)
async def test_misconfigured_jellyfin_does_not_broaden_user_scope_or_send_credentials(
    jelly, key, value
):
    setattr(jelly.config, key, value)
    status = await main.test_config()
    assert status["jellyfin_connectivity"] == "error"
    assert status["sonarr_connectivity"] == status["radarr_connectivity"] == "connected"
    assert "private" not in str(status) and "sensitive-" not in str(status)
    assert not jelly.jelly_calls


async def test_config_reports_scoped_connectivity_without_tokens_or_viewer_id(jelly):
    jelly.responses.append(page(SHOW))
    status = await main.test_config()
    assert status["jellyfin_api_key_set"] and status["jellyfin_user_scoped"]
    assert status["jellyfin_connectivity"] == "connected"
    assert USER_ID not in str(status) and "private" not in str(status)
    assert jelly.jelly_calls[0]["limit"] == "1"


async def test_jellyfin_reads_use_the_same_decoded_limit_as_arr(jelly, monkeypatch):
    monkeypatch.setattr(client, "MAX_RESPONSE_BYTES", 24)
    jelly.responses.append(page(MOVIE))
    with pytest.raises(ArrError, match="Jellyfin response exceeded"):
        await main.search_jellyfin("Demo")


async def test_jellyfin_tool_bounds_are_checked_before_network_access(jelly):
    async with Client(main.mcp) as mcp:
        for name, args in [
            ("search_jellyfin", {"query": " "}),
            ("search_jellyfin", {"query": "Demo", "media_type": "photo"}),
            ("search_jellyfin", {"query": "Demo", "page_size": 51}),
            ("check_jellyfin", {"movie_id": 1, "episode_id": 1}),
        ]:
            assert (await mcp.call_tool(name, args, raise_on_error=False)).is_error
    assert not jelly.calls and not jelly.jelly_calls


async def test_a_jellyfin_listing_with_no_arr_file_is_evidence_before_retrying(jelly):
    jelly.routes["radarr/movie/7"]["hasFile"] = False
    jelly.responses.append(page(MOVIE))
    result = await main.diagnose_media(movie_id=7)
    assert result.state == "no_file" and "Jellyfin still lists" in result.summary
    assert result.next_step and "before retrying" in result.next_step


async def test_slow_jellyfin_cannot_hold_up_arr_diagnoses(jelly, monkeypatch):
    import asyncio

    from arr_assistant_mcp import jellyfin

    async def wait_forever(self, **params):
        await asyncio.Event().wait()

    monkeypatch.setattr(MediaServerAPI, "jellyfin_items", wait_forever)
    monkeypatch.setattr(jellyfin, "OPTIONAL_TIMEOUT_SECONDS", 0.01)
    async with asyncio.timeout(1):
        result = await main.diagnose_media(movie_id=7)
        status = await main.test_config()
    assert result.state == "present" and "timed out" in result.errors["jellyfin"]
    assert status["jellyfin_connectivity"] == "error"
    assert status["radarr_connectivity"] == "connected"


def test_environment_loads_jellyfin_without_printing_the_key(monkeypatch):
    monkeypatch.setenv("JELLYFIN_URL", "https://stream.test/prefix/")
    monkeypatch.setenv("JELLYFIN_API_KEY", "private-jellyfin-key")
    monkeypatch.setenv("JELLYFIN_USER_ID", USER_ID)
    settings = main.ServerConfig.from_env()
    assert settings.jellyfin_url == "https://stream.test/prefix"
    assert settings.jellyfin_user_id == USER_ID and settings.jellyfin_enabled
    assert settings.jellyfin_api_key == "private-jellyfin-key"
    assert "private-jellyfin-key" not in repr(settings)


async def test_visibility_pages_scan_only_titles_with_files_and_isolate_failures(jelly):
    jelly.routes["radarr/movie"] = [
        {"id": 9, "hasFile": True, "tmdbId": 602, "title": "Other"},
        {"id": 7, "hasFile": True, "tmdbId": 603, "title": "Demo"},
        {"id": 8, "hasFile": False, "title": "Missing"},
        {"id": 12, "hasFile": True, "tmdbId": 604, "title": "Later"},
    ]
    jelly.routes["sonarr/series"] = [
        {**jelly.routes["sonarr/series/9"], "statistics": {"episodeFileCount": 2}}
    ]
    jelly.responses.extend([page(MOVIE), httpx.Response(500, text="private")])
    async with Client(main.mcp) as mcp:
        result = (
            await mcp.call_tool("audit_jellyfin", {"service": "radarr", "page_size": 2})
        ).structured_content
    page1 = result["radarr"]
    assert page1["scanned"] == 4 and page1["results"]["total"] == 3 and page1["results"]["has_more"]
    assert page1["counts"] == {"indexed": 1, "error": 1} and "private" not in str(result)
    assert page1["results"]["items"][0]["target"]["movie_id"] == 7
    jelly.responses.extend([page(), page(SHOW)])
    page2 = await main.audit_jellyfin("radarr", page=2, page_size=2)
    assert page2.radarr and page2.radarr.counts == {"no_match": 1}
    assert page2.radarr.results.items[0].target.title == "Later"
    tv = await main.audit_jellyfin("sonarr")
    assert tv.sonarr and tv.sonarr.counts == {"indexed": 1}


async def test_mapping_finds_moved_specials_and_combined_files_without_trusting_title(jelly):
    base = jelly.routes["sonarr/episode/10"]
    jelly.routes["sonarr/episode"] = [
        base,
        {
            **base,
            "id": 11,
            "tvdbId": 444,
            "seasonNumber": 1,
            "episodeNumber": 1,
            "airDateUtc": "2024-01-01T01:00:00Z",
        },
        {
            **base,
            "id": 12,
            "tvdbId": 555,
            "seasonNumber": 1,
            "episodeNumber": 2,
            "airDateUtc": "2024-04-01T01:00:00Z",
        },
        {
            **base,
            "id": 13,
            "tvdbId": 666,
            "seasonNumber": 2,
            "episodeNumber": 1,
            "absoluteEpisodeNumber": 13,
        },
        {**base, "id": 14, "tvdbId": 777, "seasonNumber": 2, "episodeNumber": 2, "hasFile": False},
    ]
    jelly.responses.extend(
        [
            page(SHOW),
            page(
                {**EPISODE, "ParentIndexNumber": 3},
                {
                    **EPISODE,
                    "Id": "multi",
                    "ProviderIds": {},
                    "ParentIndexNumber": 1,
                    "IndexNumber": 1,
                    "IndexNumberEnd": 2,
                },
                {
                    **EPISODE,
                    "Id": "absolute",
                    "ProviderIds": {},
                    "ParentIndexNumber": 1,
                    "IndexNumber": 13,
                },
            ),
        ]
    )
    result = await main.audit_episode_mapping(9)
    assert not result.truncated and result.jellyfin_episodes_checked == 3
    assert result.counts == {"mismatch": 1, "indexed": 2, "unverified": 1, "missing_both": 1}
    assert result.results.items[2].possible_cour_break_days == 91
    assert "absolute" in result.results.items[3].evidence
    assert jelly.jelly_calls[1]["parentId"] == "show1"


@pytest.mark.parametrize(
    ("items", "state"),
    [
        ([EPISODE], "indexed"),
        ([{**EPISODE, "IsPlaceHolder": True}], "placeholder"),
        ([EPISODE, {**EPISODE, "Id": "duplicate"}], "ambiguous"),
        ([{**EPISODE, "ProviderIds": {"Tvdb": "999"}}], "mismatch"),
        ([{**EPISODE, "SeriesId": "other"}], "unverified"),
        ([], "no_match"),
    ],
)
async def test_scoped_mapping_states(jelly, items, state):
    jelly.routes["sonarr/episode"] = [jelly.routes["sonarr/episode/10"]]
    jelly.responses.extend([page(SHOW), page(*items)])
    response = await main.audit_episode_mapping(9, season_number=0)
    assert response.results.items[0].state == state
    assert jelly.calls["sonarr/episode"]["seasonNumber"] == "0"


async def test_truncated_episode_mapping_never_claims_absence(jelly, monkeypatch):
    from arr_assistant_mcp import audits

    monkeypatch.setattr(audits, "MAX_EPISODE_PAGES", 1)
    jelly.routes["sonarr/episode"] = [jelly.routes["sonarr/episode/10"]]
    jelly.responses.extend(
        [page(SHOW), page({**EPISODE, "IndexNumber": 7, "ProviderIds": {}}, total=110)]
    )
    result = await main.audit_episode_mapping(9)
    assert result.truncated and result.results.items[0].state == "unverified"
