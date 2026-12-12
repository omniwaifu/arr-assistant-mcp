"""Explicit snapshots, daily activity changes and per-mount space estimates."""

import asyncio
import math
from datetime import UTC, date, datetime
from itertools import combinations
from statistics import median
from typing import Literal

from pydantic import BaseModel

from arr_assistant_mcp import activity, health, management, state
from arr_assistant_mcp.activity import Disk
from arr_assistant_mcp.client import ArrError, MediaServerAPI
from arr_assistant_mcp.config import Scope, Service

MIN_SPAN_SECONDS = 48 * 3600


class Snapshot(BaseModel):
    recorded_at: datetime
    recorded: list[Service]
    counts: dict[Service, state.Counts]
    mounts: dict[Service, int]
    errors: dict[str, str]
    truncated: list[str]


class Reading(BaseModel):
    observed_at: datetime
    counts: state.Counts


class Change(BaseModel):
    queue: int | None
    missing: int | None
    upgrades: int | None
    failures_24h: int | None


class History(BaseModel):
    days: int
    observations: int
    first: Reading | None
    latest: Reading | None
    change: Change | None
    daily: list[Reading]


class Forecast(BaseModel):
    disk: Disk
    status: Literal[
        "unknown_capacity",
        "insufficient_history",
        "capacity_changed",
        "stable_or_recovering",
        "declining",
    ]
    reserve_percent: float
    daily_samples: int
    first_observed_at: datetime
    measured_at: datetime
    consumption_bytes_per_day: float | None = None
    days_to_reserve: int | None = None
    days_to_full: int | None = None


def _readings(
    service: Service,
    report: health.Report,
    summary: health.ServiceSummary,
) -> state.Sample | None:
    mounts = {}
    for disk in summary.disks or []:
        if disk.free_percent is None:
            continue
        key = state.mount(disk.path)
        if key in mounts:
            raise ArrError("Duplicate disk paths in the same service.")
        if len(mounts) == state.MAX_MOUNTS:
            report.truncated.append(f"{service}.disks")
            break
        mounts[key] = (disk.total_bytes, disk.free_bytes)
    failures = None if f"{service}.history" in report.truncated else summary.recent_failures
    if not mounts and all(
        x is None
        for x in (summary.queue_total, summary.missing_total, summary.upgrade_total, failures)
    ):
        return None
    counts = state.Counts(
        queue=summary.queue_total,
        missing=summary.missing_total,
        upgrades=summary.upgrade_total,
        failures_24h=failures,
        incomplete=any(k.startswith(f"{service}.") for k in [*report.errors, *report.truncated]),
    )
    return state.Sample(int(report.checked_at.timestamp()), counts, mounts)


async def capture(api: MediaServerAPI, scope: Scope) -> Snapshot:
    management.require_writable(api)
    state.location(api.config)
    rules = api.config.rules
    report, queues = await health.collect(
        api, scope, rules.stalled_hours, rules.reserve_percent, False
    )
    samples = {}
    for service, summary in report.services.items():
        try:
            sample = _readings(service, report, summary)
        except ArrError as exc:
            report.errors[f"{service}.disks"] = str(exc)
            continue
        if sample is not None:
            samples[service] = sample
    written = await asyncio.to_thread(state.save, api.config, samples, queues)
    for service in samples:
        if service not in written:
            report.errors[f"{service}.snapshots"] = "A newer snapshot is already recorded."
    return Snapshot(
        recorded_at=report.checked_at,
        recorded=written,
        counts={s: samples[s].counts for s in written},
        mounts={s: len(samples[s].capacities) for s in written},
        errors=report.errors,
        truncated=report.truncated,
    )


def _reading(sample: state.Sample) -> Reading:
    return Reading(observed_at=state.instant(sample.observed), counts=sample.counts)


def _delta(first: int | None, last: int | None) -> int | None:
    return None if first is None or last is None else last - first


def summarize(samples: list[state.Sample], days: int) -> History:
    first = _reading(samples[0]) if samples else None
    latest = _reading(samples[-1]) if samples else None
    change = None
    if first and latest and len(samples) > 1:
        old, new = first.counts, latest.counts
        change = Change(
            queue=_delta(old.queue, new.queue),
            missing=_delta(old.missing, new.missing),
            upgrades=_delta(old.upgrades, new.upgrades),
            failures_24h=_delta(old.failures_24h, new.failures_24h),
        )
    daily = {state.instant(s.observed).date(): s for s in samples}
    return History(
        days=days,
        observations=len(samples),
        first=first,
        latest=latest,
        change=change,
        daily=[_reading(s) for s in daily.values()],
    )


async def get(api: MediaServerAPI, service: Service, days: int) -> History:
    samples = await asyncio.to_thread(state.load, api.config, service, days, datetime.now(UTC))
    return summarize(samples, days)


def estimate(disk: Disk, samples: list[state.Sample], now: datetime, reserve: float) -> Forecast:
    """Theil–Sen slope on daily free bytes since the last change in capacity."""
    forecast = Forecast(
        disk=disk,
        status="unknown_capacity",
        daily_samples=0,
        first_observed_at=now,
        measured_at=now,
        reserve_percent=reserve,
    )
    if disk.free_percent is None:
        return forecast
    key = state.mount(disk.path)
    daily: dict[date, tuple[int, int]] = {}
    resized = False
    for sample in samples:
        if key not in sample.capacities:
            continue
        total, free = sample.capacities[key]
        if total != disk.total_bytes:
            daily.clear()
            resized = True
            continue
        daily[state.instant(sample.observed).date()] = (sample.observed, free)
    now_ts = int(now.timestamp())
    daily[now.date()] = (now_ts, disk.free_bytes)
    start = next(iter(daily.values()))[0]
    forecast.first_observed_at = state.instant(start)
    forecast.daily_samples = len(daily)
    headroom = disk.free_bytes - disk.total_bytes * reserve / 100
    if headroom <= 0:
        forecast.days_to_reserve = 0
    if disk.free_bytes == 0:
        forecast.days_to_full = 0
    if len(daily) < 3 or now_ts - start < MIN_SPAN_SECONDS:
        forecast.status = "capacity_changed" if resized else "insufficient_history"
        return forecast
    rate = median(
        (a - b) * 86400 / (tb - ta) for (ta, a), (tb, b) in combinations(daily.values(), 2)
    )
    forecast.consumption_bytes_per_day = round(rate, 2)
    if rate <= 0:
        forecast.status = "stable_or_recovering"
        return forecast
    forecast.status = "declining"
    forecast.days_to_reserve = max(0, math.ceil(headroom / rate))
    forecast.days_to_full = math.ceil(disk.free_bytes / rate)
    return forecast


def forecasts(
    disks: list[Disk], samples: list[state.Sample], now: datetime, reserve: float
) -> list[Forecast]:
    if len(disks) > state.MAX_MOUNTS:
        raise ArrError(f"At most {state.MAX_MOUNTS} mounts per service can be forecast.")
    if len({d.path for d in disks}) != len(disks):
        raise ArrError("Duplicate disk paths in the same service.")
    return [estimate(d, samples, now, reserve) for d in disks]


async def forecast(
    api: MediaServerAPI, service: Service, days: int, reserve: float | None
) -> list[Forecast]:
    state.location(api.config)
    disks = await activity.disk_space(api, service)
    now = datetime.now(UTC)
    samples = await asyncio.to_thread(state.load, api.config, service, days, now)
    threshold = api.config.rules.reserve_percent if reserve is None else reserve
    return await asyncio.to_thread(forecasts, disks, samples, now, threshold)
