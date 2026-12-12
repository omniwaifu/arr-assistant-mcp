"""Explainable, viewer-scoped picks from Jellyfin's existing library."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError

from arr_assistant_mcp.client import ArrError, MediaServerAPI, Record, records
from arr_assistant_mcp.jellyfin import JellyfinItem

MediaType = Literal["all", "movie", "series"]
Genres = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=64)]], Field(min_length=1, max_length=8)
]
MAX_PAGES = 4
PAGE_SIZE = 100


class Pick(BaseModel):
    item: JellyfinItem
    genres: list[str]
    matching_genres: list[str]
    minutes: int | None
    community_rating: float | None
    why: str


class Recommendations(BaseModel):
    seed: JellyfinItem | None
    preferred_genres: list[str]
    unplayed_only: bool
    scanned: int
    truncated: bool
    picks: list[Pick]


def _genres(values: object) -> dict[str, str]:
    if not isinstance(values, list):
        raise ArrError("Unexpected Jellyfin genre list.")
    result = {}
    for g in values:
        if isinstance(g, str) and g.strip() and len(g) <= 64 and "|" not in g:
            result[g.strip().casefold()] = g.strip()
    return result


def _item(row: Record) -> JellyfinItem:
    try:
        return JellyfinItem.from_jellyfin(row)
    except ValidationError:
        raise ArrError("Invalid recommendation data from Jellyfin.") from None


def _metadata(row: Record) -> tuple[int | None, float | None]:
    ticks = row.get("RunTimeTicks")
    minutes = (
        (ticks + 599_999_999) // 600_000_000 if type(ticks) is int and 0 < ticks < 2**63 else None
    )
    rating = row.get("CommunityRating")
    if isinstance(rating, (int, float)) and not isinstance(rating, bool) and 0 <= rating <= 10:
        return minutes, float(rating)
    return minutes, None


def _identity(item: JellyfinItem) -> tuple[str, int | str]:
    provider = item.tmdb_id if item.media_type == "Movie" else item.tvdb_id
    return item.media_type, provider or item.item_id


async def recommend(
    api: MediaServerAPI,
    genres: Genres | None,
    like_item_id: str | None,
    media_type: MediaType,
    max_minutes: int | None,
    unplayed_only: bool,
    limit: int,
) -> Recommendations:
    if unplayed_only and not api.config.jellyfin_user_id:
        raise ValueError("Set JELLYFIN_USER_ID to select unplayed titles for one viewer.")
    preferred = _genres(genres or [])
    if genres and any(not g.strip() or "|" in g for g in genres):
        raise ValueError("Use a list of individual, non-empty genre names.")
    seed = None
    seed_genres: dict[str, str] = {}
    options = {
        "fields": "ProviderIds,Genres",
        "enableImages": False,
        "recursive": True,
        "collapseBoxSetItems": False,
        "enableTotalRecordCount": True,
    }
    if like_item_id is not None:
        try:
            seed_id = UUID(like_item_id)
            if not seed_id.int:
                raise ValueError
            ident = seed_id.hex
        except ValueError:
            raise ValueError("Use a Jellyfin item UUID from search_jellyfin.") from None
        data = await api.jellyfin_items(
            **options, ids=ident, includeItemTypes="Movie,Series", enableUserData=False, limit=1
        )
        rows = records(data.get("Items"), source="Jellyfin")
        if len(rows) != 1 or data.get("TotalRecordCount") != 1:
            raise ArrError("No unique seed title in the configured Jellyfin scope.")
        seed = _item(rows[0])
        if (
            seed.item_id.replace("-", "").lower() != ident
            or seed.media_type == "Episode"
            or seed.placeholder
        ):
            raise ArrError("Jellyfin did not return the selected movie or series.")
        seed_genres = dict(list(_genres(rows[0].get("Genres") or []).items())[:8])
    query = seed_genres | preferred
    if not query:
        raise ValueError("Supply favorite genres or a Jellyfin title with genre metadata.")
    kind = "Movie,Series" if media_type == "all" else media_type.capitalize()
    report = Recommendations(
        seed=seed,
        preferred_genres=list(query.values()),
        unplayed_only=unplayed_only,
        scanned=0,
        truncated=False,
        picks=[],
    )
    best: dict[tuple[str, int | str], tuple[tuple[int, int, float, str, str], Pick]] = {}
    seen = set()
    for page in range(MAX_PAGES):
        start = page * PAGE_SIZE
        data = await api.jellyfin_items(
            **options,
            includeItemTypes=kind,
            genres="|".join((preferred or seed_genres).values()),
            startIndex=start,
            limit=PAGE_SIZE,
            sortBy="CommunityRating,SortName",
            sortOrder="Descending",
            enableUserData=unplayed_only,
            **({"isPlayed": False} if unplayed_only else {}),
        )
        rows = records(data.get("Items"), source="Jellyfin")
        total = data.get("TotalRecordCount")
        if (
            type(total) is not int
            or total < 0
            or data.get("StartIndex", start) != start
            or len(rows) > min(PAGE_SIZE, max(0, total - start))
        ):
            raise ArrError("Invalid Jellyfin recommendation pagination.")
        for row in rows:
            item = _item(row)
            if item.item_id in seen:
                report.truncated = True
                continue
            seen.add(item.item_id)
            report.scanned += 1
            identity = _identity(item)
            if (
                (seed and item.item_id == seed.item_id)
                or item.placeholder
                or item.media_type not in kind.split(",")
                or (seed and identity == _identity(seed))
            ):
                continue
            if unplayed_only:
                user_data = row.get("UserData")
                if not isinstance(user_data, dict) or user_data.get("Played") is not False:
                    continue
            minutes, rating = _metadata(row)
            if max_minutes is not None and (minutes is None or minutes > max_minutes):
                continue
            labels = _genres(row.get("Genres") or [])
            shared = [labels[g] for g in query if g in labels]
            direct = len(preferred.keys() & labels.keys())
            similar = len(seed_genres.keys() & labels.keys())
            if not shared or (preferred and not direct):
                continue
            why = "Matches " + ", ".join(shared) + "."
            if similar and seed:
                why += (
                    f" Shares {similar} {'genre' if similar == 1 else 'genres'} with {seed.title}."
                )
            pick = Pick(
                item=item,
                genres=list(labels.values())[:16],
                matching_genres=shared,
                minutes=minutes,
                community_rating=rating,
                why=why,
            )
            rank = (-direct, -similar, -(rating or 0), item.title.casefold(), item.item_id)
            if identity not in best or rank < best[identity][0]:
                best[identity] = (rank, pick)
        if start + len(rows) >= total:
            break
        if len(rows) < PAGE_SIZE:
            report.truncated = True
            break
    else:
        report.truncated = True
    report.picks = [pick for _, pick in sorted(best.values(), key=lambda t: t[0])[:limit]]
    return report
