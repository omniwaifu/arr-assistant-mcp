"""Seerr catalog and requests. Expose only the decision, title and media identifiers."""

import asyncio
import json
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from arr_assistant_mcp import management, remote
from arr_assistant_mcp.client import (
    ArrError,
    ArrRejected,
    MediaServerAPI,
    Record,
    _read_errors,
    records,
)
from arr_assistant_mcp.config import ServerConfig
from arr_assistant_mcp.confirmation import ACTION_COOLDOWN_SECONDS, PREVIEW_SECONDS, TargetKey
from arr_assistant_mcp.library import utc_time
from arr_assistant_mcp.models import Page

Kind = Literal["movie", "tv"]
Filter = Literal["all", "pending", "approved", "failed", "completed"]
Scope = Literal["all", "movie", "tv"]
Decision = Literal["approve", "decline"]
Seasons = Annotated[
    list[Annotated[int, Field(strict=True, ge=0, le=9999)]], Field(min_length=1, max_length=20)
]

STATUS = {1: "pending", 2: "approved", 3: "declined", 4: "failed", 5: "completed"}
AVAILABILITY = {
    1: "unknown",
    2: "pending",
    3: "processing",
    4: "partially_available",
    5: "available",
    6: "blocklisted",
    7: "deleted",
}


class CatalogItem(BaseModel):
    media_type: Kind
    tmdb_id: int
    title: str
    year: int | None
    availability: str
    availability_4k: str


class CatalogPage(BaseModel):
    page: int
    total_pages: int
    has_more: bool
    items: list[CatalogItem]


class Target(BaseModel):
    media_type: Kind
    tmdb_id: int
    is_4k: bool
    seasons: list[int]


class Request(BaseModel):
    request_id: int
    target: Target
    title: str | None = None
    tvdb_id: int | None
    status: str
    availability: str
    created_at: datetime | None
    updated_at: datetime | None


class RequestAction(BaseModel):
    operation: Literal["request", "approve", "decline"]
    status: Literal["preview", "submitted", "rejected", "unconfirmed"] = "preview"
    target: Target
    title: str | None
    request: Request | None = None
    message: str
    confirmation_token: str | None = None
    expires_in_seconds: int | None = None


def _number(value: object, *, minimum: int = 1) -> int:
    if type(value) is not int or not minimum <= value <= 2_147_483_647:
        raise ArrError("Invalid number from Seerr.")
    return value


def _kind(value: object) -> Kind:
    if value == "movie":
        return "movie"
    if value == "tv":
        return "tv"
    raise ArrError("Invalid Seerr media type.")


def _status(data: Record, field: str, values: dict[int, str]) -> str:
    code = _number(data.get(field))
    if code not in values:
        raise ArrError("Unknown Seerr status.")
    return values[code]


def _seasons(values: object) -> list[int]:
    numbers = [_number(s.get("seasonNumber"), minimum=0) for s in records(values, source="Seerr")]
    if len(numbers) != len(set(numbers)):
        raise ArrError("Duplicate seasons returned by Seerr.")
    return sorted(numbers)


def _catalog_item(row: Record, kind: Kind) -> CatalogItem:
    title = row.get("title" if kind == "movie" else "name")
    if not isinstance(title, str) or not title.strip():
        raise ArrError("No title in Seerr metadata.")
    date = utc_time(row.get("releaseDate" if kind == "movie" else "firstAirDate"))
    info = row.get("mediaInfo")
    data = remote.as_object(info, "Seerr") if info is not None else None
    ident = _number(row.get("id"))
    if data is not None and (
        _number(data.get("tmdbId", ident)) != ident or data.get("mediaType", kind) != kind
    ):
        raise ArrError("Seerr media identifiers disagree.")
    return CatalogItem(
        media_type=kind,
        tmdb_id=ident,
        title=title,
        year=date.year if date else None,
        availability=_status(data, "status", AVAILABILITY) if data is not None else "unknown",
        availability_4k=_status(data, "status4k", AVAILABILITY) if data is not None else "unknown",
    )


async def search(config: ServerConfig, query: str, page: int) -> CatalogPage:
    if not query.strip():
        raise ValueError("Enter a title to search for.")
    async with remote.session("Seerr", config.seerr) as server:
        data = remote.as_object(
            await server.get("/api/v1/search", query=query.strip(), page=page), "Seerr"
        )
    if _number(data.get("page")) != page:
        raise ArrError("Seerr returned a different catalog page.")
    pages = _number(data.get("totalPages"), minimum=0)
    rows = records(data.get("results"), source="Seerr")
    if len(rows) > 50:
        raise ArrError("Unexpected Seerr catalog page size.")
    items = [
        _catalog_item(row, _kind(row["mediaType"]))
        for row in rows
        if row.get("mediaType") in ("movie", "tv")
    ]
    return CatalogPage(page=page, total_pages=pages, has_more=page < pages, items=items)


