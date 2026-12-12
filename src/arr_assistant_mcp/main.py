"""Arr Assistant MCP tools and transport entry points."""

import asyncio
import os
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field, StrictBool

from arr_assistant_mcp import (
    __version__,
    activity,
    additions,
    audits,
    bulk,
    diagnostics,
    downloads,
    health,
    history,
    indexers,
    jellyfin,
    library,
    maintenance,
    management,
    prompts,
    quality,
    recommendations,
    releases,
    searches,
    seerr,
    trace,
)
from arr_assistant_mcp.activity import Disk, QueueItem, Upcoming
from arr_assistant_mcp.client import ArrError, Record, api_session
from arr_assistant_mcp.client import ArrResponseTooLargeError as ArrResponseTooLargeError
from arr_assistant_mcp.client import MediaServerAPI as MediaServerAPI
from arr_assistant_mcp.config import Scope, ServerConfig, Service
from arr_assistant_mcp.config import _get_int_env as _get_int_env
from arr_assistant_mcp.diagnostics import Diagnosis
from arr_assistant_mcp.jellyfin import JellyfinCheck, JellyfinItem, JellyfinType
from arr_assistant_mcp.library import Episode, MediaRef, Movie, Series, SeriesDetails
from arr_assistant_mcp.management import ActionResult, CommandStatus
from arr_assistant_mcp.models import (
    AddMediaResponse,
    ArrId,
    MediaSearchResult,
    Page,
    PageNumber,
    PageSize,
    ServiceResults,
    ShowSearchResponse,
)
from arr_assistant_mcp.quality import QualityProfile
from arr_assistant_mcp.reads import read_services
from arr_assistant_mcp.transport import healthz, run_http

config: ServerConfig | None = None


def _require_config(service: Service) -> ServerConfig:
    if not config:
        raise ValueError(f"Server not configured. Please set up {service.capitalize()} access.")
    if not config.api_key(service):
        raise ValueError(f"{service.capitalize()} API key not configured.")
    return config


Number = Annotated[int, Field(ge=0, le=2_147_483_647)]
LibraryResults = ServiceResults[Page[Movie], Page[Series]]
WantedResults = ServiceResults[Page[Movie], Page[Episode]]
ProfileResults = ServiceResults[list[QualityProfile], list[QualityProfile]]
Confirmation = Annotated[str, Field(min_length=1, max_length=128)] | None
QueueResults = ServiceResults[Page[QueueItem], Page[QueueItem]]
DiskResults = ServiceResults[list[Disk], list[Disk]]


async def search_library(
    query: Annotated[str, Field(min_length=1, max_length=256)],
    service: Scope = "all",
    year: Annotated[int, Field(ge=1, le=9999)] | None = None,
    page: PageNumber = 1,
    page_size: PageSize = 10,
) -> LibraryResults:
    """Find existing library entries by title or alias, or use tmdb:603 or tvdb:78804.

    Returns local movie_id and series_id for follow-up tools. Pages are per service.
    Check errors before concluding a title is absent.
    """
    scope, term = library.parse_query(query, service)
    return await read_services(
        config,
        scope,
        LibraryResults,
        lambda api, svc: library.search(api, svc, term, year, page, page_size),
    )


async def get_series_details(
    series_id: ArrId,
    season_number: Number | None = None,
    missing_only: bool = False,
    page: PageNumber = 1,
    page_size: PageSize = 20,
) -> SeriesDetails:
    """Get Sonarr season counts and paged episodes using a local series_id from search_library.

    Use season_number=0 for specials. missing_only filters the episode list to monitored,
    aired episodes without a file. Season totals always include all states.
    """
    async with api_session(config) as api:
        return await library.series_details(
            api, series_id, season_number, missing_only, page, page_size
        )


async def get_download_queue(
    service: Scope = "all",
    page: PageNumber = 1,
    page_size: PageSize = 10,
) -> QueueResults:
    """Inspect each Arr queue, including unmatched downloads, progress, ETA and import warnings."""
    return await read_services(
        config,
        service,
        QueueResults,
        lambda api, svc: activity.download_queue(api, svc, page, page_size),
    )


