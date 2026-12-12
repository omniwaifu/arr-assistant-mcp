"""Structured MCP responses and shared paging inputs."""

from operator import itemgetter
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from arr_assistant_mcp.config import Service

PageNumber = Annotated[int, Field(ge=1, le=1_000_000)]
PageSize = Annotated[int, Field(ge=1, le=50)]
# Python bool is an int subclass. Coercing true to ID 1 could select the wrong item.
ArrId = Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]


class ServiceResults[Radarr, Sonarr](BaseModel):
    """A failed or unconfigured service never hides the other service's results."""

    radarr: Radarr | None = None
    sonarr: Sonarr | None = None
    errors: dict[Service, str] = Field(default_factory=dict)


class Page[T](BaseModel):
    page: int
    page_size: int
    total: int
    has_more: bool
    items: list[T]


class SortedPage[T]:
    """Count a stream and retain only its best page * page_size items plus a small batch."""

    def __init__(self, page: int, page_size: int):
        self.page = page
        self.page_size = page_size
        self._end = page * page_size
        self._total = 0
        self._rows: list[tuple[tuple[Any, ...], T]] = []

    def add(self, key: tuple[Any, ...], item: T) -> None:
        self._total += 1
        self._rows.append((key, item))
        # Batch stable sorts avoid quadratic inserts on late pages. Discarded items
        # can never move back into the requested page as the stream grows.
        if len(self._rows) >= self._end + max(self._end, 128):
            self._trim()

    def _trim(self) -> None:
        self._rows.sort(key=itemgetter(0))
        del self._rows[self._end :]

    def result(self) -> Page[T]:
        self._trim()
        start = self._end - self.page_size
        return Page(
            page=self.page,
            page_size=self.page_size,
            total=self._total,
            has_more=self._end < self._total,
            items=[item for _, item in self._rows[start:]],
        )


class MediaSearchResult(BaseModel):
    title: str
    year: int | None = None
    overview: str
    tmdb_id: int | None = None
    tvdb_id: int | None = None
    poster_path: str | None = None
    media_type: str  # "movie" or "tv"


class AddPlan(BaseModel):
    service: Service
    title: str
    year: int | None
    tmdb_id: ArrId | None
    tvdb_id: ArrId | None
    quality_profile_id: ArrId
    profile_name: str
    root_folder: str


class AddMediaResponse(BaseModel):
    success: bool
    message: str
    media_id: int | None = None
    status: Literal["preview", "blocked", "added", "rejected", "unconfirmed"] | None = None
    selection: AddPlan | None = None
    confirmation_token: str | None = None
    expires_in_seconds: int | None = None


class ShowSearchResponse(BaseModel):
    results: list[MediaSearchResult]
    auto_add_requested: bool
    auto_add_result: AddMediaResponse | None = None
