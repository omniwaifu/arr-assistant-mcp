"""Short-lived, single-use previews scoped to one running server configuration."""

import secrets
from collections.abc import Generator
from contextlib import contextmanager
from time import monotonic

PREVIEW_SECONDS = 300
ACTION_COOLDOWN_SECONDS = 60
MAX_PREVIEWS = 256
type TargetKey = tuple[str, int]


class Previews[T]:
    """A bounded, single-use handle to a server-side preview."""

    def __init__(self) -> None:
        self._pending: dict[str, tuple[float, T]] = {}

    def issue(self, value: T) -> str:
        if len(self._pending) >= MAX_PREVIEWS:
            del self._pending[next(iter(self._pending))]
        token = secrets.token_urlsafe(24)
        self._pending[token] = (monotonic() + PREVIEW_SECONDS, value)
        return token

    def take(self, token: str) -> T:
        entry = self._pending.pop(token, None)
        if entry is None or entry[0] <= monotonic():
            raise ValueError(
                "Invalid, expired or stale confirmation. Preview the same action again."
            )
        return entry[1]

    def discard(self, token: str | None) -> None:
        if token is not None:
            self._pending.pop(token, None)


class Confirmations(Previews[bytes]):
    """Store only fingerprints, never raw media records, tokens from Arr, or credentials.

    The server runs on one event loop. Reservations are synchronous, so two clients
    cannot both pass preflight for the same target while waiting on upstream I/O.
    """

    def __init__(self) -> None:
        super().__init__()
        self._active: set[TargetKey] = set()
        self._recent: dict[TargetKey, float] = {}

    @contextmanager
    def reserve(self, key: TargetKey, token: str | None) -> Generator[None, None, None]:
        if key in self._active:
            raise ValueError("Another action is in progress for this item. Check its state first.")
        self._active.add(key)
        try:
            yield
        finally:
            # A blocked or interrupted preflight also ends the confirmation attempt.
            # An old approval must not spring back to life if a queue item disappears.
            self.discard(token)
            self._active.remove(key)

    def consume(self, token: str, fingerprint: bytes) -> None:
        if self.take(token) != fingerprint:
            raise ValueError(
                "Invalid, expired or stale confirmation. Preview the same action again."
            )
        # Two clients can preview the same action before either sends it. Retire
        # both approvals, even if Arr eventually reports the original state again.
        self._pending = {k: v for k, v in self._pending.items() if v[1] != fingerprint}

    def recently_sent(self, key: TargetKey) -> bool:
        return self._recent.get(key, 0) > monotonic()

    def clear_rejected(self, key: TargetKey) -> None:
        self._recent.pop(key, None)

    def mark_sent(self, key: TargetKey) -> None:
        now = monotonic()
        self._recent = {k: expiry for k, expiry in self._recent.items() if expiry > now}
        self._recent[key] = now + ACTION_COOLDOWN_SECONDS
