"""Bounded, read-only views of the Arr queue, wanted list, calendar, and disks."""

from collections.abc import Callable
from contextlib import aclosing
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, Field, PrivateAttr

from arr_assistant_mcp.client import ArrError, MediaServerAPI, Record, message_text, records
from arr_assistant_mcp.config import ServerConfig, Service
from arr_assistant_mcp.library import Episode, Movie, utc_time
from arr_assistant_mcp.models import Page, ServiceResults, SortedPage


async def _paged[T](
    api: MediaServerAPI,
    service: Service,
    path: str,
    page: int,
    page_size: int,
    convert: Callable[[Record], T],
    **params: bool,
) -> Page[T]:
    data = await api.get_object(service, path, page=page, pageSize=page_size, **params)
    total = data.get("totalRecords")
    returned_page = data.get("page", page)
    rows = records(data.get("records"))
    if (
        type(total) is not int
        or total < 0
        or type(returned_page) is not int
        or returned_page < 1
        or len(rows) > page_size
        or len(rows) > max(0, total - (returned_page - 1) * page_size)
        or data.get("pageSize", page_size) != page_size
    ):
        raise ArrError(f"{service.capitalize()} returned invalid pagination.")
    if returned_page != page:
        # Both queue APIs can return an earlier page when the requested page is
        # past the end. Never repeat those items while paging the longer queue.
        if path != "queue" or returned_page > page or (page - 1) * page_size < total:
            raise ArrError(f"{service.capitalize()} returned an unexpected page.")
        rows = []
    return Page(
        page=page,
        page_size=page_size,
        total=total,
        has_more=page * page_size < total,
        items=[convert(row) for row in rows],
    )


def _messages(row: Record, config: ServerConfig) -> list[str]:
    messages = []
    if error := message_text(row.get("errorMessage"), config):
        messages.append(error)
    for status in records(row.get("statusMessages") or []):
        lines = status.get("messages") or []
        if not isinstance(lines, list):
            raise ArrError("Invalid queue status messages.")
        for line in [status.get("title"), *lines]:
            if (text := message_text(line, config)) and text not in messages:
                messages.append(text)
                if len(messages) >= 6:
                    return messages
    return messages


def _bytes(value: object) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 2**63:
        return int(value)
    return None


def download_key(value: object) -> bytes | None:
    """Correlate a queue row without returning download IDs to the model."""
    if not isinstance(value, str) or not value.strip():
        return None
    return sha256(value.strip().casefold().encode()).digest()


class QueueItem(BaseModel):
    _download_key: bytes | None = PrivateAttr(default=None)
    queue_id: int | None
    title: str | None
    quality: str | None
    movie_id: int | None
    series_id: int | None
    episode_id: int | None
    season_number: int | None
    episode_number: int | None
    status: str | None
    tracked_download_state: str | None
    tracked_download_status: str | None
    messages: list[str]
    size_bytes: int | None
    remaining_bytes: int | None
    progress_percent: float | None
    time_left: str | None
    estimated_completion_time: datetime | None
    download_client: str | None
    added_at: datetime | None = None

    @classmethod
    def from_arr(cls, row: Record, config: ServerConfig) -> "QueueItem":
        media = row.get("movie") or row.get("series") or {}
        episode = row.get("episode") or {}
        if not isinstance(media, dict) or not isinstance(episode, dict):
            raise ArrError("Invalid queue media record.")
        quality = row.get("quality")
        if isinstance(quality, dict):
            quality = quality.get("quality")
        size = _bytes(row.get("size"))
        left = _bytes(row.get("sizeleft", row.get("sizeLeft")))
        progress = None
        if size and left is not None and left <= size:
            progress = round(100 * (size - left) / size, 2)
        item = cls(
            queue_id=row.get("id"),
            title=media.get("title") or message_text(row.get("title"), config),
            quality=quality.get("name") if isinstance(quality, dict) else None,
            movie_id=row.get("movieId"),
            series_id=row.get("seriesId"),
            episode_id=row.get("episodeId"),
            season_number=row.get("seasonNumber", episode.get("seasonNumber")),
            episode_number=episode.get("episodeNumber"),
            status=row.get("status"),
            tracked_download_state=row.get("trackedDownloadState"),
            tracked_download_status=row.get("trackedDownloadStatus"),
            messages=_messages(row, config),
            size_bytes=size,
            remaining_bytes=left,
            progress_percent=progress,
            time_left=row.get("timeleft", row.get("timeLeft")),
            estimated_completion_time=utc_time(row.get("estimatedCompletionTime")),
            download_client=row.get("downloadClient"),
            added_at=utc_time(row.get("added")),
        )
        item._download_key = download_key(row.get("downloadId"))
        return item


