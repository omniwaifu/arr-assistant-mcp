"""Compose the guarded single-item operations. No wildcard targets or implicit retries."""

from collections import Counter
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError

from arr_assistant_mcp import management, searches
from arr_assistant_mcp.client import ArrError, MediaServerAPI
from arr_assistant_mcp.confirmation import PREVIEW_SECONDS
from arr_assistant_mcp.library import MediaRef
from arr_assistant_mcp.management import ActionResult, Operation, Outcome, require_writable
from arr_assistant_mcp.models import ArrId


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    movie_id: ArrId | None = None
    series_id: ArrId | None = None
    episode_id: ArrId | None = None

    def reference(self) -> MediaRef:
        return MediaRef.select(self.movie_id, self.series_id, self.episode_id)


Targets = Annotated[list[Target], Field(min_length=1, max_length=10)]


@dataclass(frozen=True)
class PendingBatch:
    operation: Operation
    monitored: bool | None
    quality_profile_id: int | None
    items: tuple[tuple[Target, str], ...]


class ItemResult(BaseModel):
    target: Target
    status: Outcome
    message: str
    action: ActionResult | None = None


class BatchResult(BaseModel):
    operation: Operation
    phase: Literal["preview", "apply"]
    counts: dict[str, int]
    results: list[ItemResult]
    confirmation_token: str | None = None
    expires_in_seconds: int | None = None


def validate(
    operation: Operation, targets: Targets, monitored: bool | None, profile: int | None
) -> None:
    refs = [target.reference() for target in targets]
    if not 1 <= len(refs) <= 10 or len(set(refs)) != len(refs):
        raise ValueError("Provide 1–10 distinct targets.")
    if (monitored is not None) != (operation == "set_monitoring"):
        raise ValueError("Specify monitored only for set_monitoring.")
    if (profile is not None) != (operation == "set_quality_profile"):
        raise ValueError("Specify quality_profile_id only for set_quality_profile.")
    kinds = {r.kind for r in refs}
    if operation == "set_quality_profile" and (len(kinds) != 1 or "episode" in kinds):
        raise ValueError("Select only movies or only series. Profile IDs are service-specific.")
    if operation in ("retry_download", "search_upgrade") and "series" in kinds:
        raise ValueError("Search individual movies or episodes.")
    if {"series", "episode"} <= kinds:
        raise ValueError("Review series changes and episode changes separately.")


async def _run(
    api: MediaServerAPI, batch: PendingBatch, target: Target, token: str | None
) -> ItemResult:
    ref = target.reference()
    try:
        if batch.operation in ("retry_download", "search_upgrade"):
            action = await searches.search(api, ref, batch.operation, token)
        else:
            action = await management.edit(
                api,
                ref,
                token,
                monitored=batch.monitored,
                quality_profile_id=batch.quality_profile_id,
            )
        return ItemResult(
            target=target, status=action.status, message=action.message, action=action
        )
    except ValidationError:
        reason = "Invalid media data returned by Arr."
    except ArrError as exc:
        reason = str(exc)
    except ValueError:
        reason = "Preview is stale or another action is in progress. Check the item first."
    return ItemResult(target=target, status="blocked", message=reason)


async def preview(
    api: MediaServerAPI,
    operation: Operation,
    targets: Targets,
    monitored: StrictBool | None,
    profile: int | None,
) -> BatchResult:
    require_writable(api)
    validate(operation, targets, monitored, profile)
    requested = PendingBatch(operation, monitored, profile, ())
    approved = []
    results = []
    for target in targets:
        item = await _run(api, requested, target, None)
        if item.action and item.action.confirmation_token:
            approved.append((target, item.action.confirmation_token))
            # Only the batch handle crosses the wire.
            item.action.confirmation_token = item.action.expires_in_seconds = None
        results.append(item)
    response = BatchResult(
        operation=operation,
        phase="preview",
        results=results,
        counts=dict(Counter(i.status for i in results)),
    )
    if approved:
        batch = PendingBatch(operation, monitored, profile, tuple(approved))
        response.confirmation_token = api.config.batches.issue(batch)
        response.expires_in_seconds = PREVIEW_SECONDS
    return response


async def apply(api: MediaServerAPI, confirmation_token: str) -> BatchResult:
    require_writable(api)
    # Consume before any I/O. Each item also rechecks its own evidence and deadline.
    batch = api.config.batches.take(confirmation_token)
    results = []
    for target, token in batch.items:
        results.append(await _run(api, batch, target, token))
    return BatchResult(
        operation=batch.operation,
        phase="apply",
        results=results,
        counts=dict(Counter(i.status for i in results)),
    )
