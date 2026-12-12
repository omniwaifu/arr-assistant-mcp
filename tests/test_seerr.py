import asyncio
import json
from copy import deepcopy

import httpx
import pytest
from fastmcp import Client

from arr_assistant_mcp import main, remote
from arr_assistant_mcp.client import ArrError, message_text
from arr_assistant_mcp.config import Connection, ServerConfig


def entry(kind="tv", ident=41, tmdb=73, tier=False, seasons=(1, 2), status=1):
    return {
        "id": ident,
        "type": kind,
        "is4k": tier,
        "status": status,
        "createdAt": "2026-12-10T15:01:00Z",
        "updatedAt": "2026-12-11T15:01:00Z",
        "requestedBy": {"displayName": "hidden name", "email": "hidden@example.com"},
        "rootFolder": "/hidden",
        "profileId": 3,
        "seasons": [{"seasonNumber": n, "status": status} for n in seasons],
        "media": {
            "mediaType": kind,
            "tmdbId": tmdb,
            "tvdbId": 123 if kind == "tv" else None,
            "status": 2,
            "status4k": 5,
            "downloadStatus": [{"path": "hidden"}],
        },
    }


class Seerr:
    def __init__(self):
        self.calls = []
        self.writes = []
        self.tv = {
            "mediaType": "tv",
            "id": 73,
            "name": "Series",
            "firstAirDate": "2020-10-10",
            "seasons": [{"seasonNumber": n} for n in [0, 1, 2, 3]],
        }
        self.movie = {"mediaType": "movie", "id": 73, "title": "Film", "releaseDate": "2020-08-07"}
        self.pending = entry()
        self.routes = {
            "tv/73": self.tv,
            "movie/73": self.movie,
            "request/41": self.pending,
            "request": {
                "pageInfo": {"page": 1, "pageSize": 10, "results": 1},
                "results": [self.pending],
            },
            "search": {
                "page": 1,
                "totalPages": 2,
                "results": [self.tv, {"mediaType": "person"}, self.movie],
            },
        }
        self.reply = None
        self.started = asyncio.Event()
        self.resume = asyncio.Event()
        self.resume.set()

    async def handle(self, request: httpx.Request):
        assert request.url.host == "media.test"
        assert request.url.path.startswith("/requests/api/v1/")
        assert request.headers["X-Api-Key"] == "sensitive-seerr-key"
        assert "authorization" not in request.headers and "sensitive-" not in str(request.url)
        route = request.url.path.removeprefix("/requests/api/v1/")
        self.calls.append((route, dict(request.url.params)))
        if request.method == "POST":
            self.writes.append((route, json.loads(request.content)))
            self.started.set()
            await self.resume.wait()
            data = self.reply
        else:
            assert request.method == "GET"
            data = self.routes[route]
        if isinstance(data, Exception):
            raise data
        if isinstance(data, httpx.Response):
            return data
        return httpx.Response(200, json=data)


@pytest.fixture
def seerr(arr, monkeypatch):
    arr.config.seerr = Connection("https://media.test/requests/", "sensitive-seerr-key")
    service = Seerr()
    monkeypatch.setattr(
        remote,
        "isolated_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(service.handle)),
    )
    return service


async def test_seerr_is_optional_and_private(arr, monkeypatch):
    with pytest.raises(ArrError, match="Configure the Seerr"):
        await main.get_requests()
    monkeypatch.setenv("SEERR_URL", "https://media.test/requests/")
    monkeypatch.setenv("SEERR_API_KEY", "sensitive-seerr-key")
    config = ServerConfig.from_env()
    assert config.seerr == Connection("https://media.test/requests", "sensitive-seerr-key")
    assert "sensitive-" not in repr(config)
    assert message_text("result sensitive-seerr-key", config) == "result [redacted]"


