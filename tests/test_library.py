import gzip
import json

import httpx
import pytest
from fastmcp import Client

from arr_assistant_mcp import client, main
from arr_assistant_mcp.client import ArrError


async def test_search_library_through_mcp_uses_local_ids_and_only_selected_fields(arr):
    arr.routes["radarr/movie"] = [
        {"id": 3, "title": "Dune Messiah", "tmdbId": 30, "monitored": True},
        {
            "id": 2,
            "title": "Dune",
            "tmdbId": 20,
            "year": 2021,
            "movieFileId": 19,
            "overview": "private plot",
            "path": "/hidden",
            "movieFile": {"relativePath": "private"},
        },
        {"id": 1, "title": "Dune", "tmdbId": 10, "year": 1984, "hasFile": False},
    ]
    arr.routes["sonarr/series"] = [
        {
            "id": 4,
            "title": "砂の惑星",
            "tvdbId": 40,
            "alternateTitles": [{"title": "Frank Herbert’s Dune"}],
            "statistics": {"episodeFileCount": 2, "totalEpisodeCount": 3},
        }
    ]
    async with Client(main.mcp) as mcp:
        response = await mcp.call_tool("search_library", {"query": "  dÛNe ", "page_size": 2})
    assert response.is_error is False
    data = response.structured_content
    assert data["errors"] == {}
    movies = data["radarr"]
    assert [row["movie_id"] for row in movies["items"]] == [1, 2]
    assert [row["has_file"] for row in movies["items"]] == [False, True]
    assert movies["total"] == 3 and movies["has_more"]
    series = data["sonarr"]["items"][0]
    assert (series["series_id"], series["tvdb_id"], series["episode_file_count"]) == (4, 40, 2)
    assert "private" not in str(data) and "/hidden" not in str(data)
    assert arr.calls == {"radarr/movie": {}, "sonarr/series": {}}

    page = await main.search_library("dune", "radarr", page=2, page_size=2)
    assert page.radarr is not None
    assert [m.movie_id for m in page.radarr.items] == [3]
    assert not page.radarr.has_more
    assert page.sonarr is None
    result = await main.search_library("dune", "radarr", year=1984)
    assert result.radarr is not None
    assert [m.tmdb_id for m in result.radarr.items] == [10]


@pytest.mark.parametrize(
    ("query", "service", "route", "key", "input_id"),
    [
        ("TMDB:603", "radarr", "movie", "tmdbId", 603),
        ("tvdb: 78804", "sonarr", "series", "tvdbId", 78804),
    ],
)
async def test_external_id_search_targets_one_library_and_confirms_match(
    arr, query, service, route, key, input_id
):
    path = f"{service}/{route}"
    arr.routes[path] = [
        {"id": 1, key: 888, "title": "Unrelated"},
        {"id": 2, key: input_id, "title": "Right title"},
    ]
    response = await main.search_library(query)
    assert arr.calls == {path: {key: str(input_id)}}
    assert [r.title for r in getattr(response, service).items] == ["Right title"]


async def test_original_title_and_translations_match(arr):
    arr.routes["radarr/movie"] = [
        {"id": 2, "title": "Amelie", "originalTitle": "Le Fabuleux Destin"}
    ]
    arr.routes["sonarr/series"] = [
        {
            "id": 8,
            "title": "葬送のフリーレン",
            "translations": [{"title": "Frieren: Beyond Journey’s End"}],
        }
    ]
    movies = (await main.search_library("fabuleux destin")).radarr
    shows = (await main.search_library("FRIEREN beyond")).sonarr
    assert movies is not None and movies.total == 1
    assert shows is not None and shows.total == 1


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("search_library", {"query": " "}),
        ("search_library", {"query": "tmdb:-1"}),
        ("search_library", {"query": "tvdb:12", "service": "radarr"}),
        ("search_library", {"query": "x", "page": 0}),
        ("get_series_details", {"series_id": 0}),
        ("get_series_details", {"series_id": 1, "season_number": -1}),
        ("get_download_queue", {"page_size": 51}),
        ("get_missing_media", {"service": "other"}),
        ("get_upcoming", {"days": 32}),
        ("get_upcoming", {"start": "9999-12-30"}),
        ("diagnose_media", {}),
        ("diagnose_media", {"movie_id": 1, "episode_id": 2}),
        ("diagnose_media", {"episode_id": 1, "season_number": 0}),
        ("diagnose_media", {"series_id": 1, "episode_number": 0}),
    ],
)
async def test_bad_inputs_are_rejected_before_any_arr_request(arr, tool, args):
    async with Client(main.mcp) as mcp:
        result = await mcp.call_tool(tool, args, raise_on_error=False)
    assert result.is_error
    assert arr.calls == {}