def _request(row: Record, expected: int | None = None) -> Request:
    ident = _number(row.get("id"))
    if expected is not None and ident != expected:
        raise ArrError("Seerr returned a different request.")
    media = remote.as_object(row.get("media"), "Seerr")
    kind = _kind(row.get("type"))
    tier = row.get("is4k")
    if type(tier) is not bool or media.get("mediaType", kind) != kind:
        raise ArrError("Invalid Seerr request target.")
    seasons = _seasons(row.get("seasons", []))
    if (kind == "tv") != bool(seasons) or row.get("seasonCount", len(seasons)) != len(seasons):
        raise ArrError("Incomplete seasons in Seerr request.")
    tvdb = media.get("tvdbId")
    return Request(
        request_id=ident,
        target=Target(
            media_type=kind, tmdb_id=_number(media.get("tmdbId")), is_4k=tier, seasons=seasons
        ),
        tvdb_id=_number(tvdb) if tvdb is not None else None,
        status=_status(row, "status", STATUS),
        availability=_status(media, "status4k" if tier else "status", AVAILABILITY),
        created_at=utc_time(row.get("createdAt")),
        updated_at=utc_time(row.get("updatedAt")),
    )


async def _lookup(server: remote.Remote, target: Target) -> tuple[CatalogItem, Record]:
    row = remote.as_object(
        await server.get(f"/api/v1/{target.media_type}/{target.tmdb_id}"), "Seerr"
    )
    item = _catalog_item(row, target.media_type)
    if item.tmdb_id != target.tmdb_id:
        raise ArrError("Seerr returned a different title.")
    return item, row


async def _title(server: remote.Remote, request: Request) -> None:
    try:
        async with asyncio.timeout(4):
            item, _ = await _lookup(server, request.target)
            request.title = item.title
    except (ArrError, TimeoutError):
        # The Seerr queue remains useful when its external catalog is offline.
        request.title = None


async def listing(
    config: ServerConfig,
    status: Filter,
    media_type: Scope,
    page: int,
    page_size: int,
    include_titles: bool = False,
) -> Page[Request]:
    if include_titles and page_size > 10:
        raise ValueError("Use page_size up to 10 when including Seerr catalog titles.")
    skip = (page - 1) * page_size
    async with remote.session("Seerr", config.seerr) as server:
        data = remote.as_object(
            await server.get(
                "/api/v1/request",
                take=page_size,
                skip=skip,
                filter=status,
                mediaType=media_type,
                sort="added",
                sortDirection="desc",
            ),
            "Seerr",
        )
        info = remote.as_object(data.get("pageInfo"), "Seerr")
        total = _number(info.get("results"), minimum=0)
        items = [_request(r) for r in records(data.get("results"), source="Seerr")]
        if (
            _number(info.get("page")) != page
            or _number(info.get("pageSize")) != page_size
            or len(items) != min(page_size, max(0, total - skip))
            or any(
                (status != "all" and item.status != status)
                or (media_type != "all" and item.target.media_type != media_type)
                for item in items
            )
        ):
            raise ArrError("Seerr returned an inconsistent request page.")
        if include_titles:
            await asyncio.gather(*(_title(server, item) for item in items))
        return Page(
            page=page,
            page_size=page_size,
            total=total,
            has_more=skip + len(items) < total,
            items=items,
        )


async def _detail(server: remote.Remote, ident: int) -> tuple[Request, Record]:
    row = remote.as_object(await server.get(f"/api/v1/request/{ident}"), "Seerr")
    return _request(row, ident), row


async def get(config: ServerConfig, ident: int, include_title: bool) -> Request:
    async with remote.session("Seerr", config.seerr) as server:
        item, _ = await _detail(server, ident)
        if include_title:
            await _title(server, item)
        return item


def _check_coverage(item: CatalogItem, row: Record, target: Target) -> None:
    state = item.availability_4k if target.is_4k else item.availability
    if state in ("available", "blocklisted") or (
        target.media_type == "movie" and state not in ("unknown", "deleted")
    ):
        raise ArrError("This title is already covered or blocked at the requested tier.")
    if target.media_type == "tv" and not set(target.seasons) <= set(_seasons(row.get("seasons"))):
        raise ArrError("Choose only seasons listed in the Seerr catalog.")
    info = row.get("mediaInfo")
    if info is None:
        return
    for req in records(info.get("requests"), source="Seerr"):
        if type(req.get("is4k")) is not bool:
            raise ArrError("Cannot verify the quality tier for an existing request.")
        if req["is4k"] != target.is_4k or _status(req, "status", STATUS) in (
            "declined",
            "completed",
        ):
            continue
        if target.media_type == "movie" or set(target.seasons).intersection(
            _seasons(req.get("seasons"))
        ):
            raise ArrError("An existing Seerr request covers this selection.")
    if target.media_type == "tv":
        for season in records(info.get("seasons"), source="Seerr"):
            if _number(season.get("seasonNumber"), minimum=0) in target.seasons and _status(
                season, "status4k" if target.is_4k else "status", AVAILABILITY
            ) not in ("unknown", "deleted"):
                raise ArrError("One or more seasons are already covered at this tier.")


