"""Read-only monitoring and visibility audits with explicit scan boundaries."""

import asyncio
from collections import Counter
from contextlib import aclosing
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field

from arr_assistant_mcp import jellyfin, library
from arr_assistant_mcp.client import ArrError, MediaServerAPI, records
from arr_assistant_mcp.config import Service
from arr_assistant_mcp.health import observe
from arr_assistant_mcp.jellyfin import JellyfinCheck, JellyfinItem
from arr_assistant_mcp.library import Episode, Media, Movie, Series
from arr_assistant_mcp.models import Page, SortedPage

MAX_EPISODE_PAGES = 20


class MonitoringIssue(BaseModel):
    kind: str
    title: str
    movie_id: int | None = None
    series_id: int | None = None
    season_number: int | None = None
    episode_id: int | None = None
    episode_number: int | None = None
    explanation: str


class MonitoringAudit(BaseModel):
    scanned: int
    counts: dict[str, int]
    findings: Page[MonitoringIssue]


async def monitoring(
    api: MediaServerAPI, service: Service, series_id: int | None, page: int, size: int
) -> MonitoringAudit:
    issues = SortedPage[MonitoringIssue](page, size)
    counts: Counter[str] = Counter()
    scanned = 0

    def flag(issue: MonitoringIssue) -> None:
        counts[issue.kind] += 1
        issues.add(
            (
                issue.title.casefold(),
                issue.series_id or issue.movie_id,
                issue.season_number or 0,
                issue.episode_number or 0,
                issue.episode_id or 0,
            ),
            issue,
        )

    if series_id is not None:
        series = await library.get_series(api, series_id)
        seasons = {
            s.get("seasonNumber"): s.get("monitored") for s in records(series.get("seasons") or [])
        }
        async with aclosing(
            library.series_episodes(api, series, None, datetime.now(UTC))
        ) as stream:
            async for ep in stream:
                scanned += 1
                parent = seasons.get(ep.season_number)
                if ep.monitored and ep.series_monitored is False:
                    kind, why = "series_off", "Episode monitoring is on, but the series is off."
                elif ep.monitored and parent is False:
                    kind, why = "season_off", "Episode monitoring is on, but the season is off."
                elif (
                    ep.monitored is False
                    and parent is True
                    and ep.series_monitored
                    and ep.has_file is False
                    and ep.air_date_utc
                    and ep.air_date_utc <= datetime.now(UTC)
                ):
                    kind, why = (
                        "skipped_episode",
                        "Aired episode without a file has monitoring off in a monitored season.",
                    )
                elif ep.monitored is None or ep.series_monitored is None:
                    kind, why = "unknown", "Monitoring information is incomplete."
                else:
                    continue
                flag(
                    MonitoringIssue(
                        kind=kind,
                        title=ep.series_title or "Unknown series",
                        series_id=ep.series_id,
                        season_number=ep.season_number,
                        episode_id=ep.episode_id,
                        episode_number=ep.episode_number,
                        explanation=why,
                    )
                )
    elif service == "radarr":
        async with aclosing(api.collection(service, "movie")) as movies:
            async for row in movies:
                scanned += 1
                movie = Movie.from_arr(row)
                if movie.monitored is False and movie.has_file is False and movie.is_available:
                    flag(
                        MonitoringIssue(
                            kind="unmonitored_movie",
                            title=movie.title,
                            movie_id=movie.movie_id,
                            explanation="Available movie without a file has monitoring off.",
                        )
                    )
                elif movie.monitored is None:
                    flag(
                        MonitoringIssue(
                            kind="unknown",
                            title=movie.title,
                            movie_id=movie.movie_id,
                            explanation="Monitoring information is incomplete.",
                        )
                    )
    else:
        async with aclosing(api.collection(service, "series")) as shows:
            async for row in shows:
                scanned += 1
                show = Series.from_arr(row)
                for season in records(row.get("seasons") or []):
                    number = season.get("seasonNumber")
                    if type(number) is not int or number <= 0:
                        continue  # Specials are often deliberately unmonitored.
                    if show.monitored is False and season.get("monitored") is True:
                        kind, why = "series_off", "Season monitoring is on, but the series is off."
                    elif show.monitored is True and season.get("monitored") is False:
                        kind, why = (
                            "season_off",
                            "Regular season monitoring is off in a monitored series.",
                        )
                    else:
                        continue
                    flag(
                        MonitoringIssue(
                            kind=kind,
                            title=show.title,
                            series_id=show.series_id,
                            season_number=number,
                            explanation=why,
                        )
                    )
                if show.monitored is False and show.episode_file_count == 0:
                    flag(
                        MonitoringIssue(
                            kind="empty_series",
                            title=show.title,
                            series_id=show.series_id,
                            explanation="Unmonitored series with no episode files.",
                        )
                    )
                elif show.monitored is None:
                    flag(
                        MonitoringIssue(
                            kind="unknown",
                            title=show.title,
                            series_id=show.series_id,
                            explanation="Monitoring information is incomplete.",
                        )
                    )
    return MonitoringAudit(scanned=scanned, counts=dict(counts), findings=issues.result())