@pytest.mark.parametrize(
    "bad",
    [
        httpx.Response(200, content=b'{"item":{"id":123}}'),
        httpx.Response(200, content=b'[{"id":1,"title":"Alien"},'),
        httpx.Response(200, content=b"[] trailing"),
        httpx.Response(200, content=b" "),
        httpx.Response(401, text="sensitive-radarr-key"),
        httpx.Response(500, text="private HTML"),
        httpx.ReadTimeout("sensitive-radarr-key"),
        [None],
        [{"id": "sensitive-radarr-key", "title": "Alien"}],
    ],
)
async def test_invalid_library_never_looks_empty_or_leaks_response(arr, bad):
    arr.routes.update({"radarr/movie": bad, "sonarr/series": []})
    response = await main.search_library("Alien")
    assert response.radarr is None
    assert response.sonarr is not None and response.sonarr.total == 0
    assert list(response.errors) == ["radarr"]
    assert "sensitive-" not in str(response) and "private" not in str(response)


async def test_missing_key_does_not_attempt_request(arr):
    arr.config.sonarr_api_key = ""
    arr.routes["radarr/movie"] = []
    result = await main.search_library("Nobody")
    assert result.errors == {"sonarr": "Sonarr API key not configured."}
    assert result.radarr is not None and result.radarr.total == 0
    assert result.sonarr is None
    assert arr.calls == {"radarr/movie": {}}


async def test_streamed_library_checks_decoded_limit_across_chunks(arr, monkeypatch):
    body = (
        b"   "
        + json.dumps(
            [{"id": 4, "title": "Amélie", "overview": "hello" * 50}], ensure_ascii=False
        ).encode()
    )
    monkeypatch.setattr(client, "RESPONSE_CHUNK_BYTES", 3)
    monkeypatch.setattr(client, "MAX_RESPONSE_BYTES", 8)
    for limit in (len(body), len(body) - 1):
        stream = httpx.ByteStream(gzip.compress(body))
        response = httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=stream)
        arr.routes["radarr/movie"] = response
        monkeypatch.setattr(client, "MAX_COLLECTION_BYTES", limit)
        result = await main.search_library("Amelie", "radarr")
        assert response.is_closed
        if limit == len(body):
            assert result.radarr is not None and result.radarr.items[0].title == "Amélie"
        else:
            assert result.radarr is None and "exceeded" in result.errors["radarr"]


async def test_series_details_counts_are_independent_of_paging_and_missing_filter(arr):
    arr.routes["sonarr/series/7"] = {
        "id": 7,
        "title": "Test",
        "monitored": True,
        "seasons": [{"seasonNumber": i, "monitored": True} for i in range(3)],
    }
    base = {
        "seriesId": 7,
        "seasonNumber": 1,
        "hasFile": False,
        "monitored": True,
        "airDateUtc": "2020-11-01T00:00:00Z",
    }
    arr.routes["sonarr/episode"] = [
        {**base, "id": 13, "episodeNumber": 3, "airDateUtc": "2099-11-01T00:00:00Z"},
        {**base, "id": 11, "episodeNumber": 1, "hasFile": True, "monitored": False},
        {**base, "id": 12, "episodeNumber": 2, "absoluteEpisodeNumber": 22},
        {**base, "id": 14, "episodeNumber": 4, "monitored": False},
        {**base, "id": 15, "episodeNumber": 5, "airDateUtc": None},
        {**base, "id": 16, "episodeNumber": 6, "hasFile": None},
        {**base, "id": 1, "episodeNumber": 1, "seasonNumber": 0},
    ]
    result = await main.get_series_details(7, page=2, page_size=3)
    assert result.episodes.total == 7
    assert [e.state for e in result.episodes.items] == ["unaired", "unmonitored", "unknown"]
    assert [s.total for s in result.seasons] == [1, 6, 0]
    assert result.seasons[1].model_dump() == {
        "season_number": 1,
        "monitored": True,
        "total": 6,
        "present": 1,
        "missing": 1,
        "unaired": 1,
        "unmonitored": 1,
        "unknown": 2,
    }
    assert arr.calls["sonarr/episode"] == {"includeEpisodeFile": "true", "seriesId": "7"}

    missing = await main.get_series_details(7, missing_only=True)
    assert missing.seasons == result.seasons
    assert [e.episode_id for e in missing.episodes.items] == [1, 12]
    assert missing.episodes.items[1].absolute_episode_number == 22
    specials = await main.get_series_details(7, season_number=0)
    assert [s.season_number for s in specials.seasons] == [0]
    assert [e.episode_id for e in specials.episodes.items] == [1]
    assert arr.calls["sonarr/episode"] == {
        "includeEpisodeFile": "true",
        "seriesId": "7",
        "seasonNumber": "0",
    }