async def test_catalog_uses_tmdb_for_both_types_and_drops_people(seerr):
    seerr.tv["mediaInfo"] = {"status": 4, "status4k": 5, "tmdbId": 73}
    page = await main.search_request_catalog(" A & B ")
    assert seerr.calls == [("search", {"query": "A & B", "page": "1"})]
    assert page.has_more and [(t.tmdb_id, t.media_type, t.title, t.year) for t in page.items] == [
        (73, "tv", "Series", 2020),
        (73, "movie", "Film", 2020),
    ]
    assert page.items[0].availability == "partially_available"
    assert page.items[0].availability_4k == "available"
    with pytest.raises(ValueError):
        await main.search_request_catalog(" ")
    seerr.tv["mediaInfo"]["tmdbId"] = 75
    with pytest.raises(ArrError, match="disagree"):
        await main.search_request_catalog("A")


async def test_request_page_uses_filters_skips_and_redacts(seerr):
    seerr.routes["request"]["pageInfo"] = {"page": 2, "pageSize": 1, "results": 3}
    page = await main.get_requests("pending", "tv", 2, 1, include_titles=True)
    assert seerr.calls[0] == (
        "request",
        {
            "sort": "added",
            "sortDirection": "desc",
            "filter": "pending",
            "mediaType": "tv",
            "take": "1",
            "skip": "1",
        },
    )
    assert page.has_more and page.total == 3
    assert "hidden" not in page.model_dump_json()
    detail = await main.get_request(41)
    assert detail == page.items[0] and detail.title == "Series" and detail.target.seasons == [1, 2]
    assert detail.status == "pending" and detail.tvdb_id == 123
    seerr.routes["tv/73"] = httpx.Response(500, text="private")
    assert (await main.get_request(41)).title is None
    with pytest.raises(ArrError, match="inconsistent"):
        await main.get_requests("completed", "tv", 2, 1)
    with pytest.raises(ValueError, match="up to 10"):
        await main.get_requests(page_size=11, include_titles=True)


@pytest.mark.parametrize(
    "patch",
    [
        {"id": 42},
        {"status": 199},
        {"type": "movie"},
        {"is4k": 1},
        {"seasons": []},
        {"seasons": [{"seasonNumber": True}]},
        {"seasonCount": 1},
        {"media": []},
        {"media": {"tmdbId": 1, "mediaType": "movie", "status": 5}},
    ],
)
async def test_incomplete_or_contradictory_records_stop_reviews(seerr, patch):
    seerr.pending.update(patch)
    with pytest.raises(ArrError):
        await main.review_request(41, "approve")
    assert not seerr.writes


@pytest.mark.parametrize("kind", ["tv", "movie"])
async def test_request_preview_and_submit(seerr, kind):
    target = {"media_type": kind, "tmdb_id": 73, "is_4k": True}
    tv = kind == "tv"
    if tv:
        target["seasons"] = [2, 0]
    seerr.reply = entry(kind=kind, tier=True, seasons=[0, 2] if tv else [], status=2)
    async with Client(main.mcp) as client:
        preview = (await client.call_tool("request_media", target)).structured_content
        assert preview["status"] == "preview" and preview["expires_in_seconds"] == 300
        assert not seerr.writes and "automatically" in preview["message"]
        target["confirmation_token"] = preview["confirmation_token"]
        receipt = (await client.call_tool("request_media", target)).structured_content
        assert receipt["status"] == "submitted" and receipt["request"]["status"] == "approved"
        assert receipt["request"]["availability"] == "available"
        assert not receipt["confirmation_token"] and "hidden" not in str(receipt)
        again = await client.call_tool("request_media", target, raise_on_error=False)
        assert again.is_error
    expected = {"mediaType": kind, "mediaId": 73, "is4k": True}
    if tv:
        expected["seasons"] = [0, 2]
    assert seerr.writes == [("request", expected)]


@pytest.mark.parametrize(
    "args",
    [
        {"tmdb_id": True},
        {"is_4k": 1},
        {"seasons": [-1]},
        {"seasons": [True]},
        {"seasons": [1, 1]},
        {"seasons": None},
        {"seasons": "all"},
        {"seasons": list(range(21))},
        {"media_type": "movie"},
        {"user_id": 42},
        {"media_type": "series"},
        {"rootFolder": "/secret"},
    ],
)
async def test_malformed_requests_do_not_read_or_write(seerr, args):
    async with Client(main.mcp) as client:
        result = await client.call_tool(
            "request_media",
            {"media_type": "tv", "tmdb_id": 73, "seasons": [1]} | args,
            raise_on_error=False,
        )
        assert result.is_error
    assert not seerr.calls


