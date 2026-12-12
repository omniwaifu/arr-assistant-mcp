"""Run configured maintenance checks on demand, without scheduling or executing actions."""

import asyncio

from pydantic import BaseModel

from arr_assistant_mcp import health, history, seerr, state
from arr_assistant_mcp.client import MediaServerAPI
from arr_assistant_mcp.config import MaintenanceRules, Scope, Service


class Plan(BaseModel):
    rules: MaintenanceRules
    history_enabled: bool
    last_snapshot: dict[Service, history.Reading | None]
    forecasts: dict[Service, list[history.Forecast]]
    report: health.Report


def _backlogs(plan: Plan, service: Service, summary: health.ServiceSummary) -> None:
    for kind, count, limit, title, tool in (
        (
            "missing",
            summary.missing_total,
            plan.rules.missing_limit,
            "Monitored items on the missing list",
            "get_missing_media",
        ),
        (
            "upgrades",
            summary.upgrade_total,
            plan.rules.upgrade_limit,
            "Items below the configured quality cutoff",
            "get_upgrade_candidates",
        ),
    ):
        if limit and count is not None and count >= limit:
            plan.report.findings.append(
                health.Finding(
                    service=service,
                    severity="info",
                    kind=kind,
                    count=count,
                    summary=f"{title} reached the configured threshold of {limit}.",
                    next_step=f'Inspect {tool}(service="{service}") before considering a search.',
                )
            )


async def _outlook(api: MediaServerAPI, plan: Plan, service: Service) -> None:
    report = plan.report
    if not plan.history_enabled or not api.config.api_key(service):
        return
    samples = await health.observe(
        report.errors,
        f"{service}.snapshots",
        asyncio.to_thread(state.load, api.config, service, state.RETENTION_DAYS, report.checked_at),
    )
    if samples is None:
        return
    plan.last_snapshot[service] = history.summarize(samples, state.RETENTION_DAYS).latest
    disks = report.services[service].disks
    if disks is None:
        return
    forecasts = await health.observe(
        report.errors,
        f"{service}.forecast",
        asyncio.to_thread(
            history.forecasts, disks, samples, report.checked_at, plan.rules.reserve_percent
        ),
    )
    if forecasts is None:
        return
    plan.forecasts[service] = forecasts
    for forecast in forecasts:
        days = forecast.days_to_reserve
        if days is not None and 0 < days <= plan.rules.forecast_days:
            report.findings.append(
                health.Finding(
                    service=service,
                    kind="reserve_forecast",
                    severity="warning",
                    summary=(
                        f"{forecast.disk.path} may reach {plan.rules.reserve_percent}% free "
                        f"in about {days} {'day' if days == 1 else 'days'}."
                    ),
                    next_step="Review get_storage_forecast and check for planned storage changes.",
                )
            )


async def _requests(api: MediaServerAPI, report: health.Report, scope: Scope) -> None:
    kind: seerr.Scope = "movie" if scope == "radarr" else "tv" if scope == "sonarr" else "all"
    pending = await health.observe(
        report.errors, "seerr", seerr.listing(api.config, "pending", kind, 1, 3)
    )
    if pending is None:
        return
    report.integrations["seerr"] = {"pending": pending.total}
    if pending.total:
        report.findings.append(
            health.Finding(
                service="seerr",
                kind="pending_requests",
                severity="info",
                count=pending.total,
                summary="Requests awaiting a decision.",
                next_step=f'Review get_requests(status="pending", media_type="{kind}").',
                examples=[f"request_id={item.request_id}" for item in pending.items],
            )
        )


async def plan(api: MediaServerAPI, scope: Scope, include_integrations: bool) -> Plan:
    rules = api.config.rules
    report, _ = await health.collect(
        api, scope, rules.stalled_hours, rules.reserve_percent, include_integrations
    )
    result = Plan(
        rules=rules,
        history_enabled=api.config.state_dir is not None,
        last_snapshot={},
        forecasts={},
        report=report,
    )
    checks = [_outlook(api, result, service) for service in report.services]
    if include_integrations and api.config.seerr.enabled:
        checks.append(_requests(api, report, scope))
    await asyncio.gather(*checks)
    for service, summary in report.services.items():
        _backlogs(result, service, summary)
    report.errors = dict(sorted(report.errors.items()))
    report.finish()
    return result
