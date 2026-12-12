"""Search the local libraries and classify Sonarr episodes from file and airing evidence."""

import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import AsyncGenerator, Container
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, StrictBool, StrictInt

from arr_assistant_mcp.client import ArrError, MediaServerAPI, Record, records
from arr_assistant_mcp.config import Scope, Service
from arr_assistant_mcp.models import ArrId, Page, SortedPage


def utc_time(value: object) -> datetime | None:
    """Keep missing or undated air times unknown. Arr sends ISO timestamps in UTC."""
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _number(row: Record, key: str) -> int:
    value = row.get(key)
    if type(value) is not int or value < 0:
        raise ArrError(f"Invalid or missing {key} in Arr record.")
    return value


def _has_file(row: Record, prefix: str) -> bool | None:
    flag = row.get("hasFile")
    file_id = row.get(f"{prefix}FileId")
    file = row.get(f"{prefix}File")
    if flag is not None and type(flag) is not bool:
        return None
    if file_id is not None and (type(file_id) is not int or file_id < 0):
        return None
    # Never describe a file as missing if the same response also contains
    # positive file evidence. A retry could otherwise replace an existing file.
    if flag is False and (file_id or file):
        return None
    if flag is not None:
        return flag
    if file_id is not None:
        return None if file_id == 0 and file else file_id > 0
    if isinstance(file, dict) and file:
        return True
    return None


class MediaFile(BaseModel):
    """Quality evidence only. Never include file paths or media source URLs."""

    file_id: StrictInt | None
    quality: str | None
    quality_cutoff_not_met: StrictBool | None
    size_bytes: int | None

    @classmethod
    def from_arr(cls, row: Record, prefix: str) -> "MediaFile | None":
        if not _has_file(row, prefix):
            return None
        data = row.get(f"{prefix}File") or {}
        if not isinstance(data, dict):
            raise ArrError("Invalid file data from Arr.")
        file_id = row.get(f"{prefix}FileId")
        if file_id and data.get("id") and file_id != data["id"]:
            raise ArrError("Arr returned a different media file.")
        quality = data.get("quality")
        if isinstance(quality, dict):
            quality = quality.get("quality")
        return cls(
            file_id=data.get("id") or file_id,
            quality=quality.get("name") if isinstance(quality, dict) else None,
            quality_cutoff_not_met=data.get("qualityCutoffNotMet"),
            size_bytes=data.get("size"),
        )


class Movie(BaseModel):
    movie_id: ArrId
    quality_profile_id: StrictInt | None
    file: MediaFile | None
    tmdb_id: StrictInt | None
    title: str
    year: int | None
    status: str | None
    monitored: StrictBool | None
    has_file: StrictBool | None
    is_available: StrictBool | None
    minimum_availability: str | None
    last_search_time: datetime | None

    @classmethod
    def from_arr(cls, row: Record) -> "Movie":
        return cls(
            movie_id=_number(row, "id"),
            quality_profile_id=row.get("qualityProfileId"),
            file=MediaFile.from_arr(row, "movie"),
            tmdb_id=row.get("tmdbId"),
            title=row.get("title") or "Unknown",
            year=row.get("year"),
            status=row.get("status"),
            monitored=row.get("monitored"),
            has_file=_has_file(row, "movie"),
            is_available=row.get("isAvailable"),
            minimum_availability=row.get("minimumAvailability"),
            last_search_time=utc_time(row.get("lastSearchTime")),
        )


class Series(BaseModel):
    series_id: ArrId
    quality_profile_id: StrictInt | None
    tvdb_id: StrictInt | None
    title: str
    year: int | None
    status: str | None
    monitored: StrictBool | None
    episode_file_count: int | None
    total_episode_count: int | None
    next_airing: datetime | None

    @classmethod
    def from_arr(cls, row: Record) -> "Series":
        stats = row.get("statistics") or {}
        if not isinstance(stats, dict):
            raise ArrError("Invalid Sonarr series statistics.")
        return cls(
            series_id=_number(row, "id"),
            quality_profile_id=row.get("qualityProfileId"),
            tvdb_id=row.get("tvdbId"),
            title=row.get("title") or "Unknown",
            year=row.get("year"),
            status=row.get("status"),
            monitored=row.get("monitored"),
            episode_file_count=stats.get("episodeFileCount"),
            total_episode_count=stats.get("totalEpisodeCount"),
            next_airing=utc_time(row.get("nextAiring")),
        )


