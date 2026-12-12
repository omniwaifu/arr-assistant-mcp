"""Controlled searches for a missing item or an existing file below its quality cutoff."""

from datetime import UTC, datetime
from typing import Literal

from pydantic import ValidationError

from arr_assistant_mcp.client import ArrError, ArrRejected, MediaServerAPI, Record
from arr_assistant_mcp.confirmation import ACTION_COOLDOWN_SECONDS
from arr_assistant_mcp.library import Episode, MediaRef, Movie
from arr_assistant_mcp.management import ActionResult, CommandStatus, require_writable
from arr_assistant_mcp.quality import profile

type SearchKind = Literal["retry_download", "search_upgrade"]


def _ineligible(item: Movie | Episode, operation: SearchKind) -> str | None:
    if item.monitored is not True or (
        isinstance(item, Episode) and item.series_monitored is not True
    ):
        return "The item and its parent series must be confirmed monitored."
    if isinstance(item, Movie) and item.is_available is not True:
        return "Radarr has not confirmed that this movie is available."
    if isinstance(item, Episode) and (
        item.air_date_utc is None or item.air_date_utc > datetime.now(UTC)
    ):
        return "Sonarr has not confirmed an aired episode with known file status."
    if item.has_file is None:
        return "Arr did not confirm the file status. Check the library entry first."
    if operation == "retry_download":
        if item.has_file is not False:
            return "Retry requires a confirmed missing file. Use search_upgrade for an upgrade."
    elif not item.has_file or not item.file:
        return "Upgrade search requires an existing file. Use retry_download for a missing item."
    elif not item.file.file_id or item.file.file_id < 1:
        return "Arr did not identify the file to upgrade."
    elif item.file.quality_cutoff_not_met is not True:
        return "Arr has not confirmed that the file is below the quality cutoff."
    elif not item.quality_profile_id or item.quality_profile_id < 1:
        return "Arr did not report the active profile."
    return None


def _may_include(ids: object, target: int) -> bool:
    # An active command with no usable list could cover this target.
    return (
        not isinstance(ids, list)
        or not ids
        or any(type(value) is not int or value <= 0 for value in ids)
        or target in ids
    )


def _overlaps(row: Record, item: Movie | Episode) -> bool:
    """Cover both single-item commands and broader searches started by other clients."""
    if row.get("status") in ("completed", "failed", "aborted", "cancelled", "orphaned"):
        return False
    name = row.get("name")
    if not isinstance(name, str):
        raise ArrError("Invalid active command from Arr.")
    if not name.endswith("Search"):
        return False
    body = row.get("body")
    if not isinstance(body, dict):
        return True
    if isinstance(item, Movie) and name == "MoviesSearch":
        return _may_include(body.get("movieIds"), item.movie_id)
    if isinstance(item, Episode):
        if name == "EpisodeSearch":
            return _may_include(body.get("episodeIds"), item.episode_id)
        if name in ("SeriesSearch", "SeasonSearch"):
            series_id = body.get("seriesId")
            if type(series_id) is not int or series_id <= 0:
                return True
            if series_id != item.series_id:
                return False
            season = body.get("seasonNumber")
            return (
                name == "SeriesSearch"
                or type(season) is not int
                or season < 0
                or season == item.season_number
            )
    # Searches covering an entire library can overlap any matching item.
    return name in {
        "MissingMoviesSearch",
        "CutoffUnmetMoviesSearch",
        "MissingEpisodeSearch",
        "CutoffUnmetEpisodeSearch",
    }


async def _busy(api: MediaServerAPI, ref: MediaRef, item: Movie | Episode) -> str | None:
    key = "movieId" if isinstance(item, Movie) else "episodeId"
    params = {"movieId" if isinstance(item, Movie) else "episodeIds": ref.id}
    queue = await api.get_list(ref.service, "queue/details", **params)
    if any(row.get(key) == ref.id for row in queue):
        return "An item is already in the queue. Check diagnose_media before trying again."
    if any(type(row.get(key)) is not int or row[key] <= 0 for row in queue):
        return "The queue contains an unidentifiable item. Check the queue in Arr."
    commands = await api.get_list(ref.service, "command")
    if any(_overlaps(command, item) for command in commands):
        return "An active Arr search may already cover this item."
    return None


async def search(
    api: MediaServerAPI,
    ref: MediaRef,
    operation: SearchKind,
    token: str | None,
) -> ActionResult:
    require_writable(api)
    gate = api.config.confirmations
    key = (ref.kind, ref.id)
    with gate.reserve(key, token):
        target = await ref.read(api)
        if not isinstance(target, (Movie, Episode)):
            raise ValueError("Search one movie or episode at a time.")
        plan = ActionResult(
            operation=operation,
            service=ref.service,
            target=target,
            status="preview",
            message="",
        )
        if reason := _ineligible(target, operation):
            return plan.outcome("blocked", reason)
        if gate.recently_sent(key):
            return plan.outcome(
                "blocked",
                f"Recent search. Check again after {ACTION_COOLDOWN_SECONDS} seconds.",
            )
        if operation == "search_upgrade":
            assert target.quality_profile_id is not None
            plan.profile = await profile(api, ref.service, target.quality_profile_id)
            if not plan.profile.upgrade_allowed:
                return plan.outcome(
                    "blocked", "Upgrades are disabled in the active quality profile."
                )
        if reason := await _busy(api, ref, target):
            return plan.outcome("blocked", reason)

        if isinstance(target, Movie):
            name, field = "MoviesSearch", "movieIds"
        else:
            name, field = "EpisodeSearch", "episodeIds"
        plan.message = (
            f"Start one automatic {ref.service.capitalize()} search for this {ref.kind}. "
            "Arr may download a replacement and upgrade the existing file."
            if operation == "search_upgrade"
            else f"Search again for this missing {ref.kind}. Arr may start a download."
        )
        if not await plan.authorize(api, ref, token):
            return plan

        # Reserve before sending. Even a cancelled request may reach Arr.
        gate.mark_sent(key)
        try:
            data = await api.update(ref.service, "command", {"name": name, field: [ref.id]})
            if not data or data.get("name") != name:
                raise ArrError("Unexpected command receipt.")
            body = data.get("body")
            if body is not None:
                ids = body.get(field) if isinstance(body, dict) else None
                if ids != [ref.id] or type(ids[0]) is not int:
                    raise ArrError("Unexpected command target.")
            plan.command = CommandStatus.from_arr(ref.service, data, api.config)
        except ArrRejected as exc:
            gate.clear_rejected(key)
            return plan.outcome("blocked", str(exc))
        except (ArrError, ValidationError):
            return plan.outcome(
                "unconfirmed", "The search may have started. Check Arr before retrying."
            )
        return plan.outcome(
            "submitted", "Arr accepted the search. Check get_command_status and get_download_queue."
        )
