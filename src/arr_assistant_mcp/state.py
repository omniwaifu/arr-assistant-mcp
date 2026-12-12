"""Optional, bounded SQLite storage. Only record_snapshot may open it for writing."""

import json
import os
import sqlite3
import stat
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from arr_assistant_mcp.activity import QueueItem
from arr_assistant_mcp.client import ArrError
from arr_assistant_mcp.config import ServerConfig, Service

RETENTION_DAYS = 90
MAX_MOUNTS = 64
DATABASE = "arr-assistant.sqlite3"
SCHEMA_VERSION = 1
APPLICATION_ID = 0x41525241  # ARRA
SCHEMA = (
    """CREATE TABLE samples (
        scope BLOB NOT NULL, hour INTEGER NOT NULL, observed INTEGER NOT NULL,
        counts TEXT NOT NULL, capacities TEXT NOT NULL,
        PRIMARY KEY (scope, hour)
    ) WITHOUT ROWID""",
    """CREATE TABLE transfers (
        scope BLOB NOT NULL, identity BLOB NOT NULL, remaining INTEGER NOT NULL,
        since INTEGER NOT NULL, observed INTEGER NOT NULL,
        PRIMARY KEY (scope, identity)
    ) WITHOUT ROWID""",
)


class Counts(BaseModel):
    queue: int | None = Field(ge=0)
    missing: int | None = Field(ge=0)
    upgrades: int | None = Field(ge=0)
    failures_24h: int | None = Field(ge=0)
    incomplete: bool


@dataclass(frozen=True)
class Sample:
    observed: int
    counts: Counts
    # Digest of the mount path to (total, free) bytes. No raw paths.
    capacities: dict[str, tuple[int, int]]


@dataclass(frozen=True)
class Transfer:
    remaining: int
    since: int
    observed: int


def location(config: ServerConfig) -> Path:
    if config.state_dir is None:
        raise ArrError("Set ARR_MCP_STATE_DIR to enable local history, then record a snapshot.")
    return config.state_dir / DATABASE


def _scope(config: ServerConfig, service: Service) -> bytes:
    if not config.api_key(service):
        raise ArrError(f"{service.capitalize()} API key not configured.")
    return sha256(f"{service}|{config.base_url(service)}".encode()).digest()


def mount(path: str) -> str:
    return sha256(path.encode()).hexdigest()


def transfer_key(row: QueueItem) -> bytes | None:
    if (
        not row._download_key
        or not row.size_bytes
        or row.remaining_bytes is None
        or not 0 < row.remaining_bytes <= row.size_bytes
    ):
        return None
    # A changed size or a re-add with a new timestamp starts a fresh comparison.
    suffix = f"|{row.size_bytes}|{row.added_at}|{row.download_client}"
    return sha256(row._download_key + suffix.encode()).digest()


def _schema(db: sqlite3.Connection, write: bool) -> None:
    db.execute("PRAGMA trusted_schema=OFF")
    if write:
        db.execute("BEGIN IMMEDIATE")
    else:
        db.execute("PRAGMA query_only=ON")
    app = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if (
        write
        and not app
        and not version
        and not db.execute("SELECT 1 FROM sqlite_master").fetchone()
    ):
        for statement in SCHEMA:
            db.execute(statement)
        db.execute(f"PRAGMA application_id={APPLICATION_ID}")
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    elif app != APPLICATION_ID or version != SCHEMA_VERSION:
        raise ArrError("Unrecognized Arr Assistant history database or schema version.")


@contextmanager
def _open(config: ServerConfig, *, write: bool = False) -> Generator[sqlite3.Connection | None]:
    path = location(config)
    if write and config.read_only:
        raise ArrError("Arr Assistant is in read-only mode.")
    try:
        if path.parent.is_symlink() or path.is_symlink():
            raise ArrError("Use a dedicated history directory and file without symbolic links.")
        if write:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            except FileExistsError:
                pass
        # Path.exists() can also hide invalid directories and permission errors.
        # Only an absent database represents an empty history.
        try:
            mode_bits = path.lstat().st_mode
        except FileNotFoundError:
            if write:
                raise
            yield None
            return
        if not stat.S_ISREG(mode_bits):
            raise ArrError("Invalid local history database file.")
        mode = "rw" if write else "ro"
        with (
            closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=2)) as db,
            db,
        ):
            _schema(db, write)
            yield db
    except (
        OSError,
        sqlite3.Error,
        ValidationError,
        ValueError,
        TypeError,
        OverflowError,
        RecursionError,
    ):
        raise ArrError(
            "Local history unavailable. Check the state directory, permissions and database."
        ) from None


