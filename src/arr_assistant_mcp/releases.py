"""Explain interactive release decisions. Never expose grab links, hashes, or indexer keys."""

from collections import Counter
from typing import Literal

from pydantic import BaseModel

from arr_assistant_mcp.client import ArrError, MediaServerAPI, message_text
from arr_assistant_mcp.config import Service
from arr_assistant_mcp.library import Episode, MediaRef, Movie
from arr_assistant_mcp.models import Page


class Release(BaseModel):
    title: str | None
    indexer: str | None
    quality: str | None
    decision: Literal["approved", "rejected", "temporary", "unknown"]
    reasons: list[str]
    custom_format_score: int | None
    absolute_episode_numbers: list[int]
    full_season: bool


class Decisions(BaseModel):
    service: Service
    target: Movie | Episode
    approved: int
    rejected: int
    temporary: int
    unknown: int
    common_reasons: dict[str, int]
    releases: Page[Release]
    message: str


async def explain(api: MediaServerAPI, ref: MediaRef, page: int, page_size: int) -> Decisions:
    target = await ref.read(api)
    if not isinstance(target, (Movie, Episode)):
        raise ValueError("Choose one movie or episode.")
    params = {"movieId" if ref.kind == "movie" else "episodeId": ref.id}
    rows = await api.get_list(ref.service, "release", **params)
    counts: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    results = []
    start = (page - 1) * page_size

    def clean(value: object) -> str | None:
        return message_text(value, api.config)

    for index, row in enumerate(rows):
        raw = row.get("rejections")
        if raw is None:
            raw = []
        if not isinstance(raw, list) or not all(isinstance(r, str) for r in raw):
            raise ArrError("Invalid release rejection reasons from Arr.")
        why = list(dict.fromkeys(text for r in raw if (text := clean(r))))
        if row.get("temporarilyRejected") is True:
            decision = "temporary"
        elif why or row.get("rejected") is True:
            decision = "rejected"
        elif row.get("approved") is True:
            decision = "approved"
        else:
            decision = "unknown"
        counts[decision] += 1
        reasons.update(why)
        if start <= index < start + page_size:
            quality = row.get("quality")
            if isinstance(quality, dict):
                quality = quality.get("quality")
            numbers = row.get("absoluteEpisodeNumbers")
            results.append(
                Release(
                    title=clean(row.get("title")),
                    indexer=clean(row.get("indexer")),
                    quality=clean(quality.get("name")) if isinstance(quality, dict) else None,
                    decision=decision,
                    reasons=why[:10],
                    custom_format_score=row.get("customFormatScore"),
                    absolute_episode_numbers=numbers[:50] if isinstance(numbers, list) else [],
                    full_season=row.get("fullSeason") is True,
                )
            )
    message = "Arr reported no releases. Check indexer health and the search terms."
    if rows:
        message = "Decisions from this interactive search. No releases were grabbed."
    return Decisions(
        service=ref.service,
        target=target,
        approved=counts["approved"],
        rejected=counts["rejected"],
        temporary=counts["temporary"],
        unknown=counts["unknown"],
        common_reasons=dict(reasons.most_common(10)),
        message=message,
        releases=Page[Release](
            page=page,
            page_size=page_size,
            items=results,
            total=len(rows),
            has_more=start + page_size < len(rows),
        ),
    )
