"""Search Jellyfin and cross-check an Arr item without requesting streams or user history."""

import asyncio
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from arr_assistant_mcp.client import ArrError, MediaServerAPI, Record, records
from arr_assistant_mcp.library import Episode, Media, Movie, Series, get_series
from arr_assistant_mcp.models import Page

JellyfinType = Literal["all", "movie", "series", "episode"]
CANDIDATE_LIMIT = 100
OPTIONAL_TIMEOUT_SECONDS = 8


def _provider_id(providers: Record, key: str) -> int | None:
    for name, value in providers.items():
        if name.casefold() == key:
            text = str(value)
            if 1 <= len(text) <= 10 and text.isascii() and text.isdigit():
                return int(text) or None
    return None


class JellyfinItem(BaseModel):
    item_id: str
    title: str
    media_type: Literal["Movie", "Series", "Episode"]
    year: int | None
    tmdb_id: int | None
    tvdb_id: int | None
    series_id: str | None
    series_title: str | None
    season_number: int | None
    episode_number: int | None
    episode_number_end: int | None
    location_type: str | None
    placeholder: bool

    @classmethod
    def from_jellyfin(cls, row: Record) -> "JellyfinItem":
        providers = row.get("ProviderIds") or {}
        if not isinstance(providers, dict) or not all(row.get(k) for k in ("Id", "Type", "Name")):
            raise ArrError("Invalid Jellyfin library item.")
        return cls(
            item_id=row["Id"],
            title=row["Name"],
            media_type=row["Type"],
            year=row.get("ProductionYear"),
            tmdb_id=_provider_id(providers, "tmdb"),
            tvdb_id=_provider_id(providers, "tvdb"),
            series_id=row.get("SeriesId"),
            series_title=row.get("SeriesName"),
            season_number=row.get("ParentIndexNumber"),
            episode_number=row.get("IndexNumber"),
            episode_number_end=row.get("IndexNumberEnd"),
            location_type=row.get("LocationType"),
            placeholder=row.get("LocationType") == "Virtual"
            or any(row.get(k) is True for k in ("IsPlaceHolder", "IsMissing", "IsVirtualItem")),
        )


async def _items(
    api: MediaServerAPI, types: str, page: int, page_size: int, **params: Any
) -> Page[JellyfinItem]:
    start = (page - 1) * page_size
    data = await api.jellyfin_items(
        includeItemTypes=types,
        recursive=True,
        fields="ProviderIds",
        enableImages=False,
        enableUserData=False,
        enableTotalRecordCount=True,
        collapseBoxSetItems=False,
        startIndex=start,
        limit=page_size,
        sortBy="SortName",
        sortOrder="Ascending",
        **params,
    )
    rows = records(data.get("Items"), source="Jellyfin")
    total = data.get("TotalRecordCount")
    if (
        type(total) is not int
        or total < 0
        or data.get("StartIndex", start) != start
        or len(rows) > min(page_size, max(0, total - start))
    ):
        raise ArrError("Invalid Jellyfin pagination.")
    try:
        items = [JellyfinItem.from_jellyfin(row) for row in rows]
    except ValidationError:
        raise ArrError("Invalid Jellyfin library item.") from None
    if any(item.media_type not in types.split(",") for item in items):
        raise ArrError("Jellyfin returned an unexpected type of media.")
    return Page[JellyfinItem](
        items=items, total=total, page=page, page_size=page_size, has_more=start + page_size < total
    )


async def search(
    api: MediaServerAPI,
    query: str,
    media_type: JellyfinType,
    year: int | None,
    page: int,
    page_size: int,
) -> Page[JellyfinItem]:
    if not query.strip():
        raise ValueError("Enter a Jellyfin title.")
    types = "Movie,Series,Episode" if media_type == "all" else media_type.capitalize()
    return await _items(
        api, types, page, page_size, searchTerm=query.strip(), **({"years": year} if year else {})
    )


async def status(api: MediaServerAPI) -> Record:
    config = api.config
    report = {
        "jellyfin_api_key_set": bool(config.jellyfin_api_key),
        "jellyfin_user_scoped": bool(config.jellyfin_user_id),
    }
    if not config.jellyfin_enabled:
        return {**report, "jellyfin_connectivity": "not_configured"}
    try:
        async with asyncio.timeout(OPTIONAL_TIMEOUT_SECONDS):
            await _items(api, "Movie,Series", 1, 1)
        return {**report, "jellyfin_connectivity": "connected"}
    except TimeoutError:
        return {**report, "jellyfin_connectivity": "error", "jellyfin_error": "Jellyfin timed out."}
    except ArrError as exc:
        return {**report, "jellyfin_connectivity": "error", "jellyfin_error": str(exc)}