async def test_series_details_requires_correct_series_and_monitored_parent(arr):
    arr.routes["sonarr/series/5"] = {"id": 5, "monitored": False}
    episode = {
        "id": 3,
        "seriesId": 5,
        "seasonNumber": 2,
        "episodeNumber": 7,
        "monitored": True,
        "hasFile": False,
        "airDateUtc": "2000-01-01T12:00:00Z",
    }
    arr.routes["sonarr/episode"] = [episode]
    assert (await main.get_series_details(5)).episodes.items[0].state == "unmonitored"
    episode["seriesId"] = 6
    with pytest.raises(ArrError, match="different series"):
        await main.get_series_details(5)


@pytest.mark.parametrize("page", [1, 2, 12, 19, 20])
async def test_large_search_counts_all_rows_and_preserves_final_exact_match(arr, page):
    rows = [{"id": i, "title": f"Demo {i:04d}"} for i in range(923, 0, -1)]
    rows.append({"id": 924, "title": "Demo"})
    arr.routes["radarr/movie"] = rows

    result = (await main.search_library("Demo", "radarr", page=page, page_size=50)).radarr
    assert result is not None
    expected = [924, *range(1, 924)]
    assert [row.movie_id for row in result.items] == expected[(page - 1) * 50 : page * 50]
    assert result.total == 924 and result.has_more == (page < 19)


async def test_collection_closes_on_an_oversized_unfinished_record(arr, monkeypatch):
    monkeypatch.setattr(client, "RESPONSE_CHUNK_BYTES", 8)
    monkeypatch.setattr(client, "MAX_UNFINISHED_ROW_BYTES", 32)
    response = httpx.Response(
        200, stream=httpx.ByteStream(b'[{"id":2,"title":"' + b"a" * 80 + b'"}]')
    )
    arr.routes["radarr/movie"] = response
    result = await main.search_library("a", "radarr")
    assert result.radarr is None and "oversized record" in result.errors["radarr"]
    assert response.is_closed


async def test_invalid_matching_row_closes_unfinished_http_stream_immediately(arr, monkeypatch):
    monkeypatch.setattr(client, "RESPONSE_CHUNK_BYTES", 32)
    response = httpx.Response(
        200, stream=httpx.ByteStream(b'[{"title":"Demo"},' + b" " * 512 + b"{}]")
    )
    arr.routes["radarr/movie"] = response
    result = await main.search_library("Demo", "radarr")
    assert result.radarr is None and "id" in result.errors["radarr"]
    assert response.is_closed


async def test_monitoring_audit_ignores_specials_and_preserves_intent(arr):
    arr.routes["radarr/movie"] = [
        {"id": 1, "monitored": False, "hasFile": False, "isAvailable": True},
        {"id": 2, "monitored": False, "hasFile": True, "isAvailable": True},
        {"id": 3, "monitored": False, "hasFile": False, "isAvailable": False},
    ]
    arr.routes["sonarr/series"] = [
        {
            "id": 7,
            "title": "Test",
            "monitored": True,
            "seasons": [
                {"seasonNumber": 0, "monitored": False},
                {"seasonNumber": 1, "monitored": False},
            ],
        },
        {
            "id": 8,
            "title": "Empty",
            "monitored": False,
            "seasons": [{"seasonNumber": 1, "monitored": True}],
            "statistics": {"episodeFileCount": 0},
        },
    ]
    result = await main.audit_monitoring(page_size=1)
    assert result.radarr and result.radarr.scanned == 3
    assert result.radarr.counts == {"unmonitored_movie": 1}
    assert result.sonarr and result.sonarr.scanned == 2
    assert result.sonarr.counts == {"season_off": 1, "series_off": 1, "empty_series": 1}
    assert result.sonarr.findings.total == 3 and result.sonarr.findings.has_more


async def test_monitoring_audit_classifies_skipped_episodes_including_specials(arr):
    arr.routes["sonarr/series/9"] = {
        "id": 9,
        "monitored": True,
        "seasons": [
            {"seasonNumber": 0, "monitored": False},
            {"seasonNumber": 1, "monitored": True},
        ],
    }
    ep = {
        "seriesId": 9,
        "monitored": True,
        "episodeNumber": 1,
        "hasFile": False,
        "seasonNumber": 1,
        "airDateUtc": "2018-01-02T00:00:00Z",
    }
    arr.routes["sonarr/episode"] = [
        {**ep, "id": 1, "seasonNumber": 0},
        {**ep, "id": 2, "monitored": False},
        {**ep, "id": 3, "monitored": False, "hasFile": True},
    ]
    result = await main.audit_monitoring(series_id=9)
    assert result.radarr is None and result.sonarr
    assert result.sonarr.counts == {"season_off": 1, "skipped_episode": 1}
    with pytest.raises(ValueError, match="Sonarr"):
        await main.audit_monitoring(service="radarr", series_id=9)
