"""Follow one Seerr request into the configured libraries using provider IDs only."""

from collections import Counter, defaultdict
from contextlib import aclosing
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from arr_assistant_mcp import diagnostics, library, seerr
from arr_assistant_mcp.client import ArrError, MediaServerAPI
from arr_assistant_mcp.config import Service
from arr_assistant_mcp.library import Episode, Movie, SeasonSummary, Series


class Trace(BaseModel):
    request: seerr.Request
    service: Service
    match: Literal["matched", "no_match", "ambiguous", "unverified"] = "unverified"
    matched_by: Literal["tmdb", "tvdb"] | None = None
    series: Series | None = None
    seasons: list[SeasonSummary] = Field(default_factory=list)
    unlisted_seasons: list[int] = Field(default_factory=list)
    diagnosis: diagnostics.Diagnosis | None = None
    summary: str
    next_step: str | None = None
    caveats: list[str] = Field(default_factory=list)
    errors: dict[str, str] = Field(default_factory=dict)


def _priority(episode: Episode) -> tuple[int, int, int, int]:
    rank = {"missing": 0, "unknown": 1, "unmonitored": 2, "present": 3, "unaired": 4}
    return (rank[episode.state], episode.season_number, episode.episode_number, episode.episode_id)


async def _series(api: MediaServerAPI, trace: Trace, series: Series) -> Episode | None:
    raw = await library.get_series(api, series.series_id)
    current = Series.from_arr(raw)
    if current.tvdb_id != trace.request.tvdb_id or raw.get("tmdbId") not in (
        None,
        0,
        trace.request.target.tmdb_id,
    ):
        raise ArrError("Sonarr and Seerr series identifiers disagree.")
    trace.series = current
    trace.matched_by = "tvdb"
    trace.match = "matched"
    selected = set(trace.request.target.seasons)
    counts: dict[int, Counter[str]] = defaultdict(Counter)
    focus = None
    # Read the series once even for multi-season requests. Retain just one example.
    async with aclosing(library.series_episodes(api, raw, None, datetime.now(UTC))) as episodes:
        async for ep in episodes:
            if ep.season_number not in selected:
                continue
            counts[ep.season_number][ep.state] += 1
            if focus is None or _priority(ep) < _priority(focus):
                focus = ep
    trace.seasons = library.season_summaries(raw, counts, selected)
    trace.unlisted_seasons = sorted(selected - {s.season_number for s in trace.seasons})
    trace.caveats.append(
        "Season numbers follow Sonarr and may differ from Seerr. "
        "Queue, history and Jellyfin checks cover the selected episode only."
    )
    if not focus:
        trace.summary = "Sonarr has no episodes for the requested season numbers."
        trace.next_step = "Compare the series and season ordering in Seerr and Sonarr."
    return focus


async def _resolve(api: MediaServerAPI, trace: Trace) -> Movie | Episode | None:
    request = trace.request
    provider = request.target.tmdb_id if trace.service == "radarr" else request.tvdb_id
    if not provider:
        trace.summary = "Seerr has no TVDB series ID for this request."
        trace.next_step = "Check the TVDB mapping in Seerr before comparing Sonarr."
        return None
    matches = await library.search(api, trace.service, provider, None, 1, 2)
    if not matches.total:
        trace.match = "no_match"
        trace.summary = (
            f"No matching provider ID in the configured {trace.service.capitalize()} library."
        )
        trace.next_step = (
            "Review the pending request in Seerr."
            if request.status == "pending"
            else "Check the Seerr request status and destination server."
        )
        return None
    if matches.total != 1:
        trace.match = "ambiguous"
        trace.summary = "Multiple records have the same provider ID."
        trace.next_step = "Inspect search_library results before choosing a local ID."
        return None
    media = matches.items[0]
    if isinstance(media, Series):
        return await _series(api, trace, media)
    trace.match = "matched"
    trace.matched_by = "tmdb"
    return media


async def follow(
    api: MediaServerAPI,
    request_id: int,
    include_jellyfin: bool,
    include_clients: bool,
) -> Trace:
    request = await seerr.get(api.config, request_id, False)
    trace = Trace(
        request=request,
        service="radarr" if request.target.media_type == "movie" else "sonarr",
        summary="The local library could not be verified.",
    )
    if request.target.is_4k:
        trace.caveats.append(
            "A local provider ID match does not establish that the requested 4K edition is present."
        )
    try:
        focus = await _resolve(api, trace)
    except (ArrError, ValidationError) as exc:
        trace.errors[trace.service] = (
            str(exc) if isinstance(exc, ArrError) else "Invalid Arr record."
        )
        trace.next_step = "Check the configured library and provider IDs."
        return trace
    if focus is None:
        return trace
    diagnosis = await diagnostics.for_media(api, focus, include_jellyfin, include_clients)
    trace.diagnosis = diagnosis
    for source, error in diagnosis.errors.items():
        trace.errors[source] = error
    if isinstance(focus, Episode):
        trace.summary = (
            f"Example episode S{focus.season_number:02d}E{focus.episode_number:02d}. "
            f"{diagnosis.summary}"
        )
    else:
        trace.summary = diagnosis.summary
    trace.next_step = diagnosis.next_step
    if request.status in {"pending", "declined", "failed"}:
        trace.caveats.append(
            f"The Seerr request is {request.status}. A matching library entry can be independent."
        )
    if trace.unlisted_seasons:
        trace.caveats.append("Some requested seasons have no Sonarr entry.")
    missing = focus.state == "missing" if isinstance(focus, Episode) else focus.has_file is False
    if request.availability == "available" and missing:
        trace.caveats.append("Seerr availability conflicts with the local file check.")
    return trace
