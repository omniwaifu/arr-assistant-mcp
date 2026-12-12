"""Opt-in observations never turn an unavailable or partial measurement into a zero."""

import asyncio
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastmcp import Client

from arr_assistant_mcp import health, history, main, state
from arr_assistant_mcp.activity import Disk
from arr_assistant_mcp.client import ArrError
from arr_assistant_mcp.config import Connection, MaintenanceRules, ServerConfig

NOW = datetime(2026, 10, 18, 12, tzinfo=UTC)


def present[T](value: T | None) -> T:
    assert value is not None
    return value


class Clock:
    when = NOW

    @classmethod
    def now(cls, tz=UTC):
        return cls.when.astimezone(tz)


@pytest.fixture
def saved(healthy, tmp_path, monkeypatch):
    healthy.config.state_dir = tmp_path / "private state #1"
    monkeypatch.setattr(health, "datetime", Clock)
    monkeypatch.setattr(history, "datetime", Clock)
    monkeypatch.setattr(Clock, "when", NOW)
    return healthy


def sample(*, hours=0, free=800, total=1000, path="/media", count=0):
    return state.Sample(
        int((NOW + timedelta(hours=hours)).timestamp()),
        state.Counts(missing=count, queue=1, upgrades=0, failures_24h=0, incomplete=False),
        {state.mount(path): (total, free)},
    )


def disk(free=400, total=1000, path="/media"):
    return Disk(
        path=path,
        label=None,
        free_bytes=free,
        total_bytes=total,
        free_percent=100 * free / total if total and free <= total else None,
    )


def queued(arr, **updates):
    row = {
        "id": 1,
        "size": 1000,
        "sizeleft": 600,
        "downloadId": "private-id",
        "downloadClient": "private-client",
        "title": "Private Name",
        "status": "downloading",
    }
    row.update(updates)
    arr.routes["radarr/queue"] = {"totalRecords": 1, "records": [row]}
    return row


async def test_state_is_disabled_and_direct_writes_blocked_by_default(healthy):
    with pytest.raises(ArrError, match="ARR_MCP_STATE_DIR"):
        await main.record_snapshot()
    for report in (await main.get_library_history(), await main.get_storage_forecast()):
        assert report.errors.keys() == {"radarr", "sonarr"}
        assert all("ARR_MCP_STATE_DIR" in message for message in report.errors.values())
    assert not healthy.calls
    result = await main.get_maintenance_plan()
    assert not result.history_enabled and not result.forecasts and not result.report.errors
    assert not result.report.findings


async def test_reads_never_create_state_and_writes_require_explicit_writable_mode(saved):
    saved.config.read_only = True
    with pytest.raises(ArrError, match="read-only"):
        await main.record_snapshot()
    with pytest.raises(ArrError, match="read-only"):
        state.save(saved.config, {"radarr": sample()}, {})
    assert not saved.calls
    assert not present((await main.get_library_history()).radarr).observations
    assert present((await main.get_storage_forecast()).radarr)[0].status == "insufficient_history"
    queued(saved)
    assert not present((await main.get_stalled_downloads("radarr")).radarr).history_error
    plan = await main.get_maintenance_plan()
    assert plan.history_enabled and plan.last_snapshot == {"sonarr": None, "radarr": None}
    assert not saved.config.state_dir.exists()


async def test_private_snapshot_persists_across_restarts_and_is_read_only(saved, monkeypatch):
    queued(saved)
    saved.routes["radarr/diskspace"][0]["path"] = "/private/storage"
    saved.routes["radarr/health"] = [{"type": "warning", "message": "private alert"}]
    saved.routes["radarr/wanted/missing"]["totalRecords"] = 18
    async with Client(main.mcp) as client:
        snap = (await client.call_tool("record_snapshot", {})).structured_content
        assert snap["recorded"] == ["radarr", "sonarr"] and not snap["errors"]
        assert snap["counts"]["radarr"]["missing"] == 18
        assert snap["mounts"] == {"sonarr": 1, "radarr": 1}
        assert "private" not in str(snap).lower()
    path = state.location(saved.config)
    before = path.read_bytes()
    assert all(
        value not in before.lower()
        for value in [b"private", b"sensitive-", b"media.test", b"/media", b"api_key"]
    )
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700
    modified = path.stat().st_mtime_ns
    restarted = replace(saved.config, read_only=True)
    monkeypatch.setattr(main, "config", restarted)
    saved.calls.clear()
    report = await main.get_library_history()
    assert report.radarr and report.sonarr and report.radarr.latest and report.sonarr.latest
    assert not saved.calls and report.radarr.observations == 1
    assert report.radarr.latest.counts.queue == 1 and report.radarr.latest.counts.missing == 18
    assert report.sonarr.latest.counts.queue == 0 and report.sonarr.change is None
    await main.get_maintenance_plan()
    await main.get_storage_forecast()
    assert path.read_bytes() == before and path.stat().st_mtime_ns == modified
    assert list(path.parent.iterdir()) == [path]
    restarted.radarr_url += "/another"
    assert not present((await main.get_library_history()).radarr).observations
    restarted.sonarr_api_key = ""
    assert "sonarr" in (await main.get_library_history()).errors