def _transfers(db: sqlite3.Connection, scope: bytes) -> dict[bytes, Transfer]:
    rows = db.execute(
        "SELECT identity,remaining,since,observed FROM transfers WHERE scope=?", (scope,)
    )
    result = {}
    for key, left, since, at in rows:
        if (
            not isinstance(key, bytes)
            or len(key) != 32
            or any(type(v) is not int or v < 0 for v in (left, since, at))
            or since > at
        ):
            raise ArrError("Invalid local transfer observations.")
        result[key] = Transfer(left, since, at)
    return result


def baselines(config: ServerConfig, service: Service, now: datetime) -> dict[bytes, Transfer]:
    scope = _scope(config, service)
    with _open(config) as db:
        if db is None:
            return {}
        cutoff = (now - timedelta(days=RETENTION_DAYS)).timestamp()
        return {
            key: sample
            for key, sample in _transfers(db, scope).items()
            if cutoff <= sample.observed <= now.timestamp()
        }


def _update_transfers(
    db: sqlite3.Connection, scope: bytes, observed: int, rows: list[QueueItem]
) -> None:
    prior = _transfers(db, scope)
    current: dict[bytes, int] = {}
    inconsistent = set()
    for row in rows:
        key = transfer_key(row)
        if key is None or row.remaining_bytes is None:
            continue
        if key in current and current[key] != row.remaining_bytes:
            inconsistent.add(key)
        current[key] = row.remaining_bytes
    # Keep just the current set. Removed downloads cannot inherit old observations.
    db.execute("DELETE FROM transfers WHERE scope=?", (scope,))
    for key, left in current.items():
        if key in inconsistent:
            continue
        old = prior.get(key)
        since = old.since if old and old.remaining == left else observed
        since = max(since, observed - RETENTION_DAYS * 86400)
        db.execute("INSERT INTO transfers VALUES(?,?,?,?,?)", (scope, key, left, since, observed))


def save(
    config: ServerConfig,
    samples: dict[Service, Sample],
    queues: dict[Service, list[QueueItem]],
) -> list[Service]:
    """Serialize concurrent writers and prevent late checks overwriting a newer sample."""
    if not samples:
        return []
    written: list[Service] = []
    with _open(config, write=True) as db:
        assert db is not None
        cutoff = max(s.observed for s in samples.values()) - RETENTION_DAYS * 86400
        db.execute("DELETE FROM samples WHERE observed < ?", (cutoff,))
        db.execute("DELETE FROM transfers WHERE observed < ?", (cutoff,))
        for name, sample in samples.items():
            scope = _scope(config, name)
            newest = db.execute(
                "SELECT MAX(observed) FROM samples WHERE scope=?", (scope,)
            ).fetchone()[0]
            if newest is not None and newest > sample.observed:
                continue
            db.execute(
                "INSERT OR REPLACE INTO samples VALUES(?,?,?,?,?)",
                (
                    scope,
                    sample.observed // 3600,
                    sample.observed,
                    sample.counts.model_dump_json(),
                    json.dumps(sample.capacities, separators=(",", ":")),
                ),
            )
            _update_transfers(db, scope, sample.observed, queues.get(name, []))
            written.append(name)
    return written


def _capacities(data: str) -> dict[str, tuple[int, int]]:
    value = json.loads(data)
    if not isinstance(value, dict) or len(value) > MAX_MOUNTS:
        raise ArrError("Invalid local disk observations.")
    result = {}
    for key, pair in value.items():
        if (
            len(key) != 64
            or not isinstance(pair, list)
            or len(pair) != 2
            or any(type(v) is not int or v < 0 or v >= 2**63 for v in pair)
            or not 0 < pair[0]
            or pair[1] > pair[0]
        ):
            raise ArrError("Invalid local disk observations.")
        result[key] = (pair[0], pair[1])
    return result


def load(config: ServerConfig, service: Service, days: int, now: datetime) -> list[Sample]:
    scope = _scope(config, service)
    with _open(config) as db:
        if db is None:
            return []
        start = int((now - timedelta(days=days)).timestamp())
        rows = db.execute(
            """SELECT observed,counts,capacities FROM samples
               WHERE scope=? AND observed BETWEEN ? AND ? ORDER BY observed""",
            (scope, start, int(now.timestamp())),
        )
        return [
            Sample(ts, Counts.model_validate_json(counts, strict=True), _capacities(disks))
            for ts, counts, disks in rows
        ]


def instant(timestamp: int) -> datetime:
    return datetime.fromtimestamp(timestamp, UTC)