async def test_coverage_by_season_and_tier_is_checked_again_before_writing(seerr):
    seerr.tv["mediaInfo"] = {
        "status": 4,
        "status4k": 1,
        "requests": [{"is4k": False, "status": 1, "seasons": [{"seasonNumber": 1}]}],
        "seasons": [{"seasonNumber": 2, "status": 5, "status4k": 1}],
    }
    for seasons in ([1], [3, 2], [4]):
        with pytest.raises(ArrError):
            await main.request_media("tv", 73, seasons)
    preview = await main.request_media("tv", 73, [1, 2], True)
    assert preview.status == "preview"
    seerr.tv["mediaInfo"]["seasons"][0]["status4k"] = 3
    with pytest.raises(ArrError, match="already covered"):
        await main.request_media("tv", 73, [1, 2], True, preview.confirmation_token)
    seerr.tv["mediaInfo"]["seasons"][0]["status4k"] = 1
    with pytest.raises(ValueError, match="stale"):
        await main.request_media("tv", 73, [1, 2], True, preview.confirmation_token)
    assert not seerr.writes


async def test_movie_already_available_or_requested_blocks_submission(seerr):
    seerr.movie["mediaInfo"] = {
        "status": 5,
        "status4k": 1,
        "requests": [{"status": 1, "is4k": True}],
    }
    for tier in (False, True):
        with pytest.raises(ArrError):
            await main.request_media("movie", 73, is_4k=tier)
    seerr.movie["id"] = 76
    with pytest.raises(ArrError, match="different title"):
        await main.request_media("movie", 73)
    assert not seerr.writes


@pytest.mark.parametrize("decision,code", [("approve", 2), ("decline", 3)])
async def test_review_pending_requests_only_with_exact_decision(seerr, decision, code):
    preview = await main.review_request(41, decision)
    assert preview.request is not None
    assert not seerr.writes and preview.request.status == "pending"
    token = preview.confirmation_token
    seerr.reply = entry(status=code)
    result = await main.review_request(41, decision, token)
    assert result.request is not None
    assert result.status == "submitted" and result.request.status in ("approved", "declined")
    assert seerr.writes == [(f"request/41/{decision}", {})]
    seerr.pending.update(seerr.reply)
    with pytest.raises(ArrError, match="pending"):
        await main.review_request(41, decision, token)
    assert len(seerr.writes) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"rootFolder": "/private"},
        {"profileId": 4},
        {"updatedAt": "2026-12-12T15:01:00Z"},
        {"status": 3},
        {"seasons": [{"seasonNumber": 1}]},
        {"is4k": True},
    ],
)
async def test_preview_binds_settings_and_request(seerr, change):
    token = (await main.review_request(41, "approve")).confirmation_token
    old = deepcopy(seerr.pending)
    seerr.pending.update(change)
    with pytest.raises((ValueError, ArrError)):
        await main.review_request(41, "approve", token)
    seerr.pending.update(old)
    with pytest.raises(ValueError, match="stale"):
        await main.review_request(41, "approve", token)
    assert not seerr.writes


async def test_action_changes_expire_token(seerr):
    token = (await main.review_request(41, "approve")).confirmation_token
    with pytest.raises(ValueError, match="stale"):
        await main.review_request(41, "decline", token)
    assert not seerr.writes


@pytest.mark.parametrize(
    "bad,expected",
    [
        (httpx.Response(409, text="hidden"), "rejected"),
        (httpx.Response(401), "rejected"),
        (httpx.Response(301, headers={"Location": "https://other.test"}), "unconfirmed"),
        (httpx.Response(408), "unconfirmed"),
        (httpx.ReadTimeout("hidden"), "unconfirmed"),
        (httpx.Response(500, text="hidden"), "unconfirmed"),
        ([], "unconfirmed"),
        (entry(status=2, ident=42), "unconfirmed"),
        (entry(status=3), "unconfirmed"),
        (entry(status=2, seasons=[1]), "unconfirmed"),
    ],
)
async def test_rejections_and_unknown_receipts_are_not_replayed(seerr, bad, expected):
    seerr.reply = bad
    token = (await main.review_request(41, "approve")).confirmation_token
    result = await main.review_request(41, "approve", token)
    assert result.status == expected and "hidden" not in result.model_dump_json()
    assert not result.confirmation_token
    with pytest.raises(ValueError):
        await main.review_request(41, "approve", token)
    assert len(seerr.writes) == 1