class Episode(BaseModel):
    episode_id: ArrId
    tvdb_id: StrictInt | None
    series_tvdb_id: StrictInt | None
    series_year: int | None
    quality_profile_id: StrictInt | None
    file: MediaFile | None
    series_id: ArrId
    series_title: str | None
    season_number: int
    episode_number: int
    absolute_episode_number: int | None
    title: str | None
    air_date_utc: datetime | None
    monitored: StrictBool | None
    series_monitored: StrictBool | None
    has_file: StrictBool | None
    last_search_time: datetime | None
    state: Literal["present", "missing", "unaired", "unmonitored", "unknown"]

    @classmethod
    def from_arr(cls, row: Record, now: datetime, series: Record | None = None) -> "Episode":
        if series is None:
            series = row.get("series") or {}
        if not isinstance(series, dict):
            raise ArrError("Invalid Sonarr series record.")
        if series.get("id") is not None and row.get("seriesId") != series["id"]:
            raise ArrError("Sonarr returned an episode for a different series.")

        air_time = utc_time(row.get("airDateUtc"))
        has_file = _has_file(row, "episode")
        monitored = row.get("monitored")
        series_monitored = series.get("monitored")
        if has_file:
            state = "present"
        elif monitored is False or series_monitored is False:
            state = "unmonitored"
        elif air_time and air_time > now:
            state = "unaired"
        elif air_time and has_file is False and monitored is True and series_monitored is True:
            state = "missing"
        else:
            state = "unknown"
        return cls(
            episode_id=_number(row, "id"),
            tvdb_id=row.get("tvdbId"),
            series_tvdb_id=series.get("tvdbId"),
            series_year=series.get("year"),
            quality_profile_id=series.get("qualityProfileId"),
            file=MediaFile.from_arr(row, "episode"),
            series_id=_number(row, "seriesId"),
            series_title=series.get("title"),
            season_number=_number(row, "seasonNumber"),
            episode_number=_number(row, "episodeNumber"),
            absolute_episode_number=row.get("absoluteEpisodeNumber"),
            title=row.get("title"),
            air_date_utc=air_time,
            monitored=monitored,
            series_monitored=series_monitored,
            has_file=has_file,
            last_search_time=utc_time(row.get("lastSearchTime")),
            state=state,
        )


class SeasonSummary(BaseModel):
    season_number: int
    monitored: StrictBool | None
    total: int
    present: int
    missing: int
    unaired: int
    unmonitored: int
    unknown: int


class SeriesDetails(BaseModel):
    series: Series
    seasons: list[SeasonSummary]
    episodes: Page[Episode]


