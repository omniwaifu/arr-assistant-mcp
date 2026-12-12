"""Combine independent Arr checks and report missing evidence explicitly."""

import asyncio
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from arr_assistant_mcp import activity, diagnostics, downloads, indexers, state
from arr_assistant_mcp.activity import Disk, QueueItem
from arr_assistant_mcp.client import ArrError, MediaServerAPI, message_text, records
from arr_assistant_mcp.config import Scope, Service
from arr_assistant_mcp.library import utc_time
from arr_assistant_mcp.models import Page

QUEUE_PAGE = 50
QUEUE_PAGES = 4
CHECK_TIMEOUT = 12
type Severity = Literal["critical", "warning", "info"]
PRIORITY = {"critical": 0, "warning": 1, "info": 2}


class Finding(BaseModel):
    service: str
    severity: Severity
    kind: str
    summary: str
    next_step: str
    count: int = 1
    examples: list[str] = Field(default_factory=list)


class ServiceSummary(BaseModel):
    queue_total: int | None = None
    queue_checked: int = 0
    missing_total: int | None = None
    upgrade_total: int | None = None
    recent_failures: int | None = None
    disks: list[Disk] | None = None


class Report(BaseModel):
    checked_at: datetime
    status: Literal["critical", "warning", "incomplete", "ok"] = "ok"
    services: dict[Service, ServiceSummary] = Field(default_factory=dict)
    integrations: dict[str, dict[str, int]] = Field(default_factory=dict)
    findings: list[Finding] = Field(default_factory=list)
    errors: dict[str, str] = Field(default_factory=dict)
    truncated: list[str] = Field(default_factory=list)

    def finish(self) -> "Report":
        self.findings.sort(key=lambda f: (PRIORITY[f.severity], -f.count, f.service, f.kind))
        if any(f.severity == "critical" for f in self.findings):
            self.status = "critical"
        elif any(f.severity == "warning" for f in self.findings):
            self.status = "warning"
        elif self.errors or self.truncated:
            self.status = "incomplete"
        else:
            self.status = "ok"
        return self


class QueueIssue(BaseModel):
    item: QueueItem
    transfer: downloads.Transfer | None = None
    reason: str
    severity: Severity
    summary: str
    next_step: str
    age_hours: float | None = None
    unchanged_since: datetime | None = None
    progress_bytes_since_snapshot: int | None = None


class QueueReview(BaseModel):
    checked: int
    queue_total: int
    truncated: bool
    client_errors: dict[downloads.ClientName, str]
    client_scan_truncated: bool
    history_error: str | None = None
    findings: Page[QueueIssue]


def services(scope: Scope) -> tuple[Service, ...]:
    return ("radarr", "sonarr") if scope == "all" else (scope,)


async def observe[T](errors: dict[str, str], name: str, read: Awaitable[T]) -> T | None:
    try:
        async with asyncio.timeout(CHECK_TIMEOUT):
            return await read
    except TimeoutError:
        errors[name] = "Check timed out."
    except ArrError as exc:
        errors[name] = str(exc)
    except ValidationError:
        errors[name] = "Invalid service response."
    return None


async def scan_queue(api: MediaServerAPI, service: Service) -> tuple[list[QueueItem], int, bool]:
    """Bound work on large queues and flag pages which shifted during the scan."""
    items = []
    seen = set()
    total = None
    incomplete = False
    for number in range(1, QUEUE_PAGES + 1):
        page = await activity.download_queue(api, service, number, QUEUE_PAGE)
        if total is not None and total != page.total:
            incomplete = True
        total = page.total
        for row in page.items:
            if row.queue_id is not None:
                if row.queue_id in seen:
                    incomplete = True
                    continue
                seen.add(row.queue_id)
            items.append(row)
        if not page.has_more or not page.items:
            break
    assert total is not None
    return items, total, incomplete or len(items) != total