async def _post(server: remote.Remote, action: RequestAction) -> Request:
    """Build the only allowed Seerr writes, and check the response against the preview."""
    path = "/api/v1/request"
    body: Record = {}
    expected = None
    target = action.target
    if action.operation == "request":
        body = {"mediaType": target.media_type, "mediaId": target.tmdb_id, "is4k": target.is_4k}
        if target.media_type == "tv":
            body["seasons"] = target.seasons
    else:
        assert action.request is not None
        expected = action.request.request_id
        path += f"/{expected}/{action.operation}"
    with _read_errors("Seerr"):
        async with server.client.stream(
            "POST", server.url + path, json=body, follow_redirects=False
        ) as response:
            if response.is_client_error and response.status_code != 408:
                raise ArrRejected(f"Seerr rejected the action (HTTP {response.status_code}).")
            response.raise_for_status()
            data = await MediaServerAPI._read_bounded_response(response, "Seerr")
        receipt = _request(remote.as_object(json.loads(data), "Seerr"), expected)
    allowed = {
        "request": ("pending", "approved", "completed", "failed"),
        "approve": ("approved", "completed", "failed"),
        "decline": ("declined",),
    }
    if receipt.target != target or receipt.status not in allowed[action.operation]:
        raise ArrError("Seerr returned a different receipt.")
    receipt.title = action.title
    return receipt


async def _authorize(
    api: MediaServerAPI,
    server: remote.Remote,
    action: RequestAction,
    key: TargetKey,
    token: str | None,
    evidence: Record,
) -> RequestAction:
    gate = api.config.confirmations
    if gate.recently_sent(key):
        raise ValueError(
            f"Recent Seerr action. Check requests before retrying after {ACTION_COOLDOWN_SECONDS}s."
        )
    # Include private routing settings in the digest only, never in a tool result.
    fingerprint = sha256(
        action.model_dump_json().encode() + json.dumps(evidence, sort_keys=True).encode()
    ).digest()
    if token is None:
        action.confirmation_token = gate.issue(fingerprint)
        action.expires_in_seconds = PREVIEW_SECONDS
        return action
    gate.consume(token, fingerprint)
    management.require_writable(api)
    gate.mark_sent(key)
    try:
        action.request = await _post(server, action)
    except ArrRejected as exc:
        gate.clear_rejected(key)
        action.status = "rejected"
        action.message = str(exc)
    except ArrError:
        action.status = "unconfirmed"
        action.message = "Seerr may have applied this action. Check requests before retrying."
    else:
        action.status = "submitted"
        action.message = f"Seerr request {action.request.request_id} is {action.request.status}."
    return action


async def create(
    api: MediaServerAPI,
    kind: Kind,
    tmdb_id: int,
    seasons: Seasons | None,
    is_4k: bool,
    token: str | None,
) -> RequestAction:
    management.require_writable(api)
    if kind == "movie" and seasons is not None:
        raise ValueError("Omit seasons for movies.")
    if kind == "tv" and (not seasons or len(seasons) != len(set(seasons))):
        raise ValueError("Choose distinct TV seasons explicitly.")
    target = Target(media_type=kind, tmdb_id=tmdb_id, seasons=sorted(seasons or []), is_4k=is_4k)
    key = (f"seerr_{kind}", tmdb_id)
    with api.config.confirmations.reserve(key, token):
        async with remote.session("Seerr", api.config.seerr) as server:
            item, row = await _lookup(server, target)
            _check_coverage(item, row, target)
            action = RequestAction(
                operation="request",
                target=target,
                title=item.title,
                message="Seerr may automatically approve this request and start downloading.",
            )
            return await _authorize(api, server, action, key, token, item.model_dump())


async def review(
    api: MediaServerAPI,
    ident: int,
    decision: Decision,
    token: str | None,
) -> RequestAction:
    management.require_writable(api)
    key = ("seerr_review", ident)
    with api.config.confirmations.reserve(key, token):
        async with remote.session("Seerr", api.config.seerr) as server:
            request, row = await _detail(server, ident)
            if request.status != "pending" or request.updated_at is None:
                raise ArrError("Only a dated, pending Seerr request can be reviewed.")
            await _title(server, request)
            if token is not None:
                latest, row = await _detail(server, ident)
                latest.title = request.title
                if latest != request:
                    raise ArrError("Seerr request changed during review. Preview it again.")
            action = RequestAction(
                operation=decision,
                target=request.target,
                title=request.title,
                request=request,
                message=(
                    "Approval can start downloading the requested media."
                    if decision == "approve"
                    else "Declining closes this pending request."
                ),
            )
            evidence = {
                k: row.get(k)
                for k in (
                    "serverId",
                    "profileId",
                    "rootFolder",
                    "languageProfileId",
                    "tags",
                    "seasons",
                )
            }
            return await _authorize(api, server, action, key, token, evidence)