async def get_missing_media(
    service: Scope = "all",
    monitored: bool = True,
    page: PageNumber = 1,
    page_size: PageSize = 10,
) -> WantedResults:
    """Read each Arr wanted/missing list. monitored=False selects only unmonitored items."""
    return await read_services(
        config,
        service,
        WantedResults,
        lambda api, svc: activity.wanted_media(api, svc, page, page_size, monitored),
    )


async def get_upcoming(
    days: Annotated[int, Field(ge=1, le=31)] = 7,
    service: Scope = "all",
    start: date | None = None,
    include_unmonitored: bool = False,
    page: PageNumber = 1,
    page_size: PageSize = 20,
) -> Upcoming:
    """Read calendar events for whole UTC days starting today or on start (YYYY-MM-DD).

    Includes monitored episode airings and cinema, digital and physical movie releases.
    Each service has its own chronological pages.
    """
    start = start or datetime.now(UTC).date()
    try:
        end = start + timedelta(days=days)
    except OverflowError:
        raise ValueError("The calendar window must end by 9999-12-31.") from None
    return await read_services(
        config,
        service,
        Upcoming,
        lambda api, svc: activity.calendar(
            api, svc, start, end, include_unmonitored, page, page_size
        ),
        start=start,
        end_exclusive=end,
    )


async def get_disk_space(service: Scope = "all") -> DiskResults:
    """Read free and total bytes per Arr mount. Both services may report the same disk."""
    return await read_services(config, service, DiskResults, activity.disk_space)


async def diagnose_media(
    movie_id: ArrId | None = None,
    episode_id: ArrId | None = None,
    series_id: ArrId | None = None,
    season_number: Number | None = None,
    episode_number: Number | None = None,
    include_jellyfin: bool = True,
    include_clients: bool = True,
) -> Diagnosis:
    """Explain file, queue, and history evidence for one movie or episode, without making changes.

    Supply exactly one local Arr ID from search_library or get_series_details. A series_id
    selects the latest aired regular episode. Add season_number to limit it to one season
    (0 for specials), and episode_number to select a specific episode, even if unaired.
    Set include_jellyfin=False or include_clients=False to skip optional service checks.
    """
    async with api_session(config) as api:
        return await diagnostics.diagnose(
            api,
            movie_id,
            episode_id,
            series_id,
            season_number,
            episode_number,
            include_jellyfin,
            include_clients,
        )


async def search_jellyfin(
    query: Annotated[str, Field(min_length=1, max_length=256)],
    media_type: JellyfinType = "all",
    year: Annotated[int, Field(ge=1, le=9999)] | None = None,
    page: PageNumber = 1,
    page_size: PageSize = 10,
) -> Page[JellyfinItem]:
    """Search Jellyfin titles in the configured viewer scope. Requires optional Jellyfin settings.

    Filter by movie, series or episode. Jellyfin IDs are separate from local Arr IDs.
    """
    async with api_session(config) as api:
        return await jellyfin.search(api, query, media_type, year, page, page_size)


async def check_jellyfin(
    movie_id: ArrId | None = None,
    series_id: ArrId | None = None,
    episode_id: ArrId | None = None,
) -> JellyfinCheck:
    """Cross-check one local Arr ID against Jellyfin using provider IDs and episode numbers.

    Indexed means visible in the configured scope. This does not check file playback.
    A missing match can also reflect metadata or viewer-access differences.
    """
    ref = MediaRef.select(movie_id, series_id, episode_id)
    async with api_session(config) as api:
        if not api.config.jellyfin_enabled:
            raise ArrError("Configure JELLYFIN_URL and JELLYFIN_API_KEY to use Jellyfin.")
        return await jellyfin.check(api, await ref.read(api))


async def get_quality_profiles(service: Scope = "all") -> ProfileResults:
    """List Arr profiles, allowed qualities, upgrade settings and cutoffs by service.

    Use a profile_id from the relevant service. Profile IDs are local to that server.
    """
    return await read_services(config, service, ProfileResults, quality.profiles)


async def get_upgrade_candidates(
    service: Scope = "all",
    monitored: bool = True,
    page: PageNumber = 1,
    page_size: PageSize = 10,
) -> WantedResults:
    """List movies and episodes on Arr's cutoff-unmet lists with current quality evidence.

    These are candidates only. search_upgrade rechecks the file, profile and queue.
    monitored=False selects only unmonitored items.
    """
    return await read_services(
        config,
        service,
        WantedResults,
        lambda api, svc: activity.wanted_media(api, svc, page, page_size, monitored, cutoff=True),
    )


