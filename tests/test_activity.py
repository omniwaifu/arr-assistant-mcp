from datetime import date

import httpx
import pytest
from fastmcp import Client

from arr_assistant_mcp import client, main


async def test_read_both_queues_through_mcp_with_service_specific_pagination(arr):
    arr.routes["radarr/queue"] = {
        "page": 2,
        "pageSize": 1,
        "totalRecords": 3,
        "records": [
            {
                "id": 200,
                "movieId": 4,
                "movie": {"title": "Primer"},
                "status": "downloading",
                "size": 2000.0,
                "sizeleft": 750,
                "timeleft": "00:02:00",
                "estimatedCompletionTime": "2026-11-02T01:00:00Z",
                "downloadClient": "Client",
                "downloadId": "hidden-info",
                "outputPath": "/hidden-info",
            }
        ],
    }
    arr.routes["sonarr/queue"] = {
        "page": 2,
        "pageSize": 1,
        "totalRecords": 2,
        "records": [
            {
                "id": 201,
                "seriesId": 42,
                "episodeId": 6,
                "series": {"title": "Test Show"},
                "episode": {"seasonNumber": 1, "episodeNumber": 7},
                "status": "completed",
                "trackedDownloadState": "importBlocked",
                "trackedDownloadStatus": "warning",
                "size": 100,
                "sizeLeft": 0,
                "errorMessage": "Import blocked",
                "statusMessages": [
                    {
                        "title": "Import blocked",
                        "messages": [
                            "Permission denied",
                            "https://media.test?apikey=hidden-info",
                            "X-Api-Key: sensitive-sonarr-key",
                        ],
                    }
                ],
            }
        ],
    }
    async with Client(main.mcp) as mcp:
        response = await mcp.call_tool("get_download_queue", {"page": 2, "page_size": 1})
    result = response.structured_content
    assert result["errors"] == {}
    assert "hidden-info" not in str(result) and "sensitive-" not in str(result)
    assert result["radarr"]["has_more"] is True
    assert result["sonarr"]["has_more"] is False
    movie = result["radarr"]["items"][0]
    assert (movie["movie_id"], movie["title"], movie["progress_percent"]) == (4, "Primer", 62.5)
    assert movie["time_left"] == "00:02:00"
    assert movie["estimated_completion_time"] == "2026-11-02T01:00:00Z"
    ep = result["sonarr"]["items"][0]
    assert (ep["series_id"], ep["episode_id"], ep["episode_number"]) == (42, 6, 7)
    assert ep["tracked_download_state"] == "importBlocked"
    assert ep["progress_percent"] == 100
    assert ep["messages"][:2] == ["Import blocked", "Permission denied"]
    paging = {"page": "2", "pageSize": "1"}
    assert arr.calls == {
        "radarr/queue": {**paging, "includeMovie": "true", "includeUnknownMovieItems": "true"},
        "sonarr/queue": {
            **paging,
            "includeSeries": "true",
            "includeEpisode": "true",
            "includeUnknownSeriesItems": "true",
        },
    }


@pytest.mark.parametrize(("size", "left"), [(0, 0), (100, -1), (30, 40), (50, None), (None, 0)])
async def test_unknown_queue_items_never_invent_progress(arr, size, left):
    arr.routes["radarr/queue"] = {
        "records": [{"id": 5, "title": "Unknown", "size": size, "sizeleft": left}],
        "totalRecords": 1,
    }
    response = await main.get_download_queue("radarr")
    assert response.radarr is not None
    item = response.radarr.items[0]
    assert item.title == "Unknown"
    assert item.movie_id is None
    assert item.progress_percent is None


@pytest.mark.parametrize(
    "malformed",
    [
        {},
        {"totalRecords": 1, "records": "private"},
        {"totalRecords": -1, "records": []},
        {"totalRecords": 1, "records": [{"statusMessages": ["bad"]}]},
        {"totalRecords": 1, "records": [{"statusMessages": [{"messages": "private"}]}]},
        {"totalRecords": 1, "records": [{"series": "private"}]},
        {"totalRecords": 1, "records": [{"id": "private"}]},
        {"totalRecords": 1, "page": 4, "records": [{}]},
        {"totalRecords": 2, "records": [{}, {}]},
        httpx.Response(503, text="private diagnostic"),
    ],
)
async def test_queue_partial_failure_is_not_hidden(arr, malformed):
    arr.routes["sonarr/queue"] = malformed
    arr.routes["radarr/queue"] = {"records": [], "totalRecords": 0}
    result = await main.get_download_queue(page_size=1)
    assert result.radarr is not None and result.radarr.total == 0
    assert result.sonarr is None and list(result.errors) == ["sonarr"]
    assert "private" not in str(result.errors)


