import httpx
import pytest
from fastmcp import Client

from arr_assistant_mcp import main
from arr_assistant_mcp.client import ArrError
from arr_assistant_mcp.library import Episode


def episode(ep_id, season, number, time):
    return {
        "id": ep_id,
        "seriesId": 7,
        "seasonNumber": season,
        "episodeNumber": number,
        "title": f"Episode {number}",
        "monitored": True,
        "hasFile": False,
        "airDateUtc": time,
    }


def setup_series(arr):
    arr.routes.update(
        {
            "sonarr/series/7": {"id": 7, "title": "Frieren", "monitored": True},
            "sonarr/episode": [
                episode(33, 0, 1, "2024-01-31T00:00:00Z"),
                episode(36, 1, 6, "2024-01-12T00:00:00Z"),
                episode(37, 1, 7, "2024-01-19T00:00:00Z"),
                episode(38, 1, 8, "2099-01-26T00:00:00Z"),
                episode(39, 2, 1, None),
                episode(35, 1, 5, "2024-01-05T00:00:00Z"),
            ],
            "sonarr/queue/details": [],
            "sonarr/history": {"records": []},
        }
    )


async def test_full_mcp_path_from_series_search_to_blocked_import(arr):
    setup_series(arr)
    arr.routes["sonarr/series"] = [arr.routes["sonarr/series/7"]]
    arr.routes["sonarr/queue/details"] = [
        {"episodeId": 1, "status": "failed", "errorMessage": "Unrelated"},
        {
            "episodeId": 37,
            "seriesId": 7,
            "status": "completed",
            "trackedDownloadState": "importBlocked",
            "trackedDownloadStatus": "warning",
            "statusMessages": [{"title": "Unable to import", "messages": ["Permission denied"]}],
            "outputPath": "private",
            "downloadId": "private",
        },
    ]
    arr.routes["sonarr/history"] = {
        "records": [
            {"episodeId": 38, "eventType": "downloadFailed", "date": "2024-01-24T00:00:00Z"},
            {
                "episodeId": 37,
                "eventType": "downloadFailed",
                "date": "2024-01-20T00:00:00Z",
                "data": {
                    "message": "Rejected https://indexer.test/private apiKey=private",
                    "token": "private",
                },
            },
            {
                "episodeId": 37,
                "eventType": "grabbed",
                "date": "2024-01-21T00:00:00Z",
                "sourceTitle": "private",
                "data": {"url": "private"},
            },
        ]
    }
    async with Client(main.mcp) as mcp:
        library = await mcp.call_tool("search_library", {"service": "sonarr", "query": "Frieren"})
        series_id = library.structured_content["sonarr"]["items"][0]["series_id"]
        details = await mcp.call_tool("get_series_details", {"series_id": series_id})
        assert details.structured_content["episodes"]["total"] == 6
        diagnosis = await mcp.call_tool("diagnose_media", {"series_id": series_id})
    result = diagnosis.structured_content
    assert result["state"] == "import_blocked" and result["queue_total"] == 1
    assert result["media"]["episode_id"] == 37
    assert "Permission denied" in result["queue"][0]["messages"]
    assert "private" not in str(result) and "Unrelated" not in str(result)
    assert [h["event_type"] for h in result["recent_history"]] == ["grabbed", "downloadFailed"]
    assert arr.calls["sonarr/queue/details"] == {"episodeIds": "37"}
    assert arr.calls["sonarr/history"] == {
        "episodeId": "37",
        "page": "1",
        "pageSize": "5",
        "sortKey": "date",
        "sortDirection": "descending",
    }


async def test_explicit_episode_and_specials_can_override_latest(arr):
    setup_series(arr)
    specific = await main.diagnose_media(series_id=7, season_number=1, episode_number=8)
    assert isinstance(specific.media, Episode)
    assert specific.state == "unaired" and specific.media.episode_id == 38
    special = await main.diagnose_media(series_id=7, season_number=0)
    assert isinstance(special.media, Episode)
    assert special.media.episode_id == 33
    assert arr.calls["sonarr/episode"] == {
        "includeEpisodeFile": "true",
        "seriesId": "7",
        "seasonNumber": "0",
    }

    with pytest.raises(ArrError, match="no record"):
        await main.diagnose_media(series_id=7, season_number=1, episode_number=123)
    with pytest.raises(ArrError, match="confirmed past air time"):
        await main.diagnose_media(series_id=7, season_number=2)


