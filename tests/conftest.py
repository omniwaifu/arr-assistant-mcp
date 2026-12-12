"""Isolate normal test runs from real services, even with credentials in the environment."""

import os
from collections.abc import AsyncIterator
from functools import partial
from typing import Any

import httpx
import pytest

from arr_assistant_mcp import client as arr_client
from arr_assistant_mcp import main
from arr_assistant_mcp.client import MediaServerAPI
from arr_assistant_mcp.config import ServerConfig


@pytest.fixture(autouse=True)
def isolate_services(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.node.get_closest_marker("live"):
        return
    for key in os.environ:
        if (
            key.startswith(
                (
                    "RADARR_",
                    "SONARR_",
                    "JELLYFIN_",
                    "PROWLARR_",
                    "QBITTORRENT_",
                    "SABNZBD_",
                    "SEERR_",
                    "ARR_MCP_",
                )
            )
            or key == "QUALITY_PROFILE_ID"
        ):
            monkeypatch.delenv(key)


class Arr:
    def __init__(self) -> None:
        self.config = ServerConfig(
            radarr_url="https://media.test/radarr/",
            radarr_api_key="sensitive-radarr-key",
            sonarr_url="https://media.test/sonarr",
            sonarr_api_key="sensitive-sonarr-key",
        )
        self.routes: dict[str, Any] = {}
        self.calls: dict[str, dict[str, str]] = {}

    async def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "media.test"
        service, path = request.url.path.lstrip("/").split("/api/v3/")
        assert service in ("radarr", "sonarr")
        assert request.headers["X-Api-Key"] == self.config.api_key(service)
        assert "sensitive-" not in str(request.url)
        key = f"{service}/{path}"
        assert key in self.routes, f"Unexpected request to {key}"
        self.calls[key] = dict(request.url.params)
        result = self.routes[key]
        if isinstance(result, Exception):
            raise result
        if isinstance(result, httpx.Response):
            return result
        return httpx.Response(200, json=result)


@pytest.fixture
async def arr(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Arr]:
    server = Arr()
    monkeypatch.setattr(main, "config", server.config)
    async with httpx.AsyncClient(transport=httpx.MockTransport(server.handle)) as client:
        monkeypatch.setattr(arr_client, "MediaServerAPI", partial(MediaServerAPI, client=client))
        yield server


@pytest.fixture
def healthy(arr):
    """A small clean dashboard. Tests override individual checks independently."""
    for name in ("radarr", "sonarr"):
        for endpoint in ("queue", "history", "wanted/cutoff", "wanted/missing"):
            arr.routes[f"{name}/{endpoint}"] = {"totalRecords": 0, "records": []}
        arr.routes[f"{name}/health"] = []
        arr.routes[f"{name}/diskspace"] = [{"path": "/media", "freeSpace": 750, "totalSpace": 1000}]
    return arr