async def test_hourly_coalescing_daily_closes_and_rolling_window(saved):
    for hours, count in ((-49, 12), (-48, 11), (-47.9, 10), (-24, 5), (-22, 7), (0, 4)):
        Clock.when = NOW + timedelta(hours=hours)
        saved.routes["radarr/wanted/missing"]["totalRecords"] = count
        await main.record_snapshot("radarr")
    result = await main.get_library_history()
    h = present(result.radarr)
    assert h.change and h.first and h.latest and result.sonarr
    assert not result.errors and h.observations == 5 and h.change.missing == -8
    assert h.first.counts.missing == 12 and h.latest.counts.missing == 4
    assert [r.counts.missing for r in h.daily] == [10, 7, 4]
    assert result.sonarr.observations == 0
    h = present((await main.get_library_history("radarr", days=1)).radarr)
    assert h.change
    assert h.observations == 3 and h.change.missing == -1


async def test_failed_metrics_and_truncation_do_not_become_zero(saved):
    await main.record_snapshot()
    Clock.when += timedelta(hours=2)
    saved.routes["radarr/wanted/missing"] = httpx.Response(500, text="sensitive-")
    saved.routes["radarr/history"] = {
        "totalRecords": 80,
        "records": [{"date": NOW.isoformat(), "eventType": "downloadFailed"}] * 50,
    }
    saved.routes["radarr/diskspace"][0]["totalSpace"] = 0
    saved.config.sonarr_api_key = ""
    result = await main.record_snapshot()
    assert result.recorded == ["radarr"] and "sonarr" in result.errors
    assert result.mounts["radarr"] == 0 and "radarr.history" in result.truncated
    counts = result.counts["radarr"]
    assert counts.incomplete and counts.missing is None and counts.failures_24h is None
    changes = present((await main.get_library_history()).radarr).change
    assert changes is not None
    assert changes.missing is None and changes.failures_24h is None and changes.queue == 0
    saved.config.radarr_api_key = ""
    assert not (await main.record_snapshot()).recorded


async def test_corrupt_and_foreign_state_fail_without_losing_live_results(saved):
    path = state.location(saved.config)
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE unrelated(x TEXT)")
    before = path.read_bytes()
    with pytest.raises(ArrError, match="Unrecognized"):
        await main.record_snapshot()
    assert path.read_bytes() == before
    path.write_bytes(b"not a database " * 24)
    queued(saved, status="failed")
    report = await main.get_maintenance_plan()
    assert report.report.status == "critical" and "radarr.snapshots" in report.report.errors
    assert "private" not in str(report.report.errors)
    queue = present((await main.get_stalled_downloads("radarr")).radarr)
    assert queue.history_error and queue.findings.items[0].reason == "download_failed"
    with pytest.raises(ArrError, match="Local history"):
        await main.record_snapshot()


async def test_history_directory_that_is_a_file_reports_an_error_instead_of_zero(saved):
    saved.config.state_dir.write_text("unrelated private file")
    result = await main.get_library_history("radarr")
    assert not result.radarr and "Local history" in result.errors["radarr"]
    assert "private" not in result.errors["radarr"]
    plan = await main.get_maintenance_plan("radarr")
    assert "radarr.snapshots" in plan.report.errors and not plan.last_snapshot
    with pytest.raises(ArrError, match="Local history"):
        await main.record_snapshot("radarr")
    assert saved.config.state_dir.read_text() == "unrelated private file"


async def test_symlink_is_not_followed(saved, tmp_path):
    target = tmp_path / "unrelated"
    target.write_text("private")
    path = state.location(saved.config)
    path.parent.mkdir()
    path.symlink_to(target)
    with pytest.raises(ArrError, match="symbolic"):
        await main.record_snapshot()
    assert "radarr" in (await main.get_library_history()).errors
    assert target.read_text() == "private"


async def test_concurrent_writes_newest_wins_in_a_bucket(saved):
    await asyncio.gather(
        *(
            asyncio.to_thread(
                state.save, saved.config, {"radarr": sample(hours=-n / 60, count=n)}, {}
            )
            for n in range(1, 11)
        )
    )
    report = present((await main.get_library_history()).radarr)
    assert report.observations == 1 and present(report.latest).counts.missing == 1
    assert state.save(saved.config, {"radarr": sample(hours=-36)}, {}) == []