def _normalize(title: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", title.casefold()) if c.isalnum())


def parse_query(query: str, service: Scope) -> tuple[Scope, str | int]:
    """Route explicit external IDs to the one service that can look them up locally."""
    query = query.strip()
    match = re.fullmatch(r"(tmdb|tvdb):\s*(.*)", query, re.IGNORECASE)
    if match:
        target = "radarr" if match[1].lower() == "tmdb" else "sonarr"
        if service not in ("all", target):
            raise ValueError(f"Use {target} for {match[1].upper()} IDs.")
        if not re.fullmatch(r"[0-9]{1,10}", match[2]) or not 0 < int(match[2]) <= 2_147_483_647:
            raise ValueError("Expected a positive ID, for example tmdb:603 or tvdb:78804.")
        return target, int(match[2])

    term = _normalize(query)
    if not term:
        raise ValueError("Enter a title, tmdb:<id>, or tvdb:<id>.")
    return service, term


def _titles(row: Record) -> set[str]:
    titles = [row.get("title"), row.get("originalTitle")]
    for key in ("alternateTitles", "translations"):
        titles.extend(item.get("title") for item in records(row.get(key) or []))
    return {_normalize(title) for title in titles if isinstance(title, str)}


async def search(
    api: MediaServerAPI,
    service: Service,
    term: str | int,
    year: int | None,
    page: int,
    page_size: int,
) -> Page[Movie | Series]:
    path, id_key = ("movie", "tmdbId") if service == "radarr" else ("series", "tvdbId")
    params = {id_key: term} if isinstance(term, int) else {}
    matches = SortedPage[Movie | Series](page, page_size)
    async with aclosing(api.collection(service, path, **params)) as stream:
        async for row in stream:
            if year is not None and row.get("year") != year:
                continue
            if isinstance(term, int):
                # Older servers may ignore filters. Never return a different title for an ID.
                if row.get(id_key) != term:
                    continue
                exact = True
            else:
                titles = _titles(row)
                if not any(term in title for title in titles):
                    continue
                exact = term in titles
            item = Movie.from_arr(row) if service == "radarr" else Series.from_arr(row)
            matches.add((not exact, item.title.casefold(), item.year or 0, row["id"]), item)

    return matches.result()


async def get_series(api: MediaServerAPI, series_id: int) -> Record:
    row = await api.get_object("sonarr", f"series/{series_id}")
    if row.get("id") != series_id:
        raise ArrError("Sonarr returned a different series.")
    return row


type Media = Movie | Series | Episode


async def get_movie(api: MediaServerAPI, movie_id: int) -> Movie:
    movie = Movie.from_arr(await api.get_object("radarr", f"movie/{movie_id}"))
    if movie.movie_id != movie_id:
        raise ArrError("Radarr returned a different movie.")
    return movie


async def get_episode(api: MediaServerAPI, episode_id: int) -> Episode:
    row = await api.get_object("sonarr", f"episode/{episode_id}")
    episode = Episode.from_arr(row, datetime.now(UTC))
    if episode.episode_id != episode_id:
        raise ArrError("Sonarr returned a different episode.")
    return episode


@dataclass(frozen=True)
class MediaRef:
    """A local identifier with its namespace. The same number can mean different items."""

    kind: Literal["movie", "series", "episode"]
    id: int

    def __post_init__(self) -> None:
        if type(self.id) is not int or not 0 < self.id <= 2_147_483_647:
            raise ValueError("Expected a positive integer Arr ID.")

    @classmethod
    def select(
        cls, movie_id: int | None, series_id: int | None, episode_id: int | None
    ) -> "MediaRef":
        if sum(i is not None for i in (movie_id, series_id, episode_id)) != 1:
            raise ValueError("Specify exactly one movie_id, series_id, or episode_id.")
        if movie_id is not None:
            return cls("movie", movie_id)
        if series_id is not None:
            return cls("series", series_id)
        assert episode_id is not None
        return cls("episode", episode_id)

    @property
    def service(self) -> Service:
        return "radarr" if self.kind == "movie" else "sonarr"

    async def read(self, api: MediaServerAPI) -> Media:
        if self.kind == "movie":
            return await get_movie(api, self.id)
        if self.kind == "series":
            return Series.from_arr(await get_series(api, self.id))
        return await get_episode(api, self.id)


async def series_episodes(
    api: MediaServerAPI, series: Record, season_number: int | None, now: datetime
) -> AsyncGenerator[Episode, None]:
    params = {"seriesId": series["id"], "includeEpisodeFile": True}
    if season_number is not None:
        params["seasonNumber"] = season_number
    async with aclosing(api.collection("sonarr", "episode", **params)) as stream:
        async for raw in stream:
            episode = Episode.from_arr(raw, now, series)
            if season_number is None or episode.season_number == season_number:
                yield episode


async def series_details(
    api: MediaServerAPI,
    series_id: int,
    season_number: int | None,
    missing_only: bool,
    page: int,
    page_size: int,
) -> SeriesDetails:
    row = await get_series(api, series_id)
    series = Series.from_arr(row)
    counts: dict[int, Counter[str]] = defaultdict(Counter)
    episodes = SortedPage[Episode](page, page_size)
    async with aclosing(series_episodes(api, row, season_number, datetime.now(UTC))) as stream:
        async for episode in stream:
            counts[episode.season_number][episode.state] += 1
            if not missing_only or episode.state == "missing":
                episodes.add(
                    (episode.season_number, episode.episode_number, episode.episode_id), episode
                )

    summaries = season_summaries(
        row, counts, {season_number} if season_number is not None else None
    )
    return SeriesDetails(
        series=series,
        seasons=summaries,
        episodes=episodes.result(),
    )


def season_summaries(
    row: Record,
    counts: dict[int, Counter[str]],
    requested: Container[int] | None,
) -> list[SeasonSummary]:
    monitoring = {}
    for season in records(row.get("seasons") or []):
        number = _number(season, "seasonNumber")
        if requested is None or number in requested:
            monitoring[number] = season.get("monitored")
    return [
        SeasonSummary(
            season_number=number,
            monitored=monitoring.get(number),
            total=counts[number].total(),
            present=counts[number]["present"],
            missing=counts[number]["missing"],
            unaired=counts[number]["unaired"],
            unmonitored=counts[number]["unmonitored"],
            unknown=counts[number]["unknown"],
        )
        for number in sorted(monitoring.keys() | counts.keys())
    ]