@pytest.mark.parametrize("monitored", [True, False])
async def test_missing_media_passes_flag_and_reports_local_ids(arr, monitored):
    arr.routes["radarr/wanted/missing"] = {
        "totalRecords": 100,
        "records": [{"id": 2, "title": "Alien", "monitored": monitored, "hasFile": False}],
    }
    arr.routes["sonarr/wanted/missing"] = {
        "totalRecords": 1,
        "records": [
            {
                "id": 22,
                "seriesId": 5,
                "series": {"id": 5, "title": "Show", "monitored": True},
                "seasonNumber": 1,
                "episodeNumber": 1,
                "hasFile": False,
                "monitored": monitored,
                "airDateUtc": "2010-02-03T14:01:00Z",
            }
        ],
    }
    result = await main.get_missing_media(monitored=monitored, page_size=1)
    assert result.errors == {}
    assert result.radarr is not None and result.sonarr is not None
    assert result.radarr.items[0].movie_id == 2
    assert result.radarr.total == 100 and result.radarr.has_more
    ep = result.sonarr.items[0]
    assert ep.state == ("missing" if monitored else "unmonitored")
    assert ep.episode_id == 22 and ep.series_title == "Show"
    expected = {"page": "1", "pageSize": "1", "monitored": str(monitored).lower()}
    assert arr.calls["radarr/wanted/missing"] == expected
    assert arr.calls["sonarr/wanted/missing"] == {**expected, "includeSeries": "true"}


async def test_utc_calendar_with_multiple_releases_boundaries_and_timezones(arr):
    arr.routes["radarr/calendar"] = [
        {
            "id": 3,
            "title": "C",
            "inCinemas": "2028-02-28",
            "digitalRelease": "2028-02-29",
            "physicalRelease": "2028-03-01",
            "releaseDate": "2028-02-29",
            "monitored": True,
        },
        {
            "id": 2,
            "title": "B",
            "inCinemas": "2028-02-27",
            "digitalRelease": "2028-02-29",
            "physicalRelease": "2028-02-29",
            "monitored": True,
        },
        {"id": 1, "title": "A", "releaseDate": "2028-02-28T00:00:00Z", "monitored": True},
        {"id": 7, "title": "Unmonitored", "inCinemas": "2028-02-29", "monitored": False},
    ]
    base = {"seriesId": 4, "seasonNumber": 5, "episodeNumber": 6, "monitored": True}
    arr.routes["sonarr/calendar"] = [
        {**base, "id": 42, "airDateUtc": "2028-03-01T00:15:00+01:00", "series": {"title": "ABC"}},
        {**base, "id": 43, "airDateUtc": "2028-03-01T00:00:00Z"},
        {**base, "id": 44, "airDateUtc": "2028-02-29T12:00:00Z", "series": {"monitored": False}},
        {**base, "id": 45, "airDateUtc": None},
    ]
    async with Client(main.mcp) as mcp:
        response = await mcp.call_tool("get_upcoming", {"start": "2028-02-28", "days": 2})
    data = response.structured_content
    assert data["errors"] == {}
    assert (data["start"], data["end_exclusive"]) == ("2028-02-28", "2028-03-01")
    assert [(e["event_type"], e["media"]["title"]) for e in data["radarr"]["items"]] == [
        ("cinema", "C"),
        ("release", "A"),
        ("digital", "B"),
        ("digital", "C"),
        ("physical", "B"),
    ]
    assert data["sonarr"]["total"] == 1
    ep = data["sonarr"]["items"][0]
    assert ep["media"]["episode_id"] == 42
    assert ep["date_utc"] == "2028-02-29T23:15:00Z"
    expected = {
        "start": "2028-02-28T00:00:00Z",
        "end": "2028-03-01T00:00:00Z",
        "unmonitored": "false",
    }
    assert arr.calls["radarr/calendar"] == expected
    assert arr.calls["sonarr/calendar"] == {**expected, "includeSeries": "true"}

    result = await main.get_upcoming(
        1, start=date(2028, 2, 29), include_unmonitored=True, page_size=1
    )
    assert result.radarr is not None and result.sonarr is not None
    assert result.radarr.total == 4 and result.sonarr.total == 2
    assert result.sonarr.items[0].media.episode_id == 44
    assert arr.calls["sonarr/calendar"]["unmonitored"] == "true"