def test_retention_prunes_old_rows_and_ignores_future_samples(saved):
    state.save(saved.config, {"radarr": sample(hours=-2161)}, {})
    state.save(saved.config, {"radarr": sample(hours=-2160)}, {})
    state.save(saved.config, {"radarr": sample()}, {})
    assert len(state.load(saved.config, "radarr", 90, NOW)) == 2
    with closing(sqlite3.connect(state.location(saved.config))) as db:
        assert db.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 2
    assert not state.load(saved.config, "radarr", 30, NOW - timedelta(hours=1))


async def test_observed_progress_restart_departure_and_readd(saved):
    row = queued(saved)
    await main.record_snapshot("radarr")
    Clock.when += timedelta(hours=12)
    await main.record_snapshot("radarr")
    Clock.when += timedelta(hours=12)

    async def issues():
        result = await main.get_stalled_downloads("radarr")
        return present(result.radarr).findings.items

    issue = (await issues())[0]
    assert issue.reason == "no_observed_progress" and issue.unchanged_since == NOW
    assert issue.progress_bytes_since_snapshot == 0
    assert (await main.get_library_health("radarr")).findings[0].kind == "no_observed_progress"
    row["sizeleft"] = 500
    assert not await issues()
    await main.record_snapshot("radarr")
    Clock.when += timedelta(hours=24)
    assert (await issues())[0].unchanged_since == NOW + timedelta(hours=24)
    saved.routes["radarr/queue"] = {"totalRecords": 0, "records": []}
    await main.record_snapshot("radarr")
    queued(saved, sizeleft=500)
    assert not await issues()


@pytest.mark.parametrize(
    "patch",
    [
        {"downloadId": "different"},
        {"downloadId": None},
        {"size": 1001},
        {
            "added": "2026-10-16T00:00:00Z",
            "status": "importing",
            "trackedDownloadState": "imported",
        },
        {"sizeleft": 0},
        {"sizeleft": None},
        {"sizeleft": 1002},
        {"downloadClient": "different"},
    ],
)
async def test_only_reliable_comparable_samples_can_prove_unchanged(saved, patch):
    row = queued(saved)
    await main.record_snapshot("radarr")
    Clock.when += timedelta(hours=25)
    row.update(patch)
    issues = present((await main.get_stalled_downloads("radarr")).radarr).findings.items
    assert not any(i.reason == "no_observed_progress" or i.unchanged_since for i in issues)


async def test_age_does_not_imply_stall_when_bytes_have_decreased(saved):
    row = queued(saved, added=(NOW - timedelta(days=2)).isoformat())
    await main.record_snapshot("radarr")
    Clock.when += timedelta(hours=2)
    row["sizeleft"] = 225
    issue = present((await main.get_stalled_downloads("radarr")).radarr).findings.items[0]
    assert issue.reason == "long_running" and issue.severity == "info"
    assert issue.progress_bytes_since_snapshot == 375 and issue.unchanged_since is None


