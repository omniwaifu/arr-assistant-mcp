"""Evidence-based health, never converting a failed call to zero findings."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastmcp import Client

from arr_assistant_mcp import health, main
from arr_assistant_mcp.client import ArrError


def ago(hours):
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat()


async def test_health_groups_repeated_import_problems_and_keeps_service_boundaries(healthy):
    rows = [
        {
            "id": n,
            "episodeId": n,
            "title": "Example",
            "downloadId": "secret",
            "trackedDownloadState": "importBlocked",
            "errorMessage": "Permission denied",
        }
        for n in range(1, 15)
    ]
    healthy.routes["sonarr/queue"] = {"totalRecords": 14, "records": rows}
    healthy.routes["sonarr/diskspace"][0]["freeSpace"] = 30
    healthy.routes["radarr/health"] = [
        {"type": "warning", "message": "https://secret bad sensitive-radarr-key"}
    ]
    healthy.routes["radarr/history"] = {
        "totalRecords": 2,
        "records": [{"eventType": "downloadFailed", "date": ago(n)} for n in (1, 25)],
    }
    healthy.routes["radarr/wanted/missing"]["totalRecords"] = 7
    async with Client(main.mcp) as c:
        data = (await c.call_tool("get_library_health", {})).structured_content
    assert data["status"] == "critical" and not data["errors"] and not data["truncated"]
    assert data["services"]["radarr"]["missing_total"] == 7
    assert data["services"]["radarr"]["recent_failures"] == 1
    assert healthy.calls["radarr/history"]["eventType"] == "4"
    assert data["services"]["sonarr"]["queue_checked"] == 14
    assert [i["kind"] for i in data["findings"]] == [
        "import_blocked",
        "low_space",
        "recent_failures",
        "service_health",
    ]
    issue = data["findings"][0]
    assert issue["count"] == 14 and len(issue["examples"]) == 3
    assert "permission" in issue["summary"] and "episode_id=" in issue["examples"][0]
    assert "secret" not in str(data) and "sensitive-" not in str(data)


async def test_clean_and_partially_unavailable_checks(healthy):
    report = await main.get_library_health()
    assert report.status == "ok" and report.findings == [] and not report.errors
    healthy.config.sonarr_api_key = ""
    healthy.routes["radarr/queue"] = httpx.Response(401, text="secret")
    healthy.routes["radarr/health"] = [{"type": "error"}]
    healthy.routes["radarr/history"] = {"records": [{"eventType": "grabbed"}], "totalRecords": 1}
    report = await main.get_library_health()
    assert report.status == "incomplete" and set(report.errors) == {
        "sonarr",
        "radarr.queue",
        "radarr.health",
        "radarr.history",
    }
    assert report.services["radarr"].queue_total is None
    assert report.services["radarr"].missing_total == 0
    assert "secret" not in str(report)


async def test_health_marks_limited_samples_and_ignores_out_of_scope_services(healthy, monkeypatch):
    monkeypatch.setattr(health, "QUEUE_PAGES", 1)
    healthy.routes["radarr/queue"] = {"records": [{"id": 12}], "totalRecords": 51}
    healthy.routes["radarr/history"] = {
        "records": [{"date": ago(2), "eventType": "downloadFailed"}],
        "totalRecords": 51,
    }
    report = await main.get_library_health("radarr")
    assert set(report.truncated) == {"radarr.queue", "radarr.history"}
    assert report.services["radarr"].recent_failures == 1
    assert all(path.startswith("radarr/") for path in healthy.calls)


async def test_queue_age_is_evidence_of_duration_not_inactivity(healthy):
    healthy.routes["radarr/queue"] = {
        "totalRecords": 6,
        "records": [
            {"id": 1, "added": ago(24), "status": "downloading"},
            {"id": 2, "added": ago(5), "status": "downloading"},
            {"id": 3, "added": ago(30), "status": "paused"},
            {"id": 4, "status": "failed"},
            {"id": 5, "added": "invalid", "status": "queued"},
            {"id": 6, "added": ago(30), "status": "delay"},
        ],
    }
    async with Client(main.mcp) as c:
        response = (
            await c.call_tool("get_stalled_downloads", {"service": "radarr", "page_size": 2})
        ).structured_content
    result = response["radarr"]
    assert result["checked"] == 6 and result["findings"]["total"] == 3
    assert result["findings"]["has_more"]
    assert [i["reason"] for i in result["findings"]["items"]] == ["download_failed", "long_running"]
    assert "unverified" in result["findings"]["items"][1]["summary"]
    second = (await main.get_stalled_downloads("radarr", page=2, page_size=2)).radarr
    assert second and second.findings.items[0].reason == "paused" and not second.findings.has_more


async def test_duplicate_queue_ids_and_bad_health_pages_are_not_overcounted(healthy):
    healthy.routes["sonarr/queue"] = {"totalRecords": 2, "records": [{"id": 1}, {"id": 1}]}
    healthy.routes["sonarr/history"] = {"totalRecords": -1, "records": []}
    healthy.routes["sonarr/diskspace"][0]["totalSpace"] = 0
    result = await main.get_library_health("sonarr")
    assert result.truncated == ["sonarr.queue"]
    assert set(result.errors) == {"sonarr.history", "sonarr.space"}
    assert result.services["sonarr"].queue_checked == 1


async def test_lookup_summarizes_all_rejections_without_exposing_release_links(arr):
    arr.routes["sonarr/episode/5"] = {
        "id": 5,
        "seriesId": 8,
        "seasonNumber": 1,
        "episodeNumber": 12,
    }
    rows = [
        {
            "title": "Episode",
            "downloadUrl": "https://secret",
            "guid": "secret",
            "magnetUrl": "secret",
            "rejections": ["Cutoff already met", "Cutoff already met", "https://secret"],
            "absoluteEpisodeNumbers": [12],
            "quality": {"quality": {"name": "WEB"}},
        },
        {"rejected": True, "temporarilyRejected": True, "rejections": ["Cutoff already met"]},
        {"approved": True},
        {"approved": False},
    ]
    arr.routes["sonarr/release"] = rows
    async with Client(main.mcp) as c:
        data = (
            await c.call_tool("explain_release_rejections", {"episode_id": 5, "page_size": 1})
        ).structured_content
    assert [data[k] for k in ("approved", "rejected", "temporary", "unknown")] == [1, 1, 1, 1]
    assert data["common_reasons"] == {"Cutoff already met": 2, "[url]": 1}
    assert "secret" not in str(data)
    assert data["releases"]["has_more"]
    assert data["releases"]["items"][0]["absolute_episode_numbers"] == [12]
    assert arr.calls["sonarr/release"] == {"episodeId": "5"}


async def test_interactive_search_does_not_guess_why_no_results(arr):
    arr.routes["radarr/movie/9"] = {"id": 9}
    arr.routes["radarr/release"] = []
    result = await main.explain_release_rejections(movie_id=9)
    assert not result.common_reasons and "no releases" in result.message
    assert arr.calls["radarr/release"] == {"movieId": "9"}
    arr.routes["radarr/release"] = [{"rejections": [{"secret": True}]}]
    with pytest.raises(ArrError, match="rejection"):
        await main.explain_release_rejections(movie_id=9)
