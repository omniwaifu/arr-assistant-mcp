"""Summarize Arr profiles without inferring priorities from numeric quality IDs."""

from pydantic import BaseModel, StrictBool

from arr_assistant_mcp.client import ArrError, MediaServerAPI, Record, records
from arr_assistant_mcp.config import Service
from arr_assistant_mcp.models import ArrId


class QualityProfile(BaseModel):
    profile_id: ArrId
    name: str
    upgrade_allowed: StrictBool
    cutoff_id: int | None
    cutoff_name: str | None
    allowed_qualities: list[str]
    min_format_score: int | None
    cutoff_format_score: int | None

    @classmethod
    def from_arr(cls, row: Record) -> "QualityProfile":
        if (
            type(row.get("id")) is not int
            or not isinstance(row.get("name"), str)
            or not isinstance(row.get("upgradeAllowed"), bool)
        ):
            raise ArrError("Invalid quality profile from Arr.")
        cutoff = row.get("cutoff")
        name = None
        allowed = []
        # An Arr cutoff can be a group ID (e.g. WEB 1080p) or a single quality ID.
        for item in records(row.get("items") or []):
            quality = item.get("quality") or item
            if not isinstance(quality, dict):
                raise ArrError("Invalid quality profile item.")
            label = quality.get("name")
            if cutoff is not None and quality.get("id") == cutoff:
                name = label
            if item.get("allowed") is True and label:
                allowed.append(label)
        return cls(
            profile_id=row["id"],
            name=row["name"],
            upgrade_allowed=row["upgradeAllowed"],
            cutoff_id=cutoff,
            cutoff_name=name,
            allowed_qualities=allowed,
            min_format_score=row.get("minFormatScore"),
            cutoff_format_score=row.get("cutoffFormatScore"),
        )


async def profiles(api: MediaServerAPI, service: Service) -> list[QualityProfile]:
    rows = await api.get_list(service, "qualityprofile")
    return [QualityProfile.from_arr(row) for row in rows]


async def profile(api: MediaServerAPI, service: Service, profile_id: int) -> QualityProfile:
    data = await api.get_object(service, f"qualityprofile/{profile_id}")
    result = QualityProfile.from_arr(data)
    if result.profile_id != profile_id:
        raise ArrError(f"{service.capitalize()} returned a different quality profile.")
    return result