class JellyfinCheck(BaseModel):
    state: Literal["indexed", "placeholder", "no_match", "unverified", "ambiguous"]
    message: str
    arr_has_file: bool | None
    matched_by: Literal["tmdb", "tvdb", "series_tvdb_and_number"] | None = None
    item: JellyfinItem | None = None
    truncated: bool = False


async def _parent_matches(
    api: MediaServerAPI, media: Media
) -> tuple[list[JellyfinItem], bool, bool]:
    """Jellyfin's Items endpoint filters by title or year. Verify IDs locally."""
    if isinstance(media, Episode) and not (media.series_title and media.series_tvdb_id):
        media = Series.from_arr(await get_series(api, media.series_id))
    if isinstance(media, Movie):
        kind, provider, expected = "Movie", "tmdb_id", media.tmdb_id
        title, year = media.title, media.year
    elif isinstance(media, Series):
        kind, provider, expected = "Series", "tvdb_id", media.tvdb_id
        title, year = media.title, media.year
    else:
        kind, provider, expected = "Series", "tvdb_id", media.series_tvdb_id
        title, year = media.series_title, media.series_year
    if not expected or not title:
        return [], True, False

    candidates = await _items(api, kind, 1, CANDIDATE_LIMIT, searchTerm=title)
    matches = [item for item in candidates.items if getattr(item, provider) == expected]
    uncertain = any(getattr(item, provider) is None for item in candidates.items)
    truncated = candidates.has_more
    if not matches and year:
        # The same work may be listed under a translated or alternative title.
        by_year = await _items(api, kind, 1, CANDIDATE_LIMIT, years=year)
        matches = [item for item in by_year.items if getattr(item, provider) == expected]
        truncated |= by_year.has_more
    return matches, uncertain, truncated


async def _episode_matches(
    api: MediaServerAPI, series: JellyfinItem, episode: Episode
) -> tuple[list[JellyfinItem], bool, bool]:
    args = {"parentId": series.item_id, "parentIndexNumber": episode.season_number}
    season = await _items(api, "Episode", 1, CANDIDATE_LIMIT, **args)
    candidates = season.items
    if season.has_more:
        exact = await _items(
            api, "Episode", 1, CANDIDATE_LIMIT, **args, indexNumber=episode.episode_number
        )
        candidates = list({i.item_id: i for i in [*candidates, *exact.items]}.values())

    verified = []
    numbered = []
    conflict = incomplete = False
    for item in candidates:
        if not item.series_id or item.season_number is None:
            incomplete = True
            continue
        if item.series_id != series.item_id or item.season_number != episode.season_number:
            continue
        if episode.tvdb_id and item.tvdb_id == episode.tvdb_id:
            verified.append(item)
            continue
        first = item.episode_number
        last = item.episode_number_end if item.episode_number_end is not None else first
        if first is None or last is None or last < first:
            incomplete = True
            continue
        if first <= episode.episode_number <= last:
            if episode.tvdb_id and item.tvdb_id:
                conflict = True
            else:
                numbered.append(item)
    # A conflicting ID is stronger evidence than a second row without an ID.
    return verified or ([] if conflict else numbered), conflict or incomplete, season.has_more


async def check(api: MediaServerAPI, media: Media) -> JellyfinCheck:
    """Use exact provider IDs, never title similarity, as evidence for a library match."""
    result = JellyfinCheck(
        state="no_match",
        message="No matching item found in the Jellyfin results checked.",
        arr_has_file=media.has_file if not isinstance(media, Series) else None,
    )
    matches, uncertain, result.truncated = await _parent_matches(api, media)
    method: Literal["tmdb", "tvdb", "series_tvdb_and_number"] = (
        "tmdb" if isinstance(media, Movie) else "tvdb"
    )
    if len(matches) == 1 and isinstance(media, Episode):
        matches, uncertain, truncated = await _episode_matches(api, matches[0], media)
        result.truncated |= truncated
        if matches and not (media.tvdb_id and media.tvdb_id == matches[0].tvdb_id):
            method = "series_tvdb_and_number"
    if not matches:
        if uncertain or result.truncated:
            result.state = "unverified"
            result.message = "Metadata or limited results prevented a reliable Jellyfin match."
        return result
    if len(matches) > 1:
        result.state = "ambiguous"
        result.message = "Multiple matching Jellyfin records. Check the library for duplicates."
        return result
    item = matches[0]
    result.item = item
    result.matched_by = method
    if item.placeholder:
        result.state = "placeholder"
        result.message = "Jellyfin lists a virtual or missing item."
    else:
        result.state = "indexed"
        result.message = "Jellyfin lists this item. Playback was not tested."
    return result
