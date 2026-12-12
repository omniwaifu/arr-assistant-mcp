from __future__ import annotations

import gzip
import json
import logging
import tomllib
import zlib
from collections.abc import AsyncIterator, Generator
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import PythonStdioTransport

from arr_assistant_mcp import __version__
from arr_assistant_mcp import client as arr_client
from arr_assistant_mcp import main as server_main
from arr_assistant_mcp.main import (
    AddMediaResponse,
    ArrResponseTooLargeError,
    MediaServerAPI,
    ServerConfig,
)


def make_config() -> ServerConfig:
    return ServerConfig(
        radarr_url="http://radarr.local/",
        radarr_api_key="radarr-key",
        sonarr_url="http://sonarr.local/",
        sonarr_api_key="sonarr-key",
        quality_profile_id=1,
    )


@pytest.fixture(autouse=True)
def reset_config() -> Generator[None, None, None]:
    previous = server_main.config
    server_main.config = make_config()
    yield
    server_main.config = previous


def test_server_config_normalizes_base_urls() -> None:
    config = make_config()

    assert config.radarr_url == "http://radarr.local"
    assert config.sonarr_url == "http://sonarr.local"


@pytest.mark.parametrize(
    ("url", "should_warn"),
    [
        ("http://localhost:7878", False),
        ("http://radarr.localhost:7878", False),
        ("http://127.0.0.1:7878", False),
        ("http://[::1]:7878", False),
        ("https://radarr.example.com", False),
        ("http://192.168.1.11:7878", True),
        ("http://radarr.internal:7878", True),
    ],
)
def test_server_config_warns_for_non_loopback_plaintext_http(
    url: str,
    should_warn: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=server_main.__name__)

    ServerConfig(
        radarr_url=url,
        radarr_api_key="secret-api-key",
        sonarr_url="https://sonarr.example.com",
        sonarr_api_key="another-secret",
    )

    warnings = [record.getMessage() for record in caplog.records]
    assert bool(warnings) is should_warn
    assert all("secret-api-key" not in warning for warning in warnings)
    assert all("another-secret" not in warning for warning in warnings)
    if should_warn:
        assert len(warnings) == 1 and "Radarr uses plaintext HTTP" in warnings[0]
        assert url not in warnings[0]


def test_server_config_warns_once_for_each_plaintext_service(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=server_main.__name__)

    ServerConfig(
        radarr_url="http://radarr.internal:7878",
        radarr_api_key="radarr-key",
        sonarr_url="http://sonarr.internal:8989",
        sonarr_api_key="sonarr-key",
    )

    warnings = [record.getMessage() for record in caplog.records]
    assert len(warnings) == 2
    assert "Radarr uses plaintext HTTP" in warnings[0]
    assert "Sonarr uses plaintext HTTP" in warnings[1]
    assert ".internal" not in caplog.text and "7878" not in caplog.text


class TrackingStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
@pytest.mark.parametrize("status_code", [200, 400])
@pytest.mark.asyncio
async def test_bounded_reader_preserves_decoded_compressed_response(
    encoding: str,
    status_code: int,
) -> None:
    payload = b'{"message":"Arr response","title":"The Matrix"}'
    compressed = gzip.compress(payload) if encoding == "gzip" else zlib.compress(payload)
    stream = TrackingStream([compressed[:10], compressed[10:]])

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            headers={
                "Content-Encoding": encoding,
                "Content-Length": str(len(compressed)),
                "Content-Type": "application/json",
                "X-Arr-Version": "test-version",
            },
            stream=stream,
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        api = MediaServerAPI(make_config(), client=client)
        response = await api._request("Radarr", "GET", "http://radarr.local/test")

    assert response.content == payload
    assert response.json()["title"] == "The Matrix"
    assert response.status_code == status_code
    assert response.headers["Content-Type"] == "application/json"
    assert response.headers["X-Arr-Version"] == "test-version"
    assert "Content-Encoding" not in response.headers
    assert int(response.headers["Content-Length"]) == len(payload)
    assert response.request.url == "http://radarr.local/test"
    assert stream.closed is True


