"""Preview and verify narrowly scoped edits to existing Radarr and Sonarr records."""

from datetime import datetime
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, ValidationError

from arr_assistant_mcp.client import (
    ArrError,
    ArrRejected,
    MediaServerAPI,
    Record,
    message_text,
)
from arr_assistant_mcp.config import ServerConfig, Service
from arr_assistant_mcp.confirmation import PREVIEW_SECONDS
from arr_assistant_mcp.library import Episode, Media, MediaRef, utc_time
from arr_assistant_mcp.models import ArrId
from arr_assistant_mcp.quality import QualityProfile, profile

type Operation = Literal[
    "set_monitoring", "set_quality_profile", "retry_download", "search_upgrade"
]
type Outcome = Literal["preview", "unchanged", "blocked", "applied", "submitted", "unconfirmed"]


class CommandStatus(BaseModel):
    command_id: ArrId
    service: Service
    name: str
    status: str
    result: str | None
    message: str | None
    queued_at: datetime | None
    started_at: datetime | None
    ended_at: datetime | None

    @classmethod
    def from_arr(cls, service: Service, row: Record, config: ServerConfig) -> "CommandStatus":
        if type(row.get("id")) is not int or not row.get("name") or not row.get("status"):
            raise ArrError("Arr returned an incomplete command receipt.")
        return cls(
            command_id=row["id"],
            service=service,
            name=row["name"],
            status=row["status"],
            result=row.get("result"),
            message=message_text(row.get("message"), config),
            queued_at=utc_time(row.get("queued")),
            started_at=utc_time(row.get("started")),
            ended_at=utc_time(row.get("ended")),
        )


async def command_status(api: MediaServerAPI, service: Service, command_id: int) -> CommandStatus:
    data = await api.get_object(service, f"command/{command_id}")
    command = CommandStatus.from_arr(service, data, api.config)
    if command.command_id != command_id:
        raise ArrError(f"{service.capitalize()} returned a different command.")
    return command


class ActionResult(BaseModel):
    operation: Operation
    service: Service
    target: Media
    status: Outcome
    message: str
    requested_monitored: bool | None = None
    profile: QualityProfile | None = None
    confirmation_token: str | None = None
    expires_in_seconds: int | None = None
    command: CommandStatus | None = None

    async def authorize(self, api: MediaServerAPI, ref: MediaRef, token: str | None) -> bool:
        """Fingerprint only after fetching fresh evidence, before making any changes."""
        fingerprint = sha256(self.model_dump_json().encode()).digest()
        if token is None:
            self.confirmation_token = api.config.confirmations.issue(fingerprint)
            self.expires_in_seconds = PREVIEW_SECONDS
            return False
        # Monitoring uses the record just fetched. Other actions have since waited
        # for the queue, active commands or a profile. A file could have arrived
        # or another client could have changed that record in the meantime.
        if self.operation != "set_monitoring":
            current = await ref.read(api)
            if current != self.target:
                self.target = current
                self.outcome("blocked", "The item changed during checks. Preview the action again.")
                return False
        api.config.confirmations.consume(token, fingerprint)
        return True

    def outcome(self, status: Outcome, message: str) -> "ActionResult":
        self.status = status
        self.message = message
        return self


def require_writable(api: MediaServerAPI) -> None:
    if api.config.read_only:
        raise ArrError("Arr Assistant is in read-only mode.")


async def edit(
    api: MediaServerAPI,
    ref: MediaRef,
    token: str | None,
    *,
    monitored: bool | None = None,
    quality_profile_id: int | None = None,
) -> ActionResult:
    require_writable(api)
    if (monitored is None) == (quality_profile_id is None):
        raise ValueError("Specify one monitoring or quality profile change.")
    if quality_profile_id is not None and ref.kind == "episode":
        raise ValueError("Sonarr quality profiles apply to the whole series.")
    with api.config.confirmations.reserve((ref.kind, ref.id), token):
        target = await ref.read(api)
        plan = ActionResult(
            operation="set_monitoring" if monitored is not None else "set_quality_profile",
            service=ref.service,
            target=target,
            requested_monitored=monitored,
            status="preview",
            message="",
        )
        if monitored is not None:
            if target.monitored is None:
                return plan.outcome("blocked", "Arr did not confirm the monitoring setting.")
            if target.monitored == monitored:
                return plan.outcome("unchanged", "Monitoring is already set as requested.")
            verb = "Enable" if monitored else "Disable"
            plan.message = f"{verb} monitoring for this {ref.kind} only."
            if isinstance(target, Episode) and monitored and target.series_monitored is False:
                plan.message += " The parent series will remain unmonitored."
            payload: Record = {"monitored": monitored}
        else:
            assert quality_profile_id is not None
            if not target.quality_profile_id:
                return plan.outcome("blocked", "Arr did not confirm the current quality profile.")
            if target.quality_profile_id == quality_profile_id:
                return plan.outcome("unchanged", "This quality profile is already selected.")
            plan.profile = await profile(api, ref.service, quality_profile_id)
            plan.message = (
                f"Use profile {plan.profile.name} for this {ref.kind}. "
                "This changes future selection without starting a search."
            )
            payload = {"qualityProfileId": quality_profile_id}

        if not await plan.authorize(api, ref, token):
            return plan

        # Send exactly one ID and the requested property. Never replay a full resource
        # with paths, tags, seasons or metadata that could have changed concurrently.
        try:
            if ref.kind == "movie":
                await api.update("radarr", "movie/editor", {"movieIds": [ref.id], **payload})
            elif ref.kind == "series":
                await api.update("sonarr", "series/editor", {"seriesIds": [ref.id], **payload})
            else:
                await api.update("sonarr", "episode/monitor", {"episodeIds": [ref.id], **payload})
            current = await ref.read(api)
        except ArrRejected as exc:
            return plan.outcome("blocked", str(exc))
        except (ArrError, ValidationError):
            return plan.outcome(
                "unconfirmed", "Could not verify the change. Check the item before retrying."
            )
        plan.target = current
        verified = (
            current.monitored == monitored
            if monitored is not None
            else current.quality_profile_id == quality_profile_id
        )
        if not verified:
            return plan.outcome("unconfirmed", "Arr has not reported the requested value.")
        return plan.outcome("applied", "Confirmed the updated setting with Arr.")
