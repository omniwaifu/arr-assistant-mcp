"""Read-only download-client snapshots and exact, private Arr queue correlations."""

import asyncio
import math
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field, PrivateAttr

from arr_assistant_mcp.activity import QueueItem, download_key
from arr_assistant_mcp.client import ArrError, Record, message_text, records
from arr_assistant_mcp.config import ServerConfig
from arr_assistant_mcp.models import Page
from arr_assistant_mcp.remote import session

ClientName = Literal["qbittorrent", "sabnzbd"]
ClientScope = Literal["all", "qbittorrent", "sabnzbd"]
TransferState = Literal["downloading", "stalled", "failed", "paused", "checking", "queued", "other"]
CLIENTS: tuple[ClientName, ...] = ("qbittorrent", "sabnzbd")
MAX_TRANSFERS = 200
CLIENT_TIMEOUT = 12


class Transfer(BaseModel):
    _download_key: bytes | None = PrivateAttr(default=None)
    client: ClientName
    name: str | None
    category: str | None
    status: str
    state: TransferState
    progress_percent: float | None
    size_bytes: int | None
    remaining_bytes: int | None
    speed_bytes_per_second: int | None
    eta_seconds: int | None
    added_at: datetime | None
    last_activity: datetime | None


class ClientQueue(BaseModel):
    reported_total: int | None
    truncated: bool
    paused: bool | None = None
    speed_bytes_per_second: int | None = None
    transfers: Page[Transfer]


class DownloadReport(BaseModel):
    clients: dict[ClientName, ClientQueue] = Field(default_factory=dict)
    errors: dict[ClientName, str] = Field(default_factory=dict)


def _numeric(value: object, scale: float = 1) -> float | None:
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    try:
        n = float(value) * scale
    except (ValueError, OverflowError):
        return None
    return n if math.isfinite(n) and 0 <= n < 2**63 else None


def _bytes(value: object, scale: int = 1) -> int | None:
    n = _numeric(value, scale)
    return int(n) if n is not None else None


def _time(value: object) -> datetime | None:
    timestamp = _numeric(value)
    if timestamp is None or not 0 < timestamp < 253402300800:
        return None
    return datetime.fromtimestamp(timestamp, UTC)


def _percent(value: object, scale: int) -> float | None:
    n = _numeric(value, scale)
    return round(n, 2) if n is not None and n <= 100 else None


def _state(name: str) -> TransferState:
    if name in ("downloading", "forcedDL", "metaDL", "forcedMetaDL", "Downloading"):
        return "downloading"
    if name == "stalledDL":
        return "stalled"
    if name in ("error", "missingFiles", "Failed"):
        return "failed"
    if name in ("stoppedDL", "pausedDL", "Paused"):
        return "paused"
    if name in ("checkingDL", "checkingResumeData", "Checking", "Verifying", "Repairing"):
        return "checking"
    if name in ("queuedDL", "Queued", "Propagating"):
        return "queued"
    return "other"


def transfer(client: ClientName, row: Record, config: ServerConfig) -> Transfer:
    torrent = client == "qbittorrent"
    key = row.get("hash" if torrent else "nzo_id")
    status = message_text(row.get("state" if torrent else "status"), config)
    if not status or download_key(key) is None:
        raise ArrError(f"Invalid {client} queue entry.")
    eta = _bytes(row.get("eta")) if torrent else None
    result = Transfer(
        client=client,
        name=message_text(row.get("name" if torrent else "filename"), config),
        category=message_text(row.get("category" if torrent else "cat"), config),
        status=status,
        state=_state(status),
        progress_percent=_percent(row.get("progress"), 100)
        if torrent
        else _percent(row.get("percentage"), 1),
        size_bytes=_bytes(row.get("size")) if torrent else _bytes(row.get("mb"), 2**20),
        remaining_bytes=_bytes(row.get("amount_left"))
        if torrent
        else _bytes(row.get("mbleft"), 2**20),
        speed_bytes_per_second=_bytes(row.get("dlspeed")) if torrent else None,
        eta_seconds=eta if eta is not None and eta < 8640000 else None,
        added_at=_time(row.get("added_on" if torrent else "time_added")),
        last_activity=_time(row.get("last_activity")) if torrent else None,
    )
    result._download_key = download_key(key)
    return result


