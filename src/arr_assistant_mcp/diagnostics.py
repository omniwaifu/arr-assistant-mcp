"""Explain an individual movie or episode using only evidence returned by Arr."""

import asyncio
from collections.abc import Awaitable, Collection
from contextlib import aclosing
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ValidationError

from arr_assistant_mcp import downloads
from arr_assistant_mcp import jellyfin as jellyfin_api
from arr_assistant_mcp.activity import QueueItem
from arr_assistant_mcp.client import ArrError, MediaServerAPI, message_text, records
from arr_assistant_mcp.config import Service
from arr_assistant_mcp.jellyfin import JellyfinCheck
from arr_assistant_mcp.library import (
    Episode,
    Movie,
    get_episode,
    get_movie,
    get_series,
    series_episodes,
    utc_time,
)

type EvidenceSource = Literal["queue", "history", "jellyfin", "sabnzbd", "qbittorrent"]


class HistoryEvent(BaseModel):
    event_type: str
    date: datetime
    message: str | None


class Diagnosis(BaseModel):
    service: Service
    media: Movie | Episode
    state: str
    summary: str
    next_step: str | None
    queue_total: int | None
    queue: list[QueueItem]
    recent_history: list[HistoryEvent]
    errors: dict[EvidenceSource, str]
    jellyfin: JellyfinCheck | None = None
    transfers: list[downloads.Transfer]
    client_scan_truncated: bool


async def _episode_by_number(
    api: MediaServerAPI, series_id: int, season_number: int | None, episode_number: int | None
) -> Episode:
    series = await get_series(api, series_id)
    now = datetime.now(UTC)
    selected = None
    latest = None
    async with aclosing(series_episodes(api, series, season_number, now)) as stream:
        async for episode in stream:
            if episode_number is not None:
                if episode.episode_number == episode_number:
                    if selected:
                        raise ArrError("Multiple matching episodes. Specify the Sonarr episode_id.")
                    selected = episode
            elif (
                (season_number is not None or episode.season_number > 0)
                and episode.air_date_utc is not None
                and episode.air_date_utc <= now
            ):
                key = (episode.air_date_utc, episode.season_number, episode.episode_number)
                if latest is None or key > latest:
                    selected, latest = episode, key

    if selected is not None:
        return selected
    if episode_number is not None:
        raise ArrError("Sonarr has no record of that season and episode.")
    raise ArrError("No episode with a confirmed past air time. Check get_series_details.")


async def _queue(api: MediaServerAPI, service: Service, media_id: int) -> list[QueueItem]:
    key = "movieId" if service == "radarr" else "episodeId"
    params = {"movieId" if service == "radarr" else "episodeIds": media_id}
    rows = await api.get_list(service, "queue/details", **params)
    queue = [QueueItem.from_arr(row, api.config) for row in rows if row.get(key) == media_id]
    queue.sort(key=lambda item: _QUEUE_PRIORITY[queue_state(item)])
    return queue


async def _history(api: MediaServerAPI, service: Service, media_id: int) -> list[HistoryEvent]:
    key = "movieId" if service == "radarr" else "episodeId"
    params = {"movieIds" if service == "radarr" else "episodeId": media_id}
    data = await api.get_object(
        service, "history", page=1, pageSize=5, sortKey="date", sortDirection="descending", **params
    )
    events = []
    for row in records(data.get("records")):
        if row.get(key) != media_id:
            continue
        # Deliberately omit download IDs, paths, URLs and the rest of the history data.
        details = row.get("data")
        message = None
        if isinstance(details, dict) and row.get("eventType") == "downloadFailed":
            message = message_text(details.get("message"), api.config)
        when, event = utc_time(row.get("date")), row.get("eventType")
        if when is None or not isinstance(event, str):
            raise ArrError(f"Invalid history data from {service.capitalize()}.")
        events.append(HistoryEvent(date=when, event_type=event, message=message))
    return sorted(events, key=lambda event: event.date, reverse=True)[:5]