async def test_episode_id_does_not_scan_series_or_suggest_unmonitored_item_failed(arr):
    arr.routes["sonarr/episode/12"] = {
        **episode(12, 4, 3, "2024-12-01T00:00:00Z"),
        "series": {"id": 7, "title": "Test", "monitored": False},
    }
    arr.routes["sonarr/queue/details"] = []
    arr.routes["sonarr/history"] = {"records": []}
    result = await main.diagnose_media(episode_id=12)
    assert isinstance(result.media, Episode)
    assert result.media.series_title == "Test"
    assert result.state == "unmonitored"
    assert len(arr.calls) == 3


@pytest.mark.parametrize(
    ("movie", "queue", "history_type", "expected"),
    [
        ({"hasFile": True}, {}, "downloadFailed", "present"),
        ({"movieFileId": 1}, {"status": "downloading"}, None, "present"),
        ({"monitored": False}, {}, None, "unmonitored"),
        ({"isAvailable": False}, {}, None, "not_available"),
        ({}, {"status": "completed", "trackedDownloadState": "importing"}, None, "importing"),
        ({}, {"trackedDownloadState": "importPending"}, None, "import_pending"),
        ({}, {"status": "completed"}, None, "download_complete"),
        ({}, {"status": "paused"}, None, "paused"),
        ({}, {"status": "delay"}, None, "delayed"),
        ({}, {"trackedDownloadState": "ignored"}, None, "ignored"),
        ({}, {"status": "downloadClientUnavailable"}, None, "client_unavailable"),
        ({}, {"status": "downloading"}, "downloadFailed", "downloading"),
        ({}, {"status": "queued"}, None, "queued"),
        ({}, {"trackedDownloadStatus": "error"}, None, "queue_warning"),
        ({}, {"trackedDownloadState": "failedPending"}, None, "download_failed"),
        ({}, {}, "movieFileDeleted", "file_deleted"),
        ({}, {}, "downloadFailed", "recent_failure"),
        ({}, {}, "grabbed", "no_file"),
        ({}, {}, None, "no_file"),
        ({"movieFileId": None}, {}, None, "unknown"),
        ({"movieFileId": None, "movieFile": "invalid"}, {}, None, "unknown"),
        ({"movieFileId": None, "movieFile": {"id": 1}}, {}, None, "present"),
    ],
)
async def test_movie_diagnosis_preserves_current_evidence(
    arr, movie, queue, history_type, expected
):
    arr.routes["radarr/movie/2"] = {
        "id": 2,
        "title": "Primer",
        "monitored": True,
        "movieFileId": 0,
        **movie,
    }
    arr.routes["radarr/queue/details"] = [{"movieId": 4, "trackedDownloadState": "importBlocked"}]
    if queue:
        arr.routes["radarr/queue/details"].append({"movieId": 2, **queue})
    rows = [{"movieId": 1, "eventType": "downloadFailed", "date": "2025-11-01T23:00:00Z"}]
    if history_type:
        rows.append({"movieId": 2, "eventType": history_type, "date": "2024-11-01T23:00:00Z"})
    arr.routes["radarr/history"] = {"records": rows}

    result = await main.diagnose_media(movie_id=2)
    assert result.state == expected
    assert result.service == "radarr" and result.errors == {}
    assert arr.calls["radarr/queue/details"] == {"movieId": "2"}
    assert arr.calls["radarr/history"]["movieIds"] == "2"
    assert result.queue_total == int(bool(queue))
    assert len(result.recent_history) == int(bool(history_type))


async def test_old_failure_does_not_override_new_grab(arr):
    arr.routes["radarr/movie/1"] = {"id": 1, "hasFile": False}
    arr.routes["radarr/queue/details"] = []
    arr.routes["radarr/history"] = {
        "records": [
            {"movieId": 1, "eventType": "downloadFailed", "date": "2021-09-19T01:00:00Z"},
            {"movieId": 1, "eventType": "grabbed", "date": "2021-09-21T01:00:00Z"},
        ]
    }
    result = await main.diagnose_media(movie_id=1)
    assert result.state == "no_file" and "unconfirmed" in result.summary