async def get_command_status(service: Service, command_id: ArrId) -> CommandStatus:
    """Read an Arr command receipt. A completed search can still have found zero downloads."""
    async with api_session(config) as api:
        return await management.command_status(api, service, command_id)


async def set_monitoring(
    monitored: StrictBool,
    movie_id: ArrId | None = None,
    series_id: ArrId | None = None,
    episode_id: ArrId | None = None,
    confirmation_token: Confirmation = None,
) -> ActionResult:
    """Preview a monitoring change for exactly one local movie, series or episode.

    Does not start a search. Series settings leave individual episode choices intact.
    Show the preview to the user. Only after approval repeat the same call with its
    confirmation_token within five minutes.
    """
    ref = MediaRef.select(movie_id, series_id, episode_id)
    async with api_session(config) as api:
        return await management.edit(api, ref, confirmation_token, monitored=monitored)


async def set_quality_profile(
    quality_profile_id: ArrId,
    movie_id: ArrId | None = None,
    series_id: ArrId | None = None,
    confirmation_token: Confirmation = None,
) -> ActionResult:
    """Preview a profile change for one local movie or a whole series. No search is started.

    Use get_quality_profiles for that service. Show the preview to the user. Only after
    approval repeat the same call with its confirmation_token within five minutes.
    """
    ref = MediaRef.select(movie_id, series_id, None)
    async with api_session(config) as api:
        return await management.edit(
            api, ref, confirmation_token, quality_profile_id=quality_profile_id
        )


async def retry_download(
    movie_id: ArrId | None = None,
    episode_id: ArrId | None = None,
    confirmation_token: Confirmation = None,
) -> ActionResult:
    """Preview one fresh Arr search for a monitored missing movie or aired episode.

    Arr may download a release. Existing queue items are never removed or blocklisted.
    Show the preview to the user. Only after approval repeat the same call with its
    confirmation_token within five minutes. Check the returned command_id for progress.
    """
    ref = MediaRef.select(movie_id, None, episode_id)
    async with api_session(config) as api:
        return await searches.search(api, ref, "retry_download", confirmation_token)


async def search_upgrade(
    movie_id: ArrId | None = None,
    episode_id: ArrId | None = None,
    confirmation_token: Confirmation = None,
) -> ActionResult:
    """Preview an automatic search for one monitored file below its quality cutoff.

    Arr may download a replacement and replace the existing file. Show that impact and the
    preview to the user. Only after approval repeat the same call with its confirmation_token
    within five minutes. Check the returned command_id for progress.
    """
    ref = MediaRef.select(movie_id, None, episode_id)
    async with api_session(config) as api:
        return await searches.search(api, ref, "search_upgrade", confirmation_token)


Hours = Annotated[int, Field(strict=True, ge=1, le=2160)]
AuditScope = ServiceResults[audits.MonitoringAudit, audits.MonitoringAudit]
VisibilityScope = ServiceResults[audits.VisibilityAudit, audits.VisibilityAudit]
QueueScope = ServiceResults[health.QueueReview, health.QueueReview]


Days = Annotated[int, Field(ge=1, le=90)]
Reserve = Annotated[float, Field(ge=0, le=100)]
HistoryResults = ServiceResults[history.History, history.History]
ForecastResults = ServiceResults[list[history.Forecast], list[history.Forecast]]


async def record_snapshot(service: Scope = "all") -> history.Snapshot:
    """Save one local reading for each selected Arr service in the current UTC hour.

    Requires ARR_MCP_STATE_DIR. Replaces the previous reading for this hour. Keeps up to
    90 days of counts, disk measurements and the current transfer baselines. No Arr changes.
    """
    async with api_session(config) as api:
        return await history.capture(api, service)


async def get_library_history(service: Scope = "all", days: Days = 30) -> HistoryResults:
    """Read saved counts, daily closing readings and net changes over 1–90 days.

    Missing data is unknown. Rolling 24-hour failure counts overlap and must not be summed.
    """
    return await read_services(
        config, service, HistoryResults, lambda api, svc: history.get(api, svc, days)
    )


