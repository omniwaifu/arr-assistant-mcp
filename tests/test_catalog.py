"""Regression checks for the six original tools, including simulated POSTs only."""

import json
from functools import partial

import httpx
import pytest

from arr_assistant_mcp import client, main
from arr_assistant_mcp.client import ArrError, MediaServerAPI


async def test_movie_lookup_keeps_catalog_order_and_the_original_ten_result_limit(arr):
    arr.routes["radarr/movie/lookup"] = [
        {"title": "Alien", "year": 1979, "tmdbId": 348, "remotePoster": "poster.jpg"},
        *[{"tmdbId": i} for i in range(12)],
    ]
    data = await main.search_movies("Alien & more")
    assert arr.calls == {"radarr/movie/lookup": {"term": "Alien & more"}}
    assert data["total_found"] == 10
    assert data["searched_query"] == "Alien & more"
    assert [m["tmdb_id"] for m in data["results"]] == [348, *range(9)]
    assert data["results"][0] == {
        "title": "Alien",
        "year": 1979,
        "overview": "No overview available",
        "poster_path": "poster.jpg",
        "tmdb_id": 348,
        "tvdb_id": None,
        "media_type": "movie",
    }

    arr.routes["radarr/movie/lookup"] = []
    result = await main.search_movies("Nothing")
    assert not result["results"] and "No movies found" in result["message"]


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("private host"),
        httpx.Response(502, text="private page"),
        httpx.Response(200, text="private page"),
        [{"year": "private invalid year"}],
    ],
)
async def test_lookup_failures_do_not_expose_invalid_responses(arr, failure):
    arr.routes["radarr/movie/lookup"] = arr.routes["sonarr/series/lookup"] = failure
    result = await main.search_movies("Example")
    assert result["error"] and result["results"] == [] and "private" not in str(result)
    with pytest.raises(ArrError) as error:
        await main.search_and_add_show("Example", auto_add=True)
    assert "private" not in str(error.value)


async def test_missing_key_and_embedded_credentials_in_config(arr):
    arr.config.radarr_api_key = ""
    arr.config.radarr_url = "https://private:user@media.test:8888/radarr?token=private#private"
    arr.routes["sonarr/system/status"] = {"version": "4.0"}
    assert "API key" in (await main.search_movies("Example"))["error"]
    result = await main.test_config()
    assert "radarr_url" not in result and "media.test" not in str(result)
    assert result["radarr_connectivity"] == "no_api_key"
    assert result["sonarr_version"] == "4.0"
    assert "private" not in str(result) and "sensitive-" not in str(result)
    assert arr.calls == {"sonarr/system/status": {}}


@pytest.mark.parametrize(
    ("matches", "reason"),
    [
        ([], "found 0"),
        ([{"title": "Unknown"}], "no TVDB ID"),
        ([{"title": "Unknown", "tvdbId": True}], "no TVDB ID"),
        ([{"title": "Unknown", "tvdbId": -1}], "no TVDB ID"),
        ([{"title": f"Show {n}", "tvdbId": n} for n in range(1, 8)], "found 7"),
    ],
)
async def test_auto_add_reports_actual_match_count_and_never_posts_ambiguous_shows(
    arr, matches, reason
):
    arr.routes["sonarr/series/lookup"] = matches
    response = await main.search_and_add_show("Show", auto_add=True)
    outcome = response.auto_add_result
    assert outcome is not None and not outcome.success
    assert reason in outcome.message
    assert len(response.results) == min(len(matches), 5)
    assert arr.calls == {"sonarr/series/lookup": {"term": "Show"}}


async def test_add_tools_use_correct_ids_search_flags_and_root_precedence(arr, monkeypatch):
    arr.config.radarr_root_folder = "/movies"
    arr.config.sonarr_root_folder = "/tv"
    arr.config.quality_profile_id = 4
    arr.routes["sonarr/series/lookup"] = [{"title": "Example", "tvdbId": 33}]
    writes = []

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return await arr.handle(request)
        assert request.method == "POST"
        assert request.url.host == "media.test"
        service, path = request.url.path.lstrip("/").split("/api/v3/")
        assert request.headers["X-Api-Key"] == arr.config.api_key(service)
        writes.append((service, path, json.loads(request.content)))
        return httpx.Response(201, json={"id": len(writes)})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        monkeypatch.setattr(client, "MediaServerAPI", partial(MediaServerAPI, client=mock))
        movie = await main.add_movie_by_id(603)
        series = await main.add_show_by_tvdb_id(22, "Test", "/anime")
        selected = await main.search_and_add_show("Example", auto_add=True)
    assert selected.auto_add_result is not None
    assert [r.media_id for r in (movie, series, selected.auto_add_result)] == [1, 2, 3]
    common = {"qualityProfileId": 4, "monitored": True}
    show = {**common, "seasonFolder": True, "addOptions": {"searchForMissingEpisodes": True}}
    assert writes == [
        (
            "radarr",
            "movie",
            {
                **common,
                "title": "Movie (TMDb ID: 603)",
                "tmdbId": 603,
                "minimumAvailability": "announced",
                "rootFolderPath": "/movies",
                "addOptions": {"searchForMovie": True},
            },
        ),
        ("sonarr", "series", {**show, "title": "Test", "tvdbId": 22, "rootFolderPath": "/anime"}),
        ("sonarr", "series", {**show, "title": "Example", "tvdbId": 33, "rootFolderPath": "/tv"}),
    ]


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(502, text="<html>private</html>"), "HTTP 502"),
        (httpx.Response(400, json={"body": "private"}), "HTTP 400"),
        (
            httpx.Response(
                400,
                json=[
                    {
                        "errorMessage": (
                            "Duplicate https://private/ token=private Bearer private "
                            "sensitive-radarr-key sensitive-sonarr-key"
                        )
                    }
                ],
            ),
            "Duplicate",
        ),
        (httpx.Response(201, json=["private"]), "invalid response"),
    ],
)
async def test_add_validation_messages_omit_secrets_and_proxy_pages(arr, response, expected):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: response)) as mock:
        api = MediaServerAPI(arr.config, mock)
        result = await api.add_movie_to_radarr(603, "Example", "/movies")
    assert not result.success and expected in result.message
    assert "sensitive-" not in result.message and "private" not in result.message


async def test_profile_overrides_on_all_add_paths_leave_the_default_intact(arr, monkeypatch):
    arr.config.quality_profile_id = 1
    arr.config.radarr_quality_profile_id = 2
    arr.config.sonarr_quality_profile_id = 5
    arr.config.radarr_root_folder = "/movies"
    arr.config.sonarr_root_folder = "/shows"
    arr.routes["sonarr/series/lookup"] = [{"title": "Test", "tvdbId": 7}]
    profiles = []

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return await arr.handle(request)
        assert request.method == "POST"
        profiles.append(json.loads(request.content)["qualityProfileId"])
        return httpx.Response(201, json={"id": 8})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock:
        monkeypatch.setattr(client, "MediaServerAPI", partial(MediaServerAPI, client=mock))
        await main.add_movie_by_id(603, quality_profile_id=3)
        await main.add_show_by_tvdb_id(22, "Test", quality_profile_id=6)
        await main.search_and_add_show("Test", auto_add=True, quality_profile_id=4)
        await main.add_movie_by_id(604)
        await main.add_show_by_tvdb_id(23, "Test")
        await main.search_and_add_show("Test", auto_add=True)
    assert profiles == [3, 6, 4, 2, 5, 5] and arr.config.quality_profile_id == 1