class Visibility(BaseModel):
    target: Media
    listing: JellyfinCheck | None
    error: str | None = None


class VisibilityAudit(BaseModel):
    scanned: int
    counts: dict[str, int]
    results: Page[Visibility]


async def visibility(
    api: MediaServerAPI, service: Service, page: int, size: int
) -> VisibilityAudit:
    """Compare a stable page of local titles with files to the configured viewer's listings."""
    if not api.config.jellyfin_enabled:
        raise ArrError("Configure JELLYFIN_URL and JELLYFIN_API_KEY to audit Jellyfin.")
    selected = SortedPage[Media](page, size)
    scanned = 0
    path = "movie" if service == "radarr" else "series"
    async with aclosing(api.collection(service, path)) as stream:
        async for row in stream:
            scanned += 1
            target = Movie.from_arr(row) if service == "radarr" else Series.from_arr(row)
            if isinstance(target, Movie):
                present = target.has_file
            else:
                present = (target.episode_file_count or 0) > 0
            if present:
                selected.add((row["id"],), target)
    candidates = selected.result()
    limit = asyncio.Semaphore(4)

    async def compare(media: Media) -> Visibility:
        errors: dict[str, str] = {}
        async with limit:
            result = await observe(errors, "lookup", jellyfin.check(api, media))
        return Visibility(target=media, listing=result, error=errors.get("lookup"))

    rows = await asyncio.gather(*(compare(m) for m in candidates.items))
    counts = Counter(r.listing.state if r.listing else "error" for r in rows)
    return VisibilityAudit(
        scanned=scanned,
        counts=dict(counts),
        results=Page[Visibility](
            items=rows,
            page=page,
            page_size=size,
            total=candidates.total,
            has_more=candidates.has_more,
        ),
    )


class EpisodeMatch(BaseModel):
    episode: Episode
    state: Literal[
        "indexed",
        "mismatch",
        "placeholder",
        "ambiguous",
        "unverified",
        "no_match",
        "missing_both",
        "jellyfin_only",
    ]
    jellyfin_item: JellyfinItem | None = None
    evidence: str
    possible_cour_break_days: int | None = None


class Mapping(BaseModel):
    series: Series
    listing: JellyfinCheck | None = None
    jellyfin_episodes_checked: int = 0
    truncated: bool = False
    counts: dict[str, int] = Field(default_factory=dict)
    results: Page[EpisodeMatch]


def _covers(item: JellyfinItem, number: int) -> bool:
    start = item.episode_number
    end = item.episode_number_end if item.episode_number_end is not None else start
    return start is not None and end is not None and start <= number <= end