def test_forecast_uses_daily_closes_and_resists_an_outlier():
    samples = [
        sample(hours=-hours, free=400 + hours // 24 * 100) for hours in [120, 96, 72, 48, 24]
    ]
    samples[2] = sample(hours=-72, free=50)
    samples.append(sample(hours=-22, free=490))
    result = history.estimate(disk(), samples, NOW, 10)
    assert result.daily_samples == 6 and result.status == "declining"
    assert result.consumption_bytes_per_day == 100
    assert result.days_to_reserve == 3 and result.days_to_full == 4
    assert result.first_observed_at == NOW - timedelta(days=5)


@pytest.mark.parametrize(
    "volume,readings,expected",
    [
        (disk(total=0), [], "unknown_capacity"),
        (disk(), [sample(hours=-72)], "insufficient_history"),
        (disk(), [sample(hours=-47), sample(hours=-24)], "insufficient_history"),
        (
            disk(),
            [sample(hours=-72), sample(hours=-48, total=1200), sample(hours=-24)],
            "capacity_changed",
        ),
        (disk(), [sample(hours=-72, path="/other"), sample(hours=-48)], "insufficient_history"),
        (
            disk(),
            [sample(hours=-48, free=350), sample(hours=-24, free=380)],
            "stable_or_recovering",
        ),
        (
            disk(),
            [sample(hours=-48, free=400), sample(hours=-24, free=400)],
            "stable_or_recovering",
        ),
    ],
)
def test_never_forecasts_a_deadline_without_an_observed_downward_trend(volume, readings, expected):
    result = history.estimate(volume, readings, NOW, 10)
    assert (
        result.status == expected and result.days_to_full is None and result.days_to_reserve is None
    )


def test_zero_free_or_below_reserve_is_reported_immediately():
    result = history.estimate(disk(0), [], NOW, 10)
    assert result.days_to_reserve == result.days_to_full == 0
    result = history.estimate(disk(49), [], NOW, 5)
    assert result.days_to_reserve == 0 and result.days_to_full is None


async def test_forecast_with_live_free_space_is_mount_and_service_specific(saved):
    for n in (3, 2, 1):
        state.save(saved.config, {"radarr": sample(hours=-24 * n, free=750 + n * 20)}, {})
    async with Client(main.mcp) as client:
        data = (
            await client.call_tool("get_storage_forecast", {"reserve_percent": 15})
        ).structured_content
    assert data["sonarr"][0]["status"] == "insufficient_history"
    assert data["radarr"][0]["status"] == "declining"
    assert data["radarr"][0]["days_to_reserve"] == 30
    assert data["radarr"][0]["days_to_full"] == 38
    assert set(saved.calls) == {"radarr/diskspace", "sonarr/diskspace"}
    saved.routes["sonarr/diskspace"] = httpx.Response(500)
    report = await main.get_storage_forecast(reserve_percent=0)
    assert present(report.radarr)[0].days_to_reserve == 38 and "sonarr" in report.errors


async def test_maintenance_thresholds_scope_and_no_implicit_record(saved):
    for n in (2, 1):
        state.save(saved.config, {"radarr": sample(hours=-24 * n, free=750 + n * 20)}, {})
    saved.config.rules = MaintenanceRules(
        reserve_percent=15, forecast_days=30, missing_limit=2, upgrade_limit=0, stalled_hours=6
    )
    saved.routes["radarr/wanted/missing"]["totalRecords"] = 2
    saved.routes["radarr/wanted/cutoff"]["totalRecords"] = 500
    queued(saved, added=(NOW - timedelta(hours=8)).isoformat())
    async with Client(main.mcp) as client:
        result = (
            await client.call_tool("get_maintenance_plan", {"service": "radarr"})
        ).structured_content
    assert [f["kind"] for f in result["report"]["findings"]] == [
        "long_running",
        "reserve_forecast",
        "missing",
    ]
    assert result["rules"]["upgrade_limit"] == 0 and not result["report"]["errors"]
    assert result["last_snapshot"]["radarr"]["counts"]["missing"] == 0
    assert present((await main.get_library_history("radarr")).radarr).observations == 2
    assert all(k.startswith("radarr/") for k in saved.calls)
    saved.config.rules = MaintenanceRules(reserve_percent=15, forecast_days=29, upgrade_limit=0)
    assert not (await main.get_maintenance_plan("radarr")).report.findings
    saved.routes["radarr/diskspace"][0]["freeSpace"] = 140
    assert (await main.get_library_health("radarr")).findings[0].kind == "low_space"
    assert not (await main.get_library_health("radarr", low_space_percent=0)).findings


async def test_optional_request_failure_keeps_arr_results(saved, monkeypatch):
    from arr_assistant_mcp import seerr

    async def unavailable(config, status, media_type, page, size):
        assert (status, media_type, page, size) == ("pending", "tv", 1, 3)
        raise ArrError("No Seerr connection.")

    saved.config.seerr = Connection("https://example.test", "test")
    monkeypatch.setattr(seerr, "listing", unavailable)
    result = await main.get_maintenance_plan("sonarr")
    assert "seerr" in result.report.errors and result.report.services["sonarr"].queue_total == 0
    assert not (await main.get_maintenance_plan(include_integrations=False)).report.errors


@pytest.mark.parametrize(
    "key,value",
    [
        ("STATE_DIR", "relative"),
        ("STALLED_HOURS", "0"),
        ("RESERVE_PERCENT", "105"),
        ("FORECAST_DAYS", "-2"),
        ("MISSING_LIMIT", "3.5"),
        ("UPGRADE_LIMIT", "1000001"),
    ],
)
def test_invalid_environment_names_the_setting_without_echoing_input(monkeypatch, key, value):
    monkeypatch.setenv("ARR_MCP_" + key, value)
    with pytest.raises(ValueError, match="ARR_MCP_" + key):
        ServerConfig.from_env()


def test_environment_parsing_and_non_disclosure(monkeypatch, tmp_path):
    monkeypatch.setenv("ARR_MCP_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ARR_MCP_STALLED_HOURS", "2")
    monkeypatch.setenv("ARR_MCP_MISSING_LIMIT", "0")
    monkeypatch.setenv("ARR_MCP_UPGRADE_LIMIT", "")
    cfg = ServerConfig.from_env()
    assert cfg.state_dir == Path(tmp_path) and str(tmp_path) not in repr(cfg)
    assert (
        cfg.rules.stalled_hours == 2
        and cfg.rules.missing_limit == 0
        and cfg.rules.upgrade_limit == 50
    )
