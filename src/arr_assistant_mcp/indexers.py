"""Prowlarr indexer availability and aggregate query statistics, without provider settings."""

from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field, StrictBool, ValidationError

from arr_assistant_mcp.client import ArrError, Record, message_text, records
from arr_assistant_mcp.config import ServerConfig
from arr_assistant_mcp.library import utc_time
from arr_assistant_mcp.models import ArrId, Page
from arr_assistant_mcp.remote import as_object, session


class Indexer(BaseModel):
    indexer_id: ArrId
    name: str
    enabled: StrictBool
    protocol: str | None
    state: Literal["disabled", "backoff", "enabled", "unknown"]
    disabled_until: datetime | None
    last_failure: datetime | None
    queries: int | None = Field(ge=0)
    failed_queries: int | None = Field(ge=0)
    average_response_ms: int | None


class IndexerReport(BaseModel):
    since: datetime
    enabled: int
    backoff: int
    unknown: int
    indexers: Page[Indexer]
    errors: dict[str, str] = Field(default_factory=dict)


def _by_id(value: object) -> dict[int, Record]:
    result = {}
    for row in records(value, source="Prowlarr"):
        ident = row.get("indexerId")
        if type(ident) is not int or ident <= 0 or ident in result:
            raise ArrError("Invalid Prowlarr indexer ID.")
        result[ident] = row
    return result


async def inspect(config: ServerConfig, days: int, page: int, size: int) -> IndexerReport:
    now = datetime.now(UTC)
    since = now - timedelta(days=days)
    errors = {}
    async with session("Prowlarr", config.prowlarr) as remote:
        providers = records(await remote.get("/api/v1/indexer"), source="Prowlarr")
        try:
            statuses = _by_id(await remote.get("/api/v1/indexerstatus"))
        except ArrError as exc:
            errors["status"] = str(exc)
            statuses = {}
        try:
            response = as_object(
                await remote.get(
                    "/api/v1/indexerstats", startDate=since.isoformat(), endDate=now.isoformat()
                ),
                "Prowlarr",
            )
            stats = _by_id(response.get("indexers"))
        except ArrError as exc:
            errors["statistics"] = str(exc)
            stats = {}
    rows = []
    seen = set()
    for provider in providers:
        ident = provider.get("id")
        name = message_text(provider.get("name"), config)
        if type(ident) is not int or ident in seen or not name or "enable" not in provider:
            raise ArrError("Invalid Prowlarr indexer metadata.")
        seen.add(ident)
        status = statuses.get(ident, {})
        counts = stats.get(ident, {})
        until = utc_time(status.get("disabledTill"))
        if provider.get("enable") is False:
            state = "disabled"
        elif "status" in errors or (status.get("disabledTill") and not until):
            state = "unknown"
        elif until and until > now:
            state = "backoff"
        else:
            state = "enabled"
        try:
            rows.append(
                Indexer(
                    indexer_id=ident,
                    name=name,
                    enabled=provider["enable"],
                    state=state,
                    protocol=message_text(provider.get("protocol"), config),
                    disabled_until=until,
                    last_failure=utc_time(status.get("mostRecentFailure")),
                    queries=counts.get("numberOfQueries"),
                    failed_queries=counts.get("numberOfFailedQueries"),
                    average_response_ms=counts.get("averageResponseTime"),
                )
            )
        except ValidationError:
            raise ArrError("Invalid Prowlarr indexer metadata.") from None
    rows.sort(
        key=lambda r: (
            r.state != "backoff",
            r.state != "unknown",
            -(r.failed_queries or 0),
            r.name.casefold(),
            r.indexer_id,
        )
    )
    end = page * size
    return IndexerReport(
        since=since,
        enabled=sum(i.enabled for i in rows),
        backoff=sum(i.state == "backoff" for i in rows),
        unknown=sum(i.state == "unknown" for i in rows),
        indexers=Page[Indexer](
            items=rows[end - size : end],
            page=page,
            page_size=size,
            total=len(rows),
            has_more=end < len(rows),
        ),
        errors=errors,
    )