def identify(
    row: QueueItem,
    now: datetime,
    hours: int,
    clients: downloads.DownloadReport,
    prior: state.Transfer | None = None,
) -> QueueIssue | None:
    age = (now - row.added_at).total_seconds() / 3600 if row.added_at else None
    reason, summary, next_step = diagnostics.explain_queue(row)
    transfer = downloads.match(row, clients)
    unchanged = None
    progress = None
    if prior is not None and row.remaining_bytes is not None:
        if row.remaining_bytes == prior.remaining:
            unchanged = state.instant(prior.since)
        if row.remaining_bytes <= prior.remaining:
            progress = prior.remaining - row.remaining_bytes
    if reason in {"downloading", "paused", "queued"}:
        if problem := downloads.problem(transfer):
            reason, summary, next_step = problem
    severity: Severity = "warning"
    if reason in {"import_blocked", "client_unavailable", "download_failed", "client_error"}:
        severity = "critical"
    elif reason in {"import_warning", "queue_warning", "paused", "ignored", "stalled"}:
        if reason in {"paused", "ignored"}:
            severity = "info"
    elif (
        reason in {"queued", "downloading"}
        and unchanged is not None
        and now - unchanged >= timedelta(hours=hours)
    ):
        reason = "no_observed_progress"
        summary = f"Bytes remaining match recorded readings spanning at least {hours} hours."
        next_step = "Check transfer availability and current speed in the download client."
    elif reason in {"queued", "downloading", "import_pending", "importing", "download_complete"}:
        if age is None or age < hours:
            return None
        reason = "long_running"
        if progress:
            severity = "info"
            summary = (
                f"In the queue for at least {hours} hours with progress since the last reading."
            )
            next_step = "Allow the transfer to finish and check the estimated completion time."
        else:
            summary = f"In the queue for at least {hours} hours. Progress is unverified."
            next_step = "Compare progress or inspect the download client before taking action."
    else:
        return None
    return QueueIssue(
        item=row,
        transfer=transfer,
        reason=reason,
        severity=severity,
        summary=summary,
        next_step=next_step,
        unchanged_since=unchanged,
        progress_bytes_since_snapshot=progress,
        age_hours=round(age, 2) if age is not None and age >= 0 else None,
    )


async def queue_issues(
    api: MediaServerAPI,
    service: Service,
    rows: list[QueueItem],
    now: datetime,
    hours: int,
    clients: downloads.DownloadReport,
    errors: dict[str, str],
) -> list[QueueIssue]:
    prior = {}
    if api.config.state_dir is not None and rows:
        prior = (
            await observe(
                errors,
                f"{service}.snapshots",
                asyncio.to_thread(state.baselines, api.config, service, now),
            )
            or {}
        )
    issues = []
    for row in rows:
        key = state.transfer_key(row)
        if issue := identify(row, now, hours, clients, prior.get(key) if key else None):
            issues.append(issue)
    return issues


async def review_queue(
    api: MediaServerAPI,
    service: Service,
    hours: int,
    page: int,
    page_size: int,
    clients: downloads.DownloadReport,
) -> QueueReview:
    rows, total, truncated = await scan_queue(api, service)
    now = datetime.now(UTC)
    errors: dict[str, str] = {}
    issues = await queue_issues(api, service, rows, now, hours, clients, errors)
    issues.sort(key=lambda i: (PRIORITY[i.severity], -(i.age_hours or 0), i.item.queue_id or 0))
    end = page * page_size
    return QueueReview(
        checked=len(rows),
        client_errors=clients.errors,
        history_error=errors.get(f"{service}.snapshots"),
        client_scan_truncated=any(q.truncated for q in clients.clients.values()),
        queue_total=total,
        truncated=truncated,
        findings=Page[QueueIssue](
            page=page,
            page_size=page_size,
            total=len(issues),
            has_more=end < len(issues),
            items=issues[end - page_size : end],
        ),
    )


def group_queue(service: Service, issues: list[QueueIssue]) -> list[Finding]:
    groups: dict[tuple[str, str], Finding] = {}
    for issue in issues:
        key = issue.reason, issue.summary
        if key not in groups:
            groups[key] = Finding(
                service=service,
                severity=issue.severity,
                kind=issue.reason,
                summary=issue.summary,
                next_step=issue.next_step,
                count=0,
            )
        group = groups[key]
        group.count += 1
        if len(group.examples) < 3:
            item = issue.item
            title = item.title or "Unknown title"
            if item.episode_id:
                title += f" (episode_id={item.episode_id})"
            elif item.movie_id:
                title += f" (movie_id={item.movie_id})"
            elif item.queue_id:
                title += f" (queue_id={item.queue_id})"
            group.examples.append(title[:240])
    return list(groups.values())


async def alerts(api: MediaServerAPI, service: Service) -> list[Finding]:
    findings = []
    for row in await api.get_list(service, "health"):
        if not (message := message_text(row.get("message"), api.config)):
            raise ArrError("Missing health message.")
        findings.append(
            Finding(
                service=service,
                severity="critical" if row.get("type") == "error" else "warning",
                kind="service_health",
                summary=message,
                next_step="Check System → Status in Arr.",
            )
        )
    return findings


async def recent_failures(api: MediaServerAPI, service: Service, now: datetime) -> tuple[int, bool]:
    data = await api.get_object(
        service,
        "history",
        page=1,
        pageSize=50,
        sortKey="date",
        sortDirection="descending",
        # Arr accepts the numeric DownloadFailed enum in this query, not its JSON label.
        eventType=4,
    )
    rows = records(data.get("records"))
    total = data.get("totalRecords")
    if type(total) is not int or total < len(rows) or len(rows) > 50:
        raise ArrError("Invalid Arr history page.")
    count = 0
    older = False
    for row in rows:
        when = utc_time(row.get("date"))
        if when is None or row.get("eventType") != "downloadFailed":
            raise ArrError("Arr did not return the requested failure history.")
        if now - timedelta(days=1) <= when <= now:
            count += 1
        if when < now - timedelta(days=1):
            older = True
    return count, total > len(rows) and not older


