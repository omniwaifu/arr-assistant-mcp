"""One private HTTP session per optional service call. No shared cookies or redirects."""

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from typing import Any

import httpx

from arr_assistant_mcp.client import (
    ArrError,
    MediaServerAPI,
    Record,
    _read_errors,
    validated_url,
)
from arr_assistant_mcp.config import Connection


def isolated_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False)


def validate(name: str, connection: Connection) -> str:
    if not connection.url or not connection.secret:
        raise ArrError(f"Configure the {name} URL and credentials before using this integration.")
    url = validated_url(name, connection.url)
    if name != "qBittorrent" and not all(33 <= ord(c) < 127 for c in connection.secret):
        raise ArrError(f"Invalid {name} key format.")
    return url


def as_object(value: Any, name: str) -> Record:
    if not isinstance(value, dict):
        raise ArrError(f"Invalid object from {name}.")
    return value


class Remote:
    """Use fixed internal paths only. User search terms belong in query parameters."""

    def __init__(self, name: str, url: str, client: httpx.AsyncClient):
        self.name = name
        self.url = url
        self.client = client

    async def _send(
        self, path: str, *, params: Record | None = None, form: Record | None = None
    ) -> bytes:
        method = "POST" if form is not None else "GET"
        with _read_errors(self.name):
            async with self.client.stream(
                method, self.url + path, params=params, data=form, follow_redirects=False
            ) as response:
                response.raise_for_status()
                return await MediaServerAPI._read_bounded_response(response, self.name)

    async def get(self, path: str, **params: Any) -> Any:
        with _read_errors(self.name):
            return json.loads(await self._send(path, params=params))

    async def sab_queue(self, secret: str, limit: int) -> Record:
        # SAB accepts its key inside a read-only form, keeping it out of URLs and HTTP logs.
        form = {"apikey": secret, "mode": "queue", "limit": limit, "output": "json"}
        with _read_errors(self.name):
            data = as_object(json.loads(await self._send("/api", form=form)), self.name)
        if "error" in data or "queue" not in data:
            raise ArrError("SABnzbd queue unavailable. Check the API key and server access.")
        return as_object(data["queue"], self.name)


@asynccontextmanager
async def session(name: str, connection: Connection) -> AsyncGenerator[Remote]:
    url = validate(name, connection)
    async with isolated_client() as client:
        remote = Remote(name, url, client)
        if name == "qBittorrent":
            if not connection.username:
                raise ArrError("Set QBITTORRENT_USERNAME for qBittorrent access.")
            client.headers["Referer"] = url + "/"
            auth = {"username": connection.username, "password": connection.secret}
            result = await remote._send("/api/v2/auth/login", form=auth)
            # Both SID and port-specific cookies exist. Newer versions send HTTP 204.
            if result.strip() not in (b"", b"Ok.") or not client.cookies:
                raise ArrError("qBittorrent login failed. Check the username and password.")
            try:
                yield remote
            finally:
                with suppress(ArrError, TimeoutError):
                    async with asyncio.timeout(2):
                        await remote._send("/api/v2/auth/logout", form={})
        else:
            if name != "SABnzbd":
                client.headers["X-Api-Key"] = connection.secret
            yield remote