async def test_concurrent_reviews_cannot_race(seerr):
    seerr.reply = entry(status=2)
    token = (await main.review_request(41, "approve")).confirmation_token
    seerr.resume.clear()
    task = asyncio.create_task(main.review_request(41, "approve", token))
    try:
        await asyncio.wait_for(seerr.started.wait(), 2)
        with pytest.raises(ValueError, match="in progress"):
            await main.review_request(41, "approve", token)
    finally:
        seerr.resume.set()
        assert (await task).status == "submitted"
    assert len(seerr.writes) == 1


async def test_read_only_direct_calls_block_even_preview(seerr, arr):
    arr.config.read_only = True
    with pytest.raises(ArrError, match="read-only"):
        await main.request_media("movie", 73)
    with pytest.raises(ArrError, match="read-only"):
        await main.review_request(41, "decline")
    assert not seerr.calls


def show_library(arr):
    series = {
        "id": 7,
        "tvdbId": 123,
        "title": "Series",
        "monitored": True,
        "seasons": [{"seasonNumber": 1, "monitored": True}],
    }
    arr.routes.update(
        {
            "sonarr/series": [series],
            "sonarr/series/7": series,
            "sonarr/episode": [
                {
                    "id": ident,
                    "seriesId": 7,
                    "seasonNumber": season,
                    "episodeNumber": number,
                    "title": f"Episode {number}",
                    "monitored": True,
                    "hasFile": has_file,
                    "airDateUtc": "2023-01-02T00:00:00Z",
                }
                for ident, season, number, has_file in [
                    (1, 0, 1, False),
                    (2, 1, 1, True),
                    (3, 1, 2, False),
                    (4, 3, 1, False),
                ]
            ],
            "sonarr/queue/details": [{"episodeId": 3, "status": "paused", "downloadId": "hidden"}],
            "sonarr/history": {"records": []},
        }
    )


async def test_tv_trace_uses_only_requested_seasons_and_one_diagnosis(arr, seerr):
    show_library(arr)
    async with Client(main.create_server(read_only=True)) as client:
        report = (await client.call_tool("trace_request", {"request_id": 41})).structured_content
    assert report["match"] == "matched" and report["matched_by"] == "tvdb"
    assert report["unlisted_seasons"] == [2] and len(report["seasons"]) == 1
    assert report["seasons"][0]["present"] == report["seasons"][0]["missing"] == 1
    assert report["diagnosis"]["media"]["episode_id"] == 3
    assert report["diagnosis"]["state"] == "paused" and "S01E02" in report["summary"]
    assert "hidden" not in str(report)
    assert arr.calls["sonarr/series"] == {"tvdbId": "123"}
    assert arr.calls["sonarr/queue/details"] == {"episodeIds": "3"}
    assert seerr.calls == [("request/41", {})]


async def test_movie_trace_tracks_tier_and_independent_statuses(arr, seerr):
    seerr.routes["request/41"] = entry(kind="movie", seasons=[], tier=True, status=5)
    arr.routes.update(
        {
            "radarr/movie": [
                {"id": 77, "tmdbId": 73, "title": "Film", "hasFile": False, "monitored": True}
            ],
            "radarr/queue/details": [],
            "radarr/history": httpx.Response(503, text="hidden"),
        }
    )
    result = await main.trace_request(41)
    assert result.matched_by == "tmdb" and result.service == "radarr"
    assert result.diagnosis and result.diagnosis.media.has_file is False
    assert any("4K" in text for text in result.caveats)
    assert any("conflicts" in text for text in result.caveats)
    assert arr.calls["radarr/movie"] == {"tmdbId": "73"}
    assert "history" in result.errors and "hidden" not in result.model_dump_json()