async def get_storage_forecast(
    service: Scope = "all",
    days: Days = 90,
    reserve_percent: Reserve | None = None,
) -> ForecastResults:
    """Estimate days to reserve and full per mount using current and saved free space.

    Requires three UTC dates spanning at least 48 hours at the same capacity. Estimates
    assume a steady trend. Two services can report the same disk. Never sum mounts.
    """
    return await read_services(
        config,
        service,
        ForecastResults,
        lambda api, svc: history.forecast(api, svc, days, reserve_percent),
    )


async def get_maintenance_plan(
    service: Scope = "all",
    include_integrations: bool = True,
) -> maintenance.Plan:
    """Prioritize maintenance using configured limits, health, forecasts and pending requests.

    Reports recommended next steps. Does not save snapshots, schedule tasks or change services.
    """
    async with api_session(config) as api:
        return await maintenance.plan(api, service, include_integrations)


async def get_library_health(
    service: Scope = "all",
    older_than_hours: Hours | None = None,
    include_integrations: bool = True,
    low_space_percent: Reserve | None = None,
) -> health.Report:
    """Prioritize Arr errors, queue and import problems, recent failures and low space.

    Includes monitored missing and cutoff totals. Check errors and truncated before assuming
    that everything is healthy. Queue age alone does not prove a stall.
    """
    async with api_session(config) as api:
        report, _ = await health.collect(
            api,
            service,
            older_than_hours or api.config.rules.stalled_hours,
            api.config.rules.reserve_percent if low_space_percent is None else low_space_percent,
            include_integrations,
        )
        return report


async def get_stalled_downloads(
    service: Scope = "all",
    older_than_hours: Hours | None = None,
    page: PageNumber = 1,
    page_size: PageSize = 10,
    include_clients: bool = True,
) -> QueueScope:
    """Find blocked, failed, paused and long-running downloads in up to 200 queue rows per service.

    A long-running item can still be progressing. Read the reason and next_step before retrying.
    """
    if config is None:
        raise ValueError("Server not configured.")
    hours = older_than_hours or config.rules.stalled_hours
    clients = await downloads.optional(config, include_clients)
    return await read_services(
        config,
        service,
        QueueScope,
        lambda api, svc: health.review_queue(api, svc, hours, page, page_size, clients),
    )


async def recommend_media(
    genres: recommendations.Genres | None = None,
    like_item_id: Annotated[str, Field(min_length=1, max_length=64)] | None = None,
    media_type: recommendations.MediaType = "all",
    max_minutes: Annotated[int, Field(ge=1, le=1440)] | None = None,
    unplayed_only: StrictBool = False,
    limit: Annotated[int, Field(ge=1, le=20)] = 5,
) -> recommendations.Recommendations:
    """Suggest existing Jellyfin titles by favorite genres or one Jellyfin movie or series ID.

    Rank up to 400 candidates by genre overlap and community rating. Use unplayed_only only
    for a configured viewer. Unknown runtimes are excluded when a runtime cap is given.
    """
    async with api_session(config) as api:
        return await recommendations.recommend(
            api, genres, like_item_id, media_type, max_minutes, unplayed_only, limit
        )


async def search_request_catalog(
    query: Annotated[str, Field(min_length=1, max_length=256)],
    page: Annotated[int, Field(ge=1, le=500)] = 1,
) -> seerr.CatalogPage:
    """Find movie and TV TMDb IDs and availability in the Seerr catalog. Excludes people."""
    async with api_session(config) as api:
        return await seerr.search(api.config, query, page)


async def get_requests(
    status: seerr.Filter = "all",
    media_type: seerr.Scope = "all",
    page: PageNumber = 1,
    page_size: PageSize = 10,
    include_titles: bool = False,
) -> Page[seerr.Request]:
    """Page through Seerr requests without requester details.

    Request status differs from media availability. Optional titles use up to 10 catalog reads.
    """
    async with api_session(config) as api:
        return await seerr.listing(api.config, status, media_type, page, page_size, include_titles)


async def get_request(request_id: ArrId, include_title: bool = True) -> seerr.Request:
    """Look up one Seerr request ID, including the title if its catalog is available."""
    async with api_session(config) as api:
        return await seerr.get(api.config, request_id, include_title)