async def test_partial_diagnosis_distinguishes_a_failed_request_from_empty_evidence(arr):
    arr.routes["radarr/movie/1"] = {"id": 1, "hasFile": False}
    arr.routes["radarr/queue/details"] = httpx.Response(500, text="sensitive-radarr-key")
    arr.routes["radarr/history"] = {"records": [{"movieId": 1, "eventType": "downloadFailed"}]}
    result = await main.diagnose_media(movie_id=1)
    assert result.state == "unknown"
    assert set(result.errors) == {"queue", "history"}
    assert result.queue_total is None
    assert "sensitive" not in str(result)

    arr.routes["radarr/queue/details"] = [{"movieId": 1, "status": "downloading"}]
    result = await main.diagnose_media(movie_id=1)
    assert result.state == "downloading" and list(result.errors) == ["history"]


@pytest.mark.parametrize("data", [{"id": 2}, [], httpx.Response(404), {"id": "sensitive-test"}])
async def test_diagnosis_stops_if_source_item_is_absent_invalid_or_wrong(arr, data):
    arr.routes["radarr/movie/1"] = data
    with pytest.raises(ArrError) as error:
        await main.diagnose_media(movie_id=1)
    assert list(arr.calls) == ["radarr/movie/1"]
    assert "sensitive" not in str(error.value)


@pytest.mark.parametrize(
    ("warning", "explanation", "advice"),
    [
        (
            "No files found are eligible for import in /downloads/show",
            "no eligible files",
            "completed download folder",
        ),
        ("Permission denied", "permission error", "access"),
        ("Access to the path '/shows' is denied", "permission error", "access"),
        ("No space left on device", "insufficient space", "get_disk_space"),
        ("Unrecognized upstream warning", "import warning", "Activity"),
    ],
)
async def test_import_warning_beats_ordinary_pending_and_preserves_evidence(
    arr, warning, explanation, advice
):
    setup_series(arr)
    arr.routes["sonarr/queue/details"] = [
        *[{"episodeId": 37, "trackedDownloadState": "importPending"} for _ in range(6)],
        {
            "episodeId": 37,
            "status": "completed",
            "trackedDownloadState": "importPending",
            "trackedDownloadStatus": "warning",
            "statusMessages": [{"messages": [warning]}],
            "quality": {"quality": {"name": "WEBDL-1080p"}},
        },
    ]
    result = await main.diagnose_media(series_id=7)
    assert result.state == "import_warning" and explanation in result.summary
    assert result.next_step is not None and advice in result.next_step
    assert result.queue_total == 7 and len(result.queue) == 5
    assert result.queue[0].messages == [warning]
    assert result.queue[0].quality == "WEBDL-1080p"


async def test_existing_file_does_not_hide_an_upgrade_import_problem(arr):
    arr.routes["radarr/movie/1"] = {"id": 1, "hasFile": True}
    arr.routes["radarr/queue/details"] = [{"movieId": 1, "trackedDownloadState": "importBlocked"}]
    arr.routes["radarr/history"] = {"records": []}
    result = await main.diagnose_media(movie_id=1)
    assert result.state == "present"
    assert "blocked import" in result.summary


async def test_ambiguous_episode_numbers_need_an_id_before_fetching_evidence(arr):
    setup_series(arr)
    arr.routes["sonarr/episode"].append(episode(40, 1, 7, "2024-01-20T00:00:00Z"))
    with pytest.raises(ArrError, match="episode_id"):
        await main.diagnose_media(series_id=7, season_number=1, episode_number=7)
    assert set(arr.calls) == {"sonarr/series/7", "sonarr/episode"}


async def test_invalid_air_times_cannot_win_latest_episode_selection(arr):
    setup_series(arr)
    arr.routes["sonarr/episode"].extend(
        [
            episode(40, 1, 9, "0001-01-01T00:00:00+08:00"),
            episode(41, 1, 10, "not a timestamp"),
        ]
    )
    diagnosis = await main.diagnose_media(series_id=7)
    assert isinstance(diagnosis.media, Episode)
    assert diagnosis.media.episode_id == 37


async def test_invalid_queue_evidence_does_not_leak_or_imply_an_empty_queue(arr):
    setup_series(arr)
    arr.routes["sonarr/queue/details"] = [{"episodeId": 37, "status": {"secret": "private"}}]
    diagnosis = await main.diagnose_media(series_id=7)
    assert "queue" in diagnosis.errors and "private" not in str(diagnosis)
    assert diagnosis.state == "unknown" and diagnosis.queue_total is None