@pytest.mark.parametrize(
    "problem,expected",
    [
        ("no_tvdb", "unverified"),
        ("missing", "no_match"),
        ("ambiguous", "ambiguous"),
        ("offline", "unverified"),
        ("wrong_id", "unverified"),
        ("wrong_series", "unverified"),
        ("wrong_tmdb", "unverified"),
    ],
)
async def test_trace_preserves_request_when_matching_is_uncertain(arr, seerr, problem, expected):
    show_library(arr)
    if problem == "no_tvdb":
        seerr.pending["media"]["tvdbId"] = None
    elif problem == "missing":
        arr.routes["sonarr/series"] = []
    elif problem == "ambiguous":
        arr.routes["sonarr/series"].append({"id": 8, "tvdbId": 123, "title": "Series 2"})
    elif problem == "offline":
        arr.routes["sonarr/series"] = httpx.ConnectError("hidden")
    elif problem == "wrong_id":
        arr.routes["sonarr/series/7"] = {"id": 8, "tvdbId": 123}
    elif problem == "wrong_tmdb":
        arr.routes["sonarr/series/7"] = {"id": 7, "tvdbId": 123, "tmdbId": 999}
    else:
        arr.routes["sonarr/series/7"] = {"id": 7, "tvdbId": 456}
    result = await main.trace_request(41)
    assert result.match == expected and result.request.request_id == 41 and result.next_step
    assert result.diagnosis is None and "hidden" not in result.model_dump_json()
    assert not seerr.writes and "sonarr/episode" not in arr.calls
    if problem == "no_tvdb":
        assert not arr.calls


async def test_empty_season_trace_keeps_requested_numbers_separate(arr, seerr):
    show_library(arr)
    arr.routes["sonarr/episode"] = []
    result = await main.trace_request(41)
    assert result.match == "matched" and result.series and not result.diagnosis
    assert result.seasons[0].total == 0 and result.unlisted_seasons == [2]
    assert "sonarr/history" not in arr.calls


async def test_resolved_trace_propagates_optional_errors_without_confusing_the_focus(arr, seerr):
    show_library(arr)
    arr.config.jellyfin_url = "https://media.test/jellyfin"
    arr.config.qbittorrent = Connection("", "password")
    first = await main.trace_request(41)
    assert first.diagnosis is not None
    assert first.match == "matched" and {"jellyfin", "qbittorrent"} == first.errors.keys()
    second = await main.trace_request(41, include_jellyfin=False, include_clients=False)
    assert (
        not second.errors and second.diagnosis and second.diagnosis.media == first.diagnosis.media
    )


async def test_external_catalog_tools_return_the_advertised_mcp_shapes(arr, seerr):
    """Exercise catalog-dependent paths without contacting external providers."""
    from jsonschema import Draft202012Validator

    arr.routes.update(
        {
            "radarr/movie/lookup": [{"title": "Film", "year": 2020, "tmdbId": 73}],
            "sonarr/series/lookup": [{"title": "Series", "year": 2020, "tvdbId": 123}],
        }
    )
    async with Client(main.mcp) as client:
        tools = {t.name: t for t in await client.list_tools()}

        async def call(name, **params):
            t = tools[name]
            Draft202012Validator(t.input_schema).validate(params)
            result = (await client.call_tool(name, params)).structured_content
            assert t.output_schema
            Draft202012Validator(t.output_schema).validate(result)
            return result

        movies = await call("search_movies", title="Film")
        shows = await call("search_shows", title="Series")
        auto = await call("search_and_add_show", description="Series")
        assert shows == auto and shows["results"][0]["tvdb_id"] == 123
        assert movies["results"][0]["tmdb_id"] == 73
        found = await call("search_request_catalog", query="Series")
        tv = found["items"][0]
        params = {"media_type": tv["media_type"], "tmdb_id": tv["tmdb_id"], "seasons": [1, 2]}
        preview = await call("request_media", **params)
        assert not seerr.writes and preview["status"] == "preview"
        seerr.reply = entry(status=1)
        receipt = await call(
            "request_media", **params, confirmation_token=preview["confirmation_token"]
        )
        assert receipt["request"]["status"] == "pending" and receipt["status"] == "submitted"
        assert receipt["request"]["tvdb_id"] == 123
        assert len(seerr.writes) == 1 and "hidden" not in str(receipt)