async def request_media(
    media_type: seerr.Kind,
    tmdb_id: ArrId,
    seasons: seerr.Seasons | None = None,
    is_4k: StrictBool = False,
    confirmation_token: Confirmation = None,
) -> seerr.RequestAction:
    """Preview one Seerr request. Use a TMDb ID for movies and TV and 1–20 explicit TV seasons.

    Seerr can auto-approve and start downloading. Show the exact selection to the user.
    Only after approval repeat the same call with its confirmation_token within five minutes.
    """
    async with api_session(config) as api:
        return await seerr.create(api, media_type, tmdb_id, seasons, is_4k, confirmation_token)


async def review_request(
    request_id: ArrId,
    decision: seerr.Decision,
    confirmation_token: Confirmation = None,
) -> seerr.RequestAction:
    """Preview approval or decline of one pending Seerr request. Approval may start downloads.

    Show the user the request ID, media, tier, seasons and decision. Only after approval repeat
    the same call with its confirmation_token within five minutes.
    """
    async with api_session(config) as api:
        return await seerr.review(api, request_id, decision, confirmation_token)


async def get_indexer_health(
    days: Annotated[int, Field(ge=1, le=90)] = 7,
    page: PageNumber = 1,
    page_size: PageSize = 20,
) -> indexers.IndexerReport:
    """Read Prowlarr indexer availability, temporary backoff times and recent query counts.

    A configured indexer can be enabled but temporarily unavailable. No test query is issued.
    """
    async with api_session(config) as api:
        return await indexers.inspect(api.config, days, page, page_size)


async def get_download_clients(
    client: downloads.ClientScope = "all",
    page: PageNumber = 1,
    page_size: PageSize = 10,
) -> downloads.DownloadReport:
    """Inspect qBittorrent incomplete transfers and the SABnzbd queue without changing downloads.

    Each client reports its own progress, connection errors and whether the first 200 rows
    were enough. The all scope selects only configured clients.
    """
    if config is None:
        raise ValueError("Server not configured.")
    return await downloads.read(config, client, page, page_size)


async def audit_monitoring(
    service: Scope = "all",
    series_id: ArrId | None = None,
    page: PageNumber = 1,
    page_size: PageSize = 10,
) -> AuditScope:
    """Review skipped movies and monitoring differences between series and regular seasons.

    Supply a Sonarr series_id for an episode audit including specials. Differences may be
    intentional. Never changes monitoring.
    """
    if series_id is not None:
        if service == "radarr":
            raise ValueError("series_id requires Sonarr.")
        service = "sonarr"
    return await read_services(
        config,
        service,
        AuditScope,
        lambda api, svc: audits.monitoring(api, svc, series_id, page, page_size),
    )


async def audit_jellyfin(
    service: Scope = "all",
    page: PageNumber = 1,
    page_size: Annotated[int, Field(ge=1, le=20)] = 10,
) -> VisibilityScope:
    """Compare a page of movies and shows with files to the configured Jellyfin viewer.

    Returns counts for this page only. A missing match may reflect metadata or viewer access.
    Use audit_episode_mapping for individual episodes in a series.
    """
    return await read_services(
        config,
        service,
        VisibilityScope,
        lambda api, svc: audits.visibility(api, svc, page, page_size),
    )


async def audit_episode_mapping(
    series_id: ArrId,
    season_number: Number | None = None,
    page: PageNumber = 1,
    page_size: PageSize = 20,
) -> audits.Mapping:
    """Compare Sonarr and Jellyfin episode IDs and numbers, including specials and anime.

    Check TVDB conflicts, alternate absolute numbering, multi-episode files and possible cour
    breaks (45+ days between consecutive episodes on this page). Use season_number=0 for specials.
    """
    async with api_session(config) as api:
        return await audits.mapping(api, series_id, season_number, page, page_size)


async def explain_release_rejections(
    movie_id: ArrId | None = None,
    episode_id: ArrId | None = None,
    page: PageNumber = 1,
    page_size: PageSize = 10,
) -> releases.Decisions:
    """Run an interactive Arr release lookup for one movie or episode and group rejection reasons.

    This contacts configured indexers and may use quota. Never grabs a release or starts a download.
    """
    ref = MediaRef.select(movie_id, None, episode_id)
    async with api_session(config) as api:
        return await releases.explain(api, ref, page, page_size)