def match_episode(ep: Episode, candidates: list[JellyfinItem], incomplete: bool) -> EpisodeMatch:
    """TVDB identity outranks local numbering. Never infer identity from an absolute number."""
    result = EpisodeMatch(episode=ep, state="unverified", evidence="No reliable match.")
    exact = [i for i in candidates if ep.tvdb_id and i.tvdb_id == ep.tvdb_id]
    numbered = [
        i
        for i in candidates
        if i.season_number == ep.season_number and _covers(i, ep.episode_number)
    ]
    matches = exact or numbered
    if len(matches) > 1:
        result.state = "ambiguous"
        result.evidence = "Multiple entries share this TVDB ID or season and episode number."
        return result
    if not matches:
        absolute = ep.absolute_episode_number
        if (
            absolute
            and ep.season_number
            and any(i.season_number == 1 and _covers(i, absolute) for i in candidates)
        ):
            result.evidence = "Possible absolute numbering in season 1. Check the episode TVDB IDs."
        elif incomplete or ep.has_file is None:
            result.evidence = "Incomplete metadata or a partial scan prevents a conclusion."
        elif ep.has_file:
            result.state = "no_match"
            result.evidence = "Sonarr reports a file. No corresponding Jellyfin episode was found."
        else:
            result.state = "missing_both"
            result.evidence = "Sonarr has no file and Jellyfin has no matching episode."
        return result
    item = result.jellyfin_item = matches[0]
    if not exact and ep.tvdb_id and item.tvdb_id:
        result.state = "mismatch"
        result.evidence = "The numbers match but the episode TVDB IDs disagree."
    elif exact and item not in numbered:
        result.state = "mismatch"
        result.evidence = "The episode TVDB ID matches under different season or episode numbering."
    elif item.placeholder:
        result.state = "placeholder"
        result.evidence = "Jellyfin lists a virtual or missing episode."
    elif ep.has_file is False:
        result.state = "jellyfin_only"
        result.evidence = "Jellyfin lists an episode where Sonarr has no file."
    else:
        result.state = "indexed"
        result.evidence = (
            "Matched episode TVDB ID." if exact else "Matched series TVDB ID and episode numbering."
        )
    return result


async def mapping(
    api: MediaServerAPI, series_id: int, season_number: int | None, page: int, size: int
) -> Mapping:
    if not api.config.jellyfin_enabled:
        raise ArrError("Configure Jellyfin to compare episode numbering.")
    details = await library.series_details(api, series_id, season_number, False, page, size)
    listing = await jellyfin.check(api, details.series)
    candidates: list[JellyfinItem] = []
    partial = listing.truncated
    if listing.state == "indexed" and listing.item and details.episodes.items:
        parent_id = listing.item.item_id
        seen: set[str] = set()
        for number in range(1, MAX_EPISODE_PAGES + 1):
            result = await jellyfin._items(
                api, "Episode", number, jellyfin.CANDIDATE_LIMIT, parentId=parent_id
            )
            for item in result.items:
                if item.series_id != parent_id or item.item_id in seen:
                    partial = True
                    continue
                if item.season_number is None or item.episode_number is None:
                    partial = True
                seen.add(item.item_id)
                candidates.append(item)
            if not result.has_more:
                partial |= len(candidates) != result.total
                break
            if not result.items:
                partial = True
                break
        else:
            partial = True
    matches = []
    previous = None
    for episode in details.episodes.items:
        match = match_episode(episode, candidates, partial or listing.state != "indexed")
        if (
            previous
            and previous.air_date_utc
            and episode.air_date_utc
            and episode.season_number > 0
            and episode.season_number == previous.season_number
            and episode.episode_number == previous.episode_number + 1
        ):
            gap = (episode.air_date_utc - previous.air_date_utc).days
            if gap >= 45:
                match.possible_cour_break_days = gap
        matches.append(match)
        previous = episode
    return Mapping(
        series=details.series,
        listing=listing,
        jellyfin_episodes_checked=len(candidates),
        truncated=partial,
        counts=dict(Counter(m.state for m in matches)),
        results=Page[EpisodeMatch](
            items=matches,
            page=page,
            page_size=size,
            total=details.episodes.total,
            has_more=details.episodes.has_more,
        ),
    )