async def _fetch(config: ServerConfig, client: ClientName, page: int, size: int) -> ClientQueue:
    limit = MAX_TRANSFERS + 1
    paused = speed = total = None
    if client == "qbittorrent":
        async with session("qBittorrent", config.qbittorrent) as remote:
            data = await remote.get(
                "/api/v2/torrents/info",
                filter="incomplete",
                limit=limit,
                sort="added_on",
                reverse="true",
            )
            rows = records(data, source="qBittorrent")
            if len(rows) < limit:
                total = len(rows)
    else:
        async with session("SABnzbd", config.sabnzbd) as remote:
            queue = await remote.sab_queue(config.sabnzbd.secret, limit)
            rows = records(queue.get("slots"), source="SABnzbd")
            # noofslots counts matching jobs, including paused slots. SABnzbd
            # 5.1 can return noofslots_total=0 for a non-empty paused queue.
            total = queue.get("noofslots", queue.get("noofslots_total"))
            if type(total) is not int or total < len(rows) or type(queue.get("paused")) is not bool:
                raise ArrError("Invalid SABnzbd queue status.")
            paused = queue["paused"]
            speed = _bytes(queue.get("kbpersec"), 1024)
    results = [transfer(client, row, config) for row in rows[:MAX_TRANSFERS]]
    end = page * size
    return ClientQueue(
        reported_total=total,
        truncated=total is None or total > len(results),
        paused=paused,
        speed_bytes_per_second=speed,
        transfers=Page[Transfer](
            page=page,
            page_size=size,
            total=len(results),
            items=results[end - size : end],
            has_more=end < len(results),
        ),
    )


async def read(
    config: ServerConfig, client: ClientScope = "all", page: int = 1, size: int = MAX_TRANSFERS
) -> DownloadReport:
    selected = [
        c for c in CLIENTS if (client == "all" and getattr(config, c).enabled) or client == c
    ]
    report = DownloadReport()
    if not selected:
        raise ArrError("Configure qBittorrent or SABnzbd to inspect download clients.")

    async def fetch(name: ClientName) -> None:
        try:
            async with asyncio.timeout(CLIENT_TIMEOUT):
                report.clients[name] = await _fetch(config, name, page, size)
        except ArrError as exc:
            report.errors[name] = str(exc)
        except TimeoutError:
            report.errors[name] = f"{name} timed out."

    await asyncio.gather(*(fetch(c) for c in selected))
    return report


def configured(config: ServerConfig) -> bool:
    return config.qbittorrent.enabled or config.sabnzbd.enabled


def match(row: QueueItem, report: DownloadReport) -> Transfer | None:
    if not row._download_key:
        return None
    matches = [
        t
        for q in report.clients.values()
        for t in q.transfers.items
        if t._download_key == row._download_key
    ]
    return matches[0] if len(matches) == 1 else None


async def optional(config: ServerConfig, include: bool) -> DownloadReport:
    if not include or not configured(config):
        return DownloadReport()
    return await read(config)


def problem(transfer: Transfer | None) -> tuple[str, str, str] | None:
    if not transfer:
        return None
    if transfer.state == "stalled":
        return (
            "stalled",
            "The client reports a stalled download.",
            "Check peer availability and the download client connection.",
        )
    if transfer.state == "failed":
        return (
            "client_error",
            "The client reports a failed transfer.",
            "Inspect the client error before attempting a retry.",
        )
    if transfer.state == "paused":
        return (
            "paused",
            "The client reports a paused transfer.",
            "Check whether the transfer was paused intentionally.",
        )
    return None