async def preview_bulk_action(
    operation: management.Operation,
    targets: bulk.Targets,
    monitored: StrictBool | None = None,
    quality_profile_id: ArrId | None = None,
) -> bulk.BatchResult:
    """Preview one operation for 1–10 explicit local targets. Each needs one Arr ID.

    Provide monitored for set_monitoring or quality_profile_id for set_quality_profile.
    Use one service per profile. Search upgrades may replace files. Show all item outcomes
    and wait for user approval before using apply_bulk_action.
    """
    async with api_session(config) as api:
        return await bulk.preview(api, operation, targets, monitored, quality_profile_id)


async def apply_bulk_action(
    confirmation_token: Annotated[str, Field(min_length=1, max_length=128)],
) -> bulk.BatchResult:
    """After user approval, apply only eligible items from preview_bulk_action within five minutes.

    Rechecks each item. Results can be partial and there is no rollback. Inspect unconfirmed
    items in Arr before retrying. Never automatically repeat this call.
    """
    async with api_session(config) as api:
        return await bulk.apply(api, confirmation_token)


def _search_result(row: Record, media_type: str) -> MediaSearchResult:
    return MediaSearchResult(
        title=row.get("title") or "Unknown",
        year=row.get("year"),
        overview=row.get("overview") or "No overview available",
        tmdb_id=row.get("tmdbId"),
        tvdb_id=row.get("tvdbId") if media_type == "tv" else None,
        poster_path=row.get("remotePoster"),
        media_type=media_type,
    )


async def search_movies(title: str) -> dict[str, Any]:
    """Look up movies by title in Radarr's catalog. Use search_library to check local files."""
    try:
        active_config = _require_config("radarr")
    except ValueError as exc:
        return {"error": str(exc), "results": []}

    try:
        async with api_session(active_config) as api:
            movies = await api.search_radarr_movies(title)
            if not movies:
                return {
                    "message": f"No movies found matching '{title}'",
                    "results": [],
                    "searched_query": title,
                }
            results = [_search_result(row, "movie").model_dump() for row in movies[:10]]
        return {"results": results, "total_found": len(results), "searched_query": title}
    except ArrError as exc:
        return {"error": f"Error during movie search: {exc}", "results": []}


async def search_shows(
    title: Annotated[str, Field(min_length=1, max_length=256)],
) -> ShowSearchResponse:
    """Search Sonarr's external TV catalog without adding a show. Returns up to five matches."""
    if not title.strip():
        raise ValueError("Enter a show title.")
    return await search_and_add_show(title)


async def add_movie_by_id(
    tmdb_id: ArrId,
    root_folder: str | None = None,
    quality_profile_id: ArrId | None = None,
    confirmation_token: Confirmation = None,
) -> AddMediaResponse:
    """Add by TMDb ID and start a search. Immediate unless test_config reports confirm_adds.

    If a preview is returned, show it and only after approval repeat the same arguments
    with its confirmation_token within five minutes.
    """
    async with api_session(_require_config("radarr")) as api:
        return await additions.add(
            api,
            "radarr",
            tmdb_id,
            f"Movie (TMDb ID: {tmdb_id})",
            root_folder,
            quality_profile_id,
            confirmation_token,
        )


async def search_and_add_show(
    description: str,
    auto_add: StrictBool = False,
    quality_profile_id: ArrId | None = None,
    confirmation_token: Confirmation = None,
) -> ShowSearchResponse:
    """Look up shows. auto_add=True adds one unique match and searches unless confirm_adds is on.

    When auto_add_result is a preview, show it and only after approval repeat the same
    arguments with its confirmation_token within five minutes. Prefer search_shows for reads.
    """
    async with api_session(_require_config("sonarr")) as api:
        try:
            if confirmation_token is not None and not auto_add:
                raise ValueError("An add confirmation requires auto_add=True.")
            shows = await api.search_sonarr_shows(description)
            results = [_search_result(row, "tv") for row in shows[:5]]
            outcome = None
            if auto_add:
                if len(shows) != 1:
                    outcome = AddMediaResponse(
                        success=False,
                        message=f"Auto-add requires exactly one result; found {len(shows)}",
                    )
                elif (
                    type(shows[0].get("tvdbId")) is not int
                    or not results[0].tvdb_id
                    or not 0 < results[0].tvdb_id <= 2_147_483_647
                ):
                    outcome = AddMediaResponse(
                        success=False,
                        message=f"Cannot auto-add '{results[0].title}': no TVDB ID available",
                    )
                else:
                    outcome = await additions.add(
                        api,
                        "sonarr",
                        results[0].tvdb_id,
                        results[0].title,
                        None,
                        quality_profile_id,
                        confirmation_token,
                        query=description,
                        listing=shows[0],
                    )
            return ShowSearchResponse(
                results=results, auto_add_requested=auto_add, auto_add_result=outcome
            )
        finally:
            # An ambiguous, changed or failed lookup must also retire an approval.
            api.config.confirmations.discard(confirmation_token)