async def test_disks_do_not_double_count_shared_mounts_or_divide_by_zero(arr):
    disk = {"path": "/media", "label": "Storage", "totalSpace": 2**44, "freeSpace": 2**42}
    arr.routes["radarr/diskspace"] = [disk]
    arr.routes["sonarr/diskspace"] = [disk, {"path": "/tmp", "totalSpace": 0, "freeSpace": 0}]
    result = await main.get_disk_space()
    assert result.radarr is not None and result.sonarr is not None
    assert result.radarr == result.sonarr[:1]
    assert result.radarr[0].free_percent == 25
    assert result.radarr[0].free_bytes == 2**42
    assert result.sonarr[-1].free_percent is None


async def test_paged_and_disk_requests_retain_bounded_reader(arr, monkeypatch):
    monkeypatch.setattr(client, "MAX_RESPONSE_BYTES", 10)
    arr.routes["radarr/queue"] = {"records": [], "totalRecords": 0}
    arr.routes["radarr/diskspace"] = [{"path": "/media", "totalSpace": 400, "freeSpace": 80}]
    for fn in (main.get_download_queue, main.get_disk_space):
        result = await fn("radarr")
        assert "exceeded" in result.errors["radarr"]
        assert result.radarr is None


async def test_disk_checks_keep_impossible_percentages_unknown_and_isolate_invalid_mounts(arr):
    arr.routes["radarr/diskspace"] = [{"path": "/media", "totalSpace": 9, "freeSpace": 10}]
    arr.routes["sonarr/diskspace"] = [{"path": "/missing", "freeSpace": -1, "totalSpace": -1}]
    result = await main.get_disk_space()
    assert result.radarr is not None and result.radarr[0].free_percent is None
    assert result.sonarr is None and list(result.errors) == ["sonarr"]


async def test_queue_message_count_and_length_are_bounded(arr):
    warnings = {"messages": ["repeated", "repeated", "z" * 800, *map(str, range(20))]}
    arr.routes["radarr/queue"] = {
        "totalRecords": 1,
        "records": [{"statusMessages": [warnings]}],
    }
    result = await main.get_download_queue("radarr")
    assert result.radarr is not None
    assert result.radarr.items[0].messages == ["repeated", "z" * 400, "0", "1", "2", "3"]


@pytest.mark.parametrize("total", [0, 1])
async def test_paging_the_longer_queue_never_repeats_the_shorter_queue(arr, total):
    # Arr can send an earlier page again if this service has no second page.
    arr.routes["radarr/queue"] = {
        "page": 1,
        "pageSize": 1,
        "totalRecords": total,
        "records": [{"id": 80}] if total else [],
    }
    arr.routes["sonarr/queue"] = {
        "page": 2,
        "pageSize": 1,
        "totalRecords": 3,
        "records": [{"id": 90}],
    }
    result = await main.get_download_queue(page=2, page_size=1)
    assert not result.errors
    assert result.radarr is not None and result.sonarr is not None
    assert result.radarr.page == 2 and result.radarr.total == total
    assert not result.radarr.has_more and result.radarr.items == []
    assert result.sonarr.items[0].queue_id == 90 and result.sonarr.has_more


async def test_wrong_page_within_the_queue_is_still_an_error(arr):
    arr.routes["sonarr/queue"] = {
        "page": 1,
        "pageSize": 1,
        "totalRecords": 3,
        "records": [{"id": 90}],
    }
    result = await main.get_download_queue("sonarr", page=2, page_size=1)
    assert result.sonarr is None and "unexpected page" in result.errors["sonarr"]