# Multiple releases can match the same movie or episode. Put the evidence used for
# the summary first so it is still visible when we return only five queue entries.
_QUEUE_ADVICE = {
    "import_blocked": ("Arr reports a blocked import.", "Inspect the item in Activity → Queue."),
    "import_warning": (
        "Arr reported an import warning.",
        "Review the import messages in Activity → Queue.",
    ),
    "importing": ("Arr is importing the download.", "Check again after the import."),
    "import_pending": ("Arr is waiting to import the download.", "Check the queue messages."),
    "client_unavailable": (
        "Arr reports that the download client is unavailable.",
        "Check the download client connection in Arr.",
    ),
    "downloading": ("A download is in progress.", "Check progress and time left in the queue."),
    "paused": ("The download is paused.", "Check the download client."),
    "download_failed": ("Arr reports a failed download.", "Check the queue messages."),
    "queue_warning": ("Arr reports a queue problem.", "Check the queue messages."),
    "ignored": ("Arr is ignoring this download.", "Review the download in Arr history."),
    "download_complete": (
        "The download completed, but a library file is not confirmed.",
        "Check the import status and recent history in Arr.",
    ),
    "delayed": ("Arr delayed this release.", "Review the delay and release time in the queue."),
    "queued": ("Arr lists a matching queue item.", "Check its status and messages."),
}
_QUEUE_PRIORITY = {state: index for index, state in enumerate(_QUEUE_ADVICE)}


def queue_state(item: QueueItem) -> str:
    state, status = item.tracked_download_state, item.status
    warning = item.tracked_download_status in {"warning", "error"} or status == "warning"
    if state == "importBlocked":
        return "import_blocked"
    if state == "importing":
        return "importing"
    if state == "importPending":
        return "import_warning" if warning else "import_pending"
    if state == "ignored":
        return "ignored"
    if status == "downloadClientUnavailable":
        return "client_unavailable"
    if status == "failed" or state in {"failed", "failedPending"}:
        return "download_failed"
    if warning:
        return "queue_warning"
    if status == "completed" or state == "imported":
        return "download_complete"
    if status == "paused":
        return "paused"
    if status == "delay":
        return "delayed"
    if status == "downloading" or (not status and state == "downloading"):
        return "downloading"
    return "queued"


def explain_queue(item: QueueItem) -> tuple[str, str, str]:
    state = queue_state(item)
    summary, next_step = _QUEUE_ADVICE[state]
    if state in {"import_blocked", "import_warning"}:
        messages = " ".join(item.messages).lower()
        if "no files found are eligible for import" in messages:
            summary = "Arr found no eligible files to import."
            next_step = (
                "Check that Arr can see the completed download folder and that it contains "
                "a supported media file for this title."
            )
        elif "permission denied" in messages or (
            "access to the path" in messages and "denied" in messages
        ):
            summary = "Arr reports a permission error during import."
            next_step = "Check Arr's access to the completed download and library folders."
        elif "no space left" in messages or "not enough free space" in messages:
            summary = "Arr reports insufficient space for the import."
            next_step = "Use get_disk_space to check free space on the destination mount."
    return state, summary, next_step


def _explain(
    media: Movie | Episode,
    queue: list[QueueItem],
    history: list[HistoryEvent],
    errors: Collection[str],
) -> tuple[str, str, str | None]:
    if media.has_file:
        summary = "Arr reports a file in the library."
        if queue and queue_state(queue[0]) in {"import_blocked", "import_warning"}:
            _, issue, next_step = explain_queue(queue[0])
            return "present", f"{summary} {issue}", next_step
        return "present", summary, None
    if queue:
        return explain_queue(queue[0])

    if media.monitored is False or (isinstance(media, Episode) and media.series_monitored is False):
        return (
            "unmonitored",
            "Monitoring is off for this item or its series.",
            "Check monitoring in Arr.",
        )
    if isinstance(media, Episode) and media.state == "unaired":
        return "unaired", "The episode's scheduled air time is still ahead.", None
    if isinstance(media, Movie) and media.is_available is False:
        return (
            "not_available",
            "Radarr does not yet consider the movie available.",
            "Check its release dates and minimum availability setting.",
        )
    if "queue" in errors:
        return "unknown", "The queue could not be checked.", "Check the queue error and retry."
    if history and history[0].event_type == "downloadFailed":
        return (
            "recent_failure",
            "The most recent history event is a failed download.",
            "Review the failure message and download client history.",
        )
    if history and history[0].event_type in {"movieFileDeleted", "episodeFileDeleted"}:
        return (
            "file_deleted",
            "The latest history entry reports a deleted file.",
            "Review Arr history.",
        )
    if media.has_file is False:
        return (
            "no_file",
            "Arr reports no file and no matching queue item. The cause is unconfirmed.",
            "Review the item's history and interactive search results in Arr.",
        )
    return "unknown", "Arr did not confirm the file status.", "Check the library entry in Arr."