async def add_show_by_tvdb_id(
    tvdb_id: ArrId,
    title: str,
    root_folder: str | None = None,
    quality_profile_id: ArrId | None = None,
    confirmation_token: Confirmation = None,
) -> AddMediaResponse:
    """Add by TVDB ID and search. Immediate unless test_config reports confirm_adds.

    If a preview is returned, show it and only after approval repeat the same arguments
    with its confirmation_token within five minutes.
    """
    async with api_session(_require_config("sonarr")) as api:
        return await additions.add(
            api, "sonarr", tvdb_id, title, root_folder, quality_profile_id, confirmation_token
        )


async def trace_request(
    request_id: ArrId,
    include_jellyfin: bool = True,
    include_clients: bool = True,
) -> trace.Trace:
    """Follow a Seerr request into the configured Arr library, download queue and Jellyfin.

    Cross-check provider IDs. For TV, summarize the requested seasons and diagnose one
    example episode, prioritizing missing episodes. A match alone cannot verify the tier.
    """
    async with api_session(config) as api:
        return await trace.follow(api, request_id, include_jellyfin, include_clients)


async def _connections(settings: ServerConfig) -> dict[str, Any]:
    errors: dict[str, str] = {}

    async def prowlarr() -> None:
        if settings.prowlarr.enabled:
            await health.observe(errors, "prowlarr", indexers.inspect(settings, 1, 1, 1))

    async def requests() -> None:
        if settings.seerr.enabled:
            await health.observe(errors, "seerr", seerr.listing(settings, "all", "all", 1, 1))

    clients, _, _ = await asyncio.gather(downloads.optional(settings, True), prowlarr(), requests())
    for name, error in clients.errors.items():
        errors[name] = error
    status = {}
    for name in ("prowlarr", "qbittorrent", "sabnzbd", "seerr"):
        enabled = getattr(settings, name).enabled
        if name in errors:
            status[f"{name}_error"] = errors[name]
            status[f"{name}_connectivity"] = "error"
        else:
            status[f"{name}_connectivity"] = "connected" if enabled else "not_configured"
    return status


async def test_config() -> dict[str, Any]:
    """Check permissions and connectivity without reporting server URLs or root paths."""
    if not config:
        return {"error": "No configuration loaded"}
    status = {
        "config_loaded": True,
        "read_only": config.read_only,
        "confirm_adds": config.confirm_adds,
        "history_enabled": config.state_dir is not None,
        "maintenance_rules": config.rules.model_dump(),
        "quality_profile_id": config.quality_profile_id,
        "radarr_quality_profile_id": config.profile_id("radarr"),
        "sonarr_quality_profile_id": config.profile_id("sonarr"),
        "radarr_root_folder_set": bool(config.radarr_root_folder),
        "sonarr_root_folder_set": bool(config.sonarr_root_folder),
    }
    async with api_session(config) as api:
        radarr, sonarr, jellyfin_status, optional_status = await asyncio.gather(
            api.check_radarr_status(),
            api.check_sonarr_status(),
            jellyfin.status(api),
            _connections(api.config),
        )
        for name, result in (("radarr", radarr), ("sonarr", sonarr)):
            status[f"{name}_api_key_set"] = bool(api.config.api_key(name))
            if not api.config.api_key(name):
                status[f"{name}_connectivity"] = "no_api_key"
                continue
            status[f"{name}_connectivity"] = result["status"]
            if result["status"] == "connected":
                status[f"{name}_version"] = result["data"].get("version")
            else:
                status[f"{name}_error"] = result["message"]
        status.update(jellyfin_status)
        status.update(optional_status)
    return status