async def inspect_service(
    api: MediaServerAPI, service: Service, report: Report, low_space: float
) -> list[QueueItem] | None:
    summary = report.services[service] = ServiceSummary()
    if not api.config.api_key(service):
        report.errors[service] = f"{service.capitalize()} API key not configured."
        return None

    async def fetch[T](name: str, read: Awaitable[T]) -> T | None:
        return await observe(report.errors, f"{service}.{name}", read)

    queue, disks, alerts_found, missing, cutoff, failures = await asyncio.gather(
        fetch("queue", scan_queue(api, service)),
        fetch("disks", activity.disk_space(api, service)),
        fetch("health", alerts(api, service)),
        fetch("missing", activity.wanted_media(api, service, 1, 1, True)),
        fetch("cutoff", activity.wanted_media(api, service, 1, 1, True, cutoff=True)),
        fetch("history", recent_failures(api, service, report.checked_at)),
    )
    summary.disks = disks
    for d in disks or []:
        if d.free_percent is None:
            report.errors[f"{service}.space"] = "A mount has unknown capacity."
        elif d.free_percent <= low_space:
            report.findings.append(
                Finding(
                    service=service,
                    severity="critical" if d.free_percent <= low_space / 2 else "warning",
                    kind="low_space",
                    summary=f"{d.path} has {d.free_percent:g}% free.",
                    next_step="Check get_disk_space before requesting more downloads.",
                )
            )
    if alerts_found:
        report.findings.extend(alerts_found[:10])
        if len(alerts_found) > 10:
            report.truncated.append(f"{service}.health")
    if failures is not None:
        summary.recent_failures, cut = failures
        if cut:
            report.truncated.append(f"{service}.history")
        if summary.recent_failures:
            report.findings.append(
                Finding(
                    service=service,
                    severity="warning",
                    kind="recent_failures",
                    count=summary.recent_failures,
                    summary="Failed downloads in the last 24 hours.",
                    next_step="Review Arr history for later successful imports before retrying.",
                )
            )
    if missing is not None:
        summary.missing_total = missing.total
    if cutoff is not None:
        summary.upgrade_total = cutoff.total
    if queue is None:
        return None
    rows, summary.queue_total, cut = queue
    summary.queue_checked = len(rows)
    if cut:
        report.truncated.append(f"{service}.queue")
    return rows


async def _indexers(api: MediaServerAPI, report: Report, include: bool) -> None:
    if not include or not api.config.prowlarr.enabled:
        return
    result = await observe(report.errors, "prowlarr", indexers.inspect(api.config, 7, 1, 10))
    if not result:
        return
    report.integrations["prowlarr"] = {
        "total": result.indexers.total,
        "enabled": result.enabled,
        "backoff": result.backoff,
        "unknown": result.unknown,
    }
    report.errors.update({f"prowlarr.{k}": v for k, v in result.errors.items()})
    if result.unknown:
        report.errors.setdefault("prowlarr.status", "Some indexer states could not be checked.")
    if result.backoff or result.enabled == 0:
        report.findings.append(
            Finding(
                service="prowlarr",
                severity="warning",
                kind="indexers",
                count=result.backoff or 1,
                summary="Prowlarr has temporarily disabled indexers."
                if result.backoff
                else "Prowlarr has no enabled indexers.",
                next_step="Check get_indexer_health before repeating a search.",
                examples=[i.name for i in result.indexers.items if i.state == "backoff"][:3],
            )
        )


async def collect(
    api: MediaServerAPI,
    scope: Scope,
    hours: int,
    low_space: float,
    include_integrations: bool = True,
) -> tuple[Report, dict[Service, list[QueueItem]]]:
    report = Report(checked_at=datetime.now(UTC))
    selected = services(scope)
    queues, clients, _ = await asyncio.gather(
        asyncio.gather(*(inspect_service(api, svc, report, low_space) for svc in selected)),
        downloads.optional(api.config, include_integrations),
        _indexers(api, report, include_integrations),
    )
    for name, reason in clients.errors.items():
        report.errors[name] = reason
    for key, client in sorted(clients.clients.items()):
        report.integrations[key] = {
            "checked": client.transfers.total,
            "stalled": sum(t.state == "stalled" for t in client.transfers.items),
        }
        if client.truncated:
            report.truncated.append(key)
        if client.paused:
            report.findings.append(
                Finding(
                    service=key,
                    severity="info",
                    kind="client_paused",
                    summary="The download queue is paused.",
                    next_step="Check whether this was intentional.",
                )
            )
    scanned = {s: q for s, q in zip(selected, queues, strict=True) if q is not None}
    for service, rows in scanned.items():
        issues = await queue_issues(
            api, service, rows, report.checked_at, hours, clients, report.errors
        )
        report.findings.extend(group_queue(service, issues))
    report.errors = dict(sorted(report.errors.items()))
    report.truncated.sort()
    return report.finish(), scanned