async def diagnose(
    api: MediaServerAPI,
    movie_id: int | None,
    episode_id: int | None,
    series_id: int | None,
    season_number: int | None,
    episode_number: int | None,
    include_jellyfin: bool = True,
    include_clients: bool = True,
) -> Diagnosis:
    if sum(i is not None for i in (movie_id, episode_id, series_id)) != 1:
        raise ValueError("Specify exactly one movie_id, episode_id, or series_id.")
    if season_number is not None and series_id is None:
        raise ValueError("season_number requires series_id.")
    if episode_number is not None and season_number is None:
        raise ValueError("episode_number requires series_id and season_number.")

    if movie_id is not None:
        media = await get_movie(api, movie_id)
    elif episode_id is not None:
        media = await get_episode(api, episode_id)
    else:
        assert series_id is not None
        media = await _episode_by_number(api, series_id, season_number, episode_number)
    return await for_media(api, media, include_jellyfin, include_clients)


async def for_media(
    api: MediaServerAPI,
    media: Movie | Episode,
    include_jellyfin: bool,
    include_clients: bool,
) -> Diagnosis:
    """Collect evidence for one already resolved local record."""
    service: Service = "radarr" if isinstance(media, Movie) else "sonarr"
    media_id = media.movie_id if isinstance(media, Movie) else media.episode_id
    errors: dict[EvidenceSource, str] = {}

    async def evidence[T](name: EvidenceSource, fetch: Awaitable[list[T]]) -> list[T]:
        try:
            return await fetch
        except ArrError as exc:
            errors[name] = str(exc)
        except ValidationError:
            errors[name] = f"Invalid {name} data from {service.capitalize()}."
        return []

    async def visibility() -> JellyfinCheck | None:
        if not include_jellyfin or not api.config.jellyfin_enabled:
            return None
        try:
            async with asyncio.timeout(jellyfin_api.OPTIONAL_TIMEOUT_SECONDS):
                return await jellyfin_api.check(api, media)
        except TimeoutError:
            errors["jellyfin"] = "Jellyfin timed out."
        except ArrError as exc:
            errors["jellyfin"] = str(exc)
        except ValidationError:
            errors["jellyfin"] = "Invalid media data while checking Jellyfin."
        return None

    queue, history, listing = await asyncio.gather(
        evidence("queue", _queue(api, service, media_id)),
        evidence("history", _history(api, service, media_id)),
        visibility(),
    )
    state, summary, next_step = _explain(media, queue, history, errors)
    clients = await downloads.optional(
        api.config, include_clients and any(row._download_key for row in queue[:5])
    )
    for name, reason in clients.errors.items():
        errors[name] = reason
    transfers = [item for row in queue[:5] if (item := downloads.match(row, clients))]
    if queue and state in {"downloading", "queued", "paused"}:
        if problem := downloads.problem(downloads.match(queue[0], clients)):
            state, summary, next_step = problem
    if media.has_file and listing and listing.state in {"no_match", "placeholder"}:
        summary = f"{summary} {listing.message}"
        next_step = next_step or "Check Jellyfin library folders, scans, metadata and user access."
    elif media.has_file is False and listing and listing.state == "indexed":
        summary = f"{summary} Jellyfin still lists a matching item."
        if state in {"no_file", "recent_failure", "file_deleted"}:
            next_step = "Compare the Jellyfin listing and Arr library folders before retrying."
    return Diagnosis(
        service=service,
        jellyfin=listing,
        transfers=transfers,
        client_scan_truncated=any(q.truncated for q in clients.clients.values()),
        media=media,
        state=state,
        summary=summary,
        next_step=next_step,
        queue_total=None if "queue" in errors else len(queue),
        queue=queue[:5],
        recent_history=history,
        errors=errors,
    )