async def get_server_status() -> dict[str, Any]:
    """Read Radarr and Sonarr system status and connectivity."""
    if not config:
        return {"error": "Server not configured"}

    async with api_session(config) as api:
        radarr, sonarr = await asyncio.gather(api.check_radarr_status(), api.check_sonarr_status())
    return {"radarr": radarr, "sonarr": sonarr, "timestamp": datetime.now(UTC).isoformat()}


def create_server(*, read_only: bool = False) -> FastMCP:
    """The read-only server never registers operations capable of modifying a library."""
    server = FastMCP(
        "Arr Assistant MCP Server", version=__version__, instructions=prompts.INSTRUCTIONS
    )
    for recipe in (prompts.library_checkup, prompts.request_progress, prompts.watch_tonight):
        server.prompt(recipe)
    server.custom_route("/healthz", methods=["GET"])(healthz)
    for tool in (
        test_config,
        get_server_status,
        search_movies,
        search_library,
        get_series_details,
        get_download_queue,
        get_missing_media,
        get_upcoming,
        get_disk_space,
        diagnose_media,
        get_quality_profiles,
        get_upgrade_candidates,
        get_command_status,
        search_jellyfin,
        check_jellyfin,
        trace_request,
        search_shows,
        get_library_history,
        get_storage_forecast,
        get_maintenance_plan,
        recommend_media,
        search_request_catalog,
        get_requests,
        get_request,
        get_download_clients,
        get_indexer_health,
        get_library_health,
        get_stalled_downloads,
        audit_monitoring,
        audit_jellyfin,
        audit_episode_mapping,
        explain_release_rejections,
    ):
        server.tool(tool, annotations={"readOnlyHint": True})
    if not read_only:
        # search_and_add_show can POST even though its default operation is a lookup.
        for tool in (
            add_movie_by_id,
            add_show_by_tvdb_id,
            search_and_add_show,
            set_monitoring,
            set_quality_profile,
            retry_download,
            search_upgrade,
            record_snapshot,
            request_media,
            review_request,
            preview_bulk_action,
            apply_bulk_action,
        ):
            server.tool(tool, annotations={"readOnlyHint": False})
    return server


mcp = create_server()


def _configure(settings: ServerConfig) -> None:
    global config, mcp
    if settings.read_only != (config.read_only if config else False):
        mcp = create_server(read_only=settings.read_only)
    config = settings


def setup_config(
    radarr_url: str,
    radarr_api_key: str,
    sonarr_url: str,
    sonarr_api_key: str,
    quality_profile_id: int = 1,
    radarr_root_folder: str | None = None,
    sonarr_root_folder: str | None = None,
    read_only: bool = False,
    jellyfin_url: str = "",
    jellyfin_api_key: str = "",
    jellyfin_user_id: str = "",
    radarr_quality_profile_id: int | None = None,
    sonarr_quality_profile_id: int | None = None,
    confirm_adds: bool = False,
) -> None:
    """Setup server configuration"""
    _configure(
        ServerConfig(
            read_only=read_only,
            confirm_adds=confirm_adds,
            jellyfin_url=jellyfin_url,
            jellyfin_api_key=jellyfin_api_key,
            jellyfin_user_id=jellyfin_user_id,
            radarr_url=radarr_url,
            radarr_api_key=radarr_api_key,
            sonarr_url=sonarr_url,
            sonarr_api_key=sonarr_api_key,
            quality_profile_id=quality_profile_id,
            radarr_quality_profile_id=radarr_quality_profile_id,
            sonarr_quality_profile_id=sonarr_quality_profile_id,
            radarr_root_folder=radarr_root_folder,
            sonarr_root_folder=sonarr_root_folder,
        )
    )


def load_config_from_env() -> None:
    """Load server configuration from environment variables."""
    _configure(ServerConfig.from_env())


def main() -> None:
    """Run stdio locally or authenticated, stateless Streamable HTTP remotely."""
    transport = os.getenv("ARR_MCP_TRANSPORT", "stdio").strip().lower()
    if transport not in {"stdio", "http"}:
        raise SystemExit("ARR_MCP_TRANSPORT must be stdio or http")
    try:
        load_config_from_env()
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if transport == "stdio":
        # The optional FastMCP startup banner checks PyPI for updates.
        mcp.run(transport="stdio", show_banner=False)
    else:
        run_http(mcp)


if __name__ == "__main__":
    main()