@pytest.mark.parametrize("payload", [b"1234", b"12345678"])
@pytest.mark.asyncio
async def test_bounded_reader_accepts_payloads_through_exact_limit_and_closes_response(
    payload: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(arr_client, "MAX_RESPONSE_BYTES", 8)
    stream = TrackingStream([payload])

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Transfer-Encoding": "chunked"},
            stream=stream,
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        api = MediaServerAPI(make_config(), client=client)
        response = await api._request("Radarr", "GET", "http://radarr.local/test")

    assert response.content == payload
    assert "Transfer-Encoding" not in response.headers
    assert int(response.headers["Content-Length"]) == len(payload)
    assert stream.closed is True


@pytest.mark.asyncio
async def test_bounded_reader_rejects_chunked_overflow_and_closes_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(arr_client, "MAX_RESPONSE_BYTES", 8)
    stream = TrackingStream([b"1234", b"5678", b"9"])

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        api = MediaServerAPI(make_config(), client=client)
        with pytest.raises(ArrResponseTooLargeError, match="Radarr response exceeded"):
            await api._request("Radarr", "GET", "http://radarr.local/test")

    assert stream.closed is True


@pytest.mark.asyncio
async def test_bounded_reader_limits_decoded_compressed_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(arr_client, "MAX_RESPONSE_BYTES", 8)
    compressed = gzip.compress(b"123456789")
    stream = TrackingStream([compressed])

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            stream=stream,
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        api = MediaServerAPI(make_config(), client=client)
        with pytest.raises(ArrResponseTooLargeError, match="Radarr response exceeded"):
            await api._request("Radarr", "GET", "http://radarr.local/test")

    assert stream.closed is True


@pytest.mark.asyncio
async def test_all_arr_response_paths_enforce_shared_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(arr_client, "MAX_RESPONSE_BYTES", 8)
    config = make_config()
    config.radarr_root_folder = "/movies"
    config.sonarr_root_folder = "/shows"

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"123456789", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        api = MediaServerAPI(config, client=client)

        assert await api.get_radarr_root_folders() == []
        assert await api.get_sonarr_root_folders() == []

        with pytest.raises(ArrResponseTooLargeError):
            await api.search_radarr_movies("Matrix")
        with pytest.raises(ArrResponseTooLargeError):
            await api.search_sonarr_shows("Doctor Who")

        movie_result = await api.add_movie_to_radarr(603, "The Matrix")
        show_result = await api.add_series_to_sonarr(78804, "Doctor Who")
        assert movie_result.success is False
        assert "exceeded the" in movie_result.message
        assert show_result.success is False
        assert "exceeded the" in show_result.message

        radarr_status = await api.check_radarr_status()
        sonarr_status = await api.check_sonarr_status()
        assert radarr_status["status"] == "error"
        assert "exceeded the" in radarr_status["message"]
        assert sonarr_status["status"] == "error"
        assert "exceeded the" in sonarr_status["message"]


@pytest.mark.asyncio
async def test_search_and_add_show_returns_explicit_failed_add_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def fake_search(self: MediaServerAPI, query: str) -> list[dict[str, object]]:
        return [
            {
                "title": "Doctor Who",
                "year": 2005,
                "overview": None,
                "tmdbId": 57243,
                "tvdbId": 78804,
                "remotePoster": "https://example.com/poster.jpg",
            }
        ]

    async def fake_add(
        self: MediaServerAPI,
        tvdb_id: int,
        title: str,
        root_folder: str | None = None,
        quality_profile_id: int | None = None,
    ) -> AddMediaResponse:
        assert quality_profile_id is None
        captured["tvdb_id"] = tvdb_id
        captured["title"] = title
        captured["root_folder"] = root_folder
        return AddMediaResponse(success=False, message="simulated Sonarr failure")

    monkeypatch.setattr(MediaServerAPI, "search_sonarr_shows", fake_search)
    monkeypatch.setattr(MediaServerAPI, "add_series_to_sonarr", fake_add)

    response = await server_main.search_and_add_show(
        "British time travel show",
        auto_add=True,
    )

    assert len(response.results) == 1
    assert response.results[0].overview == "No overview available"
    assert response.auto_add_requested is True
    assert response.auto_add_result == AddMediaResponse(
        success=False,
        message="simulated Sonarr failure",
    )
    assert captured == {
        "tvdb_id": 78804,
        "title": "Doctor Who",
        "root_folder": None,
    }


@pytest.mark.asyncio
async def test_search_and_add_show_reports_when_auto_add_is_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_search(self: MediaServerAPI, query: str) -> list[dict[str, object]]:
        return [
            {"title": "Doctor Who", "overview": "One", "tvdbId": 78804},
            {"title": "Doctor Who Classic", "overview": "Two", "tvdbId": 76107},
        ]

    monkeypatch.setattr(MediaServerAPI, "search_sonarr_shows", fake_search)

    response = await server_main.search_and_add_show("Doctor Who", auto_add=True)

    assert len(response.results) == 2
    assert response.auto_add_result is not None
    assert response.auto_add_result.success is False
    assert response.auto_add_result.message == "Auto-add requires exactly one result; found 2"


@pytest.mark.asyncio
async def test_search_and_add_show_requires_sonarr_api_key() -> None:
    assert server_main.config is not None
    server_main.config.sonarr_api_key = ""

    with pytest.raises(ValueError, match="Sonarr API key not configured"):
        await server_main.search_and_add_show("Doctor Who")

    with pytest.raises(ValueError, match="Sonarr API key not configured"):
        await server_main.add_show_by_tvdb_id(78804, "Doctor Who")


@pytest.mark.asyncio
async def test_add_movie_requires_radarr_api_key() -> None:
    assert server_main.config is not None
    server_main.config.radarr_api_key = ""

    with pytest.raises(ValueError, match="Radarr API key not configured"):
        await server_main.add_movie_by_id(603)


@pytest.mark.asyncio
async def test_test_config_checks_both_services(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_check_radarr(self: MediaServerAPI) -> dict[str, object]:
        return {"status": "connected", "data": {"version": "5.0.0"}}

    async def fake_check_sonarr(self: MediaServerAPI) -> dict[str, object]:
        return {"status": "error", "message": "connection refused"}

    monkeypatch.setattr(MediaServerAPI, "check_radarr_status", fake_check_radarr)
    monkeypatch.setattr(MediaServerAPI, "check_sonarr_status", fake_check_sonarr)

    result = await server_main.test_config()

    assert result["radarr_connectivity"] == "connected"
    assert result["radarr_version"] == "5.0.0"
    assert result["sonarr_connectivity"] == "error"
    assert result["sonarr_error"] == "connection refused"


@pytest.mark.asyncio
async def test_media_server_api_closes_owned_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed = False

    async def fake_aclose(self: httpx.AsyncClient) -> None:
        nonlocal closed
        closed = True

    monkeypatch.setattr(httpx.AsyncClient, "aclose", fake_aclose)

    async with MediaServerAPI(make_config()):
        pass

    assert closed is True


@pytest.mark.asyncio
async def test_add_movie_skips_invalid_root_folder_entries() -> None:
    requests_seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        if request.url.path.endswith("/rootfolder"):
            return httpx.Response(
                200,
                json=[
                    {},
                    {"path": ""},
                    {"path": "/offline", "accessible": False},
                    {"path": "/movies"},
                ],
                request=request,
            )
        if request.url.path.endswith("/movie"):
            return httpx.Response(201, json={"id": 42}, request=request)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        api = MediaServerAPI(make_config(), client=client)
        result = await api.add_movie_to_radarr(603, "The Matrix")

    assert result == AddMediaResponse(
        success=True,
        message="Successfully added 'The Matrix' to Radarr",
        media_id=42,
    )
    payload = json.loads(requests_seen[-1].content.decode())
    assert payload["rootFolderPath"] == "/movies"


@pytest.mark.asyncio
async def test_add_movie_fails_cleanly_without_valid_root_folder() -> None:
    post_attempted = False

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_attempted
        if request.url.path.endswith("/rootfolder"):
            return httpx.Response(200, json=[{}, {"path": " "}], request=request)
        post_attempted = True
        return httpx.Response(500, request=request)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        api = MediaServerAPI(make_config(), client=client)
        result = await api.add_movie_to_radarr(603, "The Matrix")

    assert result == AddMediaResponse(
        success=False,
        message="No valid Radarr root folder is configured or available",
    )
    assert post_attempted is False


@pytest.mark.asyncio
async def test_add_series_surfaces_arr_error_message() -> None:
    config = make_config()
    config.sonarr_root_folder = "/shows"

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json=[{"errorMessage": "Series already exists"}],
            request=request,
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        api = MediaServerAPI(config, client=client)
        result = await api.add_series_to_sonarr(78804, "Doctor Who")

    assert result == AddMediaResponse(
        success=False,
        message="Failed to add series: Series already exists",
    )


@pytest.mark.asyncio
async def test_get_server_status_uses_utc_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_check_radarr(self: MediaServerAPI) -> dict[str, object]:
        return {"status": "connected", "data": {"version": "5.0.0"}}

    async def fake_check_sonarr(self: MediaServerAPI) -> dict[str, object]:
        return {"status": "connected", "data": {"version": "4.0.0"}}

    monkeypatch.setattr(MediaServerAPI, "check_radarr_status", fake_check_radarr)
    monkeypatch.setattr(MediaServerAPI, "check_sonarr_status", fake_check_sonarr)

    result = await server_main.get_server_status()

    assert result["timestamp"].endswith("+00:00")


@pytest.mark.asyncio
async def test_mcp_server_exposes_expected_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    requests_seen: list[httpx.Request] = []

    async def unexpected_send(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        requests_seen.append(request)
        raise AssertionError("Tool discovery must not make HTTP requests")

    monkeypatch.setattr(httpx.AsyncClient, "send", unexpected_send)

    async with Client(server_main.mcp) as client:
        tools = await client.list_tools()

    expected_read_only = {
        "add_movie_by_id": False,
        "add_show_by_tvdb_id": False,
        "get_server_status": True,
        "search_and_add_show": False,
        "search_movies": True,
        "test_config": True,
        "search_library": True,
        "get_series_details": True,
        "get_download_queue": True,
        "get_missing_media": True,
        "get_upcoming": True,
        "get_disk_space": True,
        "diagnose_media": True,
        "get_quality_profiles": True,
        "get_upgrade_candidates": True,
        "get_command_status": True,
        "search_jellyfin": True,
        "check_jellyfin": True,
        "set_monitoring": False,
        "set_quality_profile": False,
        "retry_download": False,
        "search_upgrade": False,
        "trace_request": True,
        "search_shows": True,
        "get_library_history": True,
        "get_storage_forecast": True,
        "get_maintenance_plan": True,
        "record_snapshot": False,
        "recommend_media": True,
        "search_request_catalog": True,
        "get_requests": True,
        "get_request": True,
        "request_media": False,
        "review_request": False,
        "get_download_clients": True,
        "get_indexer_health": True,
        "get_library_health": True,
        "get_stalled_downloads": True,
        "audit_monitoring": True,
        "audit_jellyfin": True,
        "audit_episode_mapping": True,
        "explain_release_rejections": True,
        "preview_bulk_action": False,
        "apply_bulk_action": False,
    }
    assert {tool.name for tool in tools} == expected_read_only.keys()
    manifest = json.loads((Path(__file__).resolve().parents[1] / "manifest.json").read_text())
    assert sorted(tool["name"] for tool in manifest["tools"]) == sorted(expected_read_only)
    for tool in tools:
        serialized = tool.model_dump(mode="json", by_alias=True, exclude_none=True)
        assert serialized["annotations"]["readOnlyHint"] is expected_read_only[tool.name]
    assert requests_seen == []


@pytest.mark.asyncio
async def test_mcp_client_calls_show_search_with_structured_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queries: list[str] = []

    async def fake_search(self: MediaServerAPI, query: str) -> list[dict[str, object]]:
        queries.append(query)
        return [{"title": "Doctor Who", "overview": "Time travel", "tvdbId": 78804}]

    async def unexpected_add(*args: object, **kwargs: object) -> AddMediaResponse:
        raise AssertionError("Read-only MCP search must not add media")

    monkeypatch.setattr(MediaServerAPI, "search_sonarr_shows", fake_search)
    monkeypatch.setattr(MediaServerAPI, "add_series_to_sonarr", unexpected_add)

    async with Client(server_main.mcp) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        schema = tools["search_and_add_show"].input_schema
        assert schema["required"] == ["description"]
        assert schema["properties"]["auto_add"]["default"] is False
        result = await client.call_tool("search_and_add_show", {"description": "Doctor Who"})

    assert queries == ["Doctor Who"]
    assert result.is_error is False
    assert result.structured_content is not None
    assert result.structured_content["auto_add_requested"] is False
    assert result.structured_content["auto_add_result"] is None
    assert result.structured_content["results"][0]["tvdb_id"] == 78804
    assert result.data.results[0].title == "Doctor Who"


@pytest.mark.asyncio
async def test_stdio_entry_point_loads_configuration_without_credentials() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    transport = PythonStdioTransport(
        repo_root / "src/arr_assistant_mcp/main.py",
        env={
            "FASTMCP_CHECK_FOR_UPDATES": "off",
            "ARR_MCP_TRANSPORT": "stdio",
            "ARR_MCP_READ_ONLY": "false",
            "RADARR_URL": "http://localhost:7878",
            "SONARR_URL": "http://localhost:8989",
            "RADARR_API_KEY": "",
            "SONARR_API_KEY": "",
            "QUALITY_PROFILE_ID": "2",
            "RADARR_QUALITY_PROFILE_ID": "6",
            "SONARR_QUALITY_PROFILE_ID": "",
            "JELLYFIN_URL": "",
            "JELLYFIN_API_KEY": "",
            "JELLYFIN_USER_ID": "",
        },
        keep_alive=False,
    )
    async with Client(transport, timeout=10) as client:
        assert len(await client.list_tools()) == 44
        queue = await client.call_tool("get_download_queue", {"service": "sonarr"})
        assert queue.structured_content == {
            "radarr": None,
            "sonarr": None,
            "errors": {"sonarr": "Sonarr API key not configured."},
        }
        result = await client.call_tool("test_config", {})

    assert result.is_error is False
    assert result.data["config_loaded"] is True
    assert result.data["radarr_quality_profile_id"] == 6
    assert result.data["sonarr_quality_profile_id"] == 2
    assert result.data["radarr_connectivity"] == "no_api_key"
    assert result.data["sonarr_connectivity"] == "no_api_key"


@pytest.mark.parametrize("value", ["0", "-1", "2.3", "true", "2147483648", "1" * 5000])
def test_invalid_service_profile_cannot_silently_choose_another_profile(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SONARR_QUALITY_PROFILE_ID", value)
    with pytest.raises(ValueError, match="SONARR_QUALITY_PROFILE_ID"):
        ServerConfig.from_env()


def test_get_int_env_falls_back_for_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QUALITY_PROFILE_ID", "not-a-number")

    assert server_main._get_int_env("QUALITY_PROFILE_ID", 7) == 7


def test_version_metadata_stays_in_sync() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text())
    manifest = json.loads((repo_root / "manifest.json").read_text())

    assert pyproject["project"]["version"] == __version__
    assert manifest["version"] == __version__


@pytest.mark.parametrize("value", ["", "treu", "enabled", "2"])
def test_bad_read_only_setting_does_not_start_writable(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARR_MCP_TRANSPORT", "stdio")
    monkeypatch.setenv("ARR_MCP_READ_ONLY", value)
    with pytest.raises(SystemExit, match="ARR_MCP_READ_ONLY"):
        server_main.main()


async def test_read_only_stdio_offers_only_inspection_tools() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    transport = PythonStdioTransport(
        repo_root / "src/arr_assistant_mcp/main.py",
        env={
            "FASTMCP_CHECK_FOR_UPDATES": "off",
            "ARR_MCP_TRANSPORT": "stdio",
            "ARR_MCP_READ_ONLY": "true",
            "RADARR_API_KEY": "",
            "SONARR_API_KEY": "",
            "JELLYFIN_URL": "",
            "JELLYFIN_API_KEY": "",
            "JELLYFIN_USER_ID": "",
        },
        keep_alive=False,
    )
    async with Client(transport, timeout=10) as client:
        tools = await client.list_tools()
        assert "diagnose_media" in {t.name for t in tools}
        assert len(tools) == 32
        assert (await client.call_tool("test_config", {})).data["read_only"] is True
        blocked = await client.call_tool("add_movie_by_id", {"tmdb_id": 603}, raise_on_error=False)
        assert blocked.is_error


async def test_read_only_mode_blocks_writes_at_client_boundary() -> None:
    def fail_request(request: httpx.Request) -> httpx.Response:
        pytest.fail("Read-only adds must fail before any network traffic")

    config = make_config()
    config.read_only = True
    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_request)) as client:
        api = MediaServerAPI(config, client)
        movie = await api.add_movie_to_radarr(42, "Test")
        series = await api.add_series_to_sonarr(2, "Show")
        for result in (movie, series):
            assert not result.success and "read-only" in result.message
        with pytest.raises(arr_client.ArrError, match="read-only"):
            await api._request("Radarr", "POST", "http://radarr.local/api/v3/movie")


async def test_reconfiguring_the_server_changes_the_registered_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server_main, "mcp", server_main.mcp)
    for mode in (True, False):
        server_main.setup_config(
            "https://radarr.example", "", "https://sonarr.example", "", read_only=mode
        )
        async with Client(server_main.mcp) as mcp:
            names = {tool.name for tool in await mcp.list_tools()}
            assert ("add_movie_by_id" in names) is not mode
            assert (await mcp.call_tool("test_config", {})).data["read_only"] is mode