async def download_queue(
    api: MediaServerAPI, service: Service, page: int, page_size: int
) -> Page[QueueItem]:
    params = (
        {"includeMovie": True, "includeUnknownMovieItems": True}
        if service == "radarr"
        else {"includeSeries": True, "includeEpisode": True, "includeUnknownSeriesItems": True}
    )
    return await _paged(
        api,
        service,
        "queue",
        page,
        page_size,
        lambda row: QueueItem.from_arr(row, api.config),
        **params,
    )


async def wanted_media(
    api: MediaServerAPI,
    service: Service,
    page: int,
    page_size: int,
    monitored: bool,
    *,
    cutoff: bool = False,
) -> Page[Movie | Episode]:
    now = datetime.now(UTC)
    params = {"monitored": monitored}
    if service == "sonarr":
        params["includeSeries"] = True
        if cutoff:
            params["includeEpisodeFile"] = True
    return await _paged(
        api,
        service,
        "wanted/cutoff" if cutoff else "wanted/missing",
        page,
        page_size,
        Movie.from_arr if service == "radarr" else lambda row: Episode.from_arr(row, now),
        **params,
    )


EventType = Literal["cinema", "digital", "physical", "release", "episode"]


class CalendarEvent[Media: Movie | Episode](BaseModel):
    date_utc: datetime
    event_type: EventType
    media: Media


class Upcoming(ServiceResults[Page[CalendarEvent[Movie]], Page[CalendarEvent[Episode]]]):
    start: date
    end_exclusive: date


async def calendar(
    api: MediaServerAPI,
    service: Service,
    start: date,
    end: date,
    include_unmonitored: bool,
    page: int,
    page_size: int,
) -> Page[CalendarEvent]:
    params = {
        "start": f"{start}T00:00:00Z",
        "end": f"{end}T00:00:00Z",
        "unmonitored": include_unmonitored,
    }
    if service == "sonarr":
        params["includeSeries"] = True
    events = SortedPage[CalendarEvent](page, page_size)
    dates: dict[EventType, datetime | None]
    now = datetime.now(UTC)
    async with aclosing(api.collection(service, "calendar", **params)) as stream:
        async for row in stream:
            if not include_unmonitored and row.get("monitored") is False:
                continue
            if service == "sonarr":
                media = Episode.from_arr(row, now)
                if not include_unmonitored and media.series_monitored is False:
                    continue
                dates = {"episode": media.air_date_utc}
            else:
                media = Movie.from_arr(row)
                dates = {
                    "cinema": utc_time(row.get("inCinemas")),
                    "digital": utc_time(row.get("digitalRelease")),
                    "physical": utc_time(row.get("physicalRelease")),
                }
                if not any(dates.values()):
                    dates["release"] = utc_time(row.get("releaseDate"))

            # Arr can return boundary rows and movies with other dates outside the window.
            for kind, when in dates.items():
                if when and start <= when.date() < end:
                    event = CalendarEvent(date_utc=when, event_type=kind, media=media)
                    events.add((when, kind, media.title or "", row["id"]), event)

    return events.result()


class Disk(BaseModel):
    path: str
    label: str | None
    free_bytes: int = Field(ge=0)
    total_bytes: int = Field(ge=0)
    free_percent: float | None


async def disk_space(api: MediaServerAPI, service: Service) -> list[Disk]:
    disks = []
    for row in await api.get_list(service, "diskspace"):
        free, total = _bytes(row.get("freeSpace")), _bytes(row.get("totalSpace"))
        path = row.get("path")
        if free is None or total is None or not isinstance(path, str) or not path:
            raise ArrError(f"{service.capitalize()} returned invalid disk space.")
        disks.append(
            Disk(
                path=path,
                label=row.get("label"),
                free_bytes=free,
                total_bytes=total,
                free_percent=round(free * 100 / total, 2) if total and free <= total else None,
            )
        )
    return disks
