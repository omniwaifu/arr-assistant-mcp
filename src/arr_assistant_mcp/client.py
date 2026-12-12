"""Bounded Radarr, Sonarr and Jellyfin requests with per-service authentication."""

import logging
import re
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager, suppress
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import ijson
from pydantic import ValidationError

from arr_assistant_mcp import __version__
from arr_assistant_mcp.config import ServerConfig, Service
from arr_assistant_mcp.models import AddMediaResponse

logger = logging.getLogger(__name__)

Record = dict[str, Any]
MAX_COLLECTION_BYTES = 128 * 1024 * 1024
MAX_UNFINISHED_ROW_BYTES = 4 * 1024 * 1024
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
RESPONSE_CHUNK_BYTES = 64 * 1024


class ArrError(httpx.HTTPError):
    """An error that can be reported without exposing a URL, body, or credential."""


class ArrRejected(ArrError):
    """The upstream server explicitly declined a request."""


class ArrResponseTooLargeError(ArrError):
    def __init__(self, service: str, limit: int | None = None):
        size = MAX_RESPONSE_BYTES if limit is None else limit
        super().__init__(f"{service} response exceeded the {size // (1024 * 1024)} MiB limit")


@contextmanager
def _read_errors(service: str) -> Generator[None, None, None]:
    # HTTPX and JSON decoders may include URLs or whole chunks of the response in errors.
    name = service.capitalize() if service.islower() else service
    try:
        yield
    except ArrError:
        raise
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code in (401, 403):
            raise ArrError(
                f"{name} authentication failed (HTTP {code}). Check the API key."
            ) from None
        if code == 404:
            raise ArrError(f"{name} resource not found (HTTP 404).") from None
        raise ArrError(f"{name} returned HTTP {code}.") from None
    except httpx.TimeoutException:
        raise ArrError(f"{name} request timed out.") from None
    except (httpx.HTTPError, httpx.InvalidURL):
        raise ArrError(f"Could not communicate with {name}.") from None
    except (ValueError, ijson.JSONError, OverflowError, RecursionError):
        raise ArrError(f"{name} returned invalid JSON.") from None


def validated_url(name: str, value: str) -> str:
    """Allow only HTTP(S) service roots with an optional reverse proxy path."""
    url = value.rstrip("/")
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or "?" in url
            or "#" in url
            or parsed.port == 0
            or "\\" in url
            or any(ord(c) < 33 or ord(c) == 127 for c in url)
        ):
            raise ValueError
    except ValueError:
        raise ArrError(f"Use a {name} HTTP(S) base URL without a query or credentials.") from None
    return url


def message_text(value: object, config: ServerConfig) -> str | None:
    """Keep diagnostic messages short and strip credentials and embedded URLs."""
    if not isinstance(value, str) or not value.strip():
        return None
    # Redact before normalizing whitespace. A password may contain spaces, and
    # a shorter credential may be a prefix of another service's credential.
    text = value
    keys = (
        config.radarr_api_key,
        config.sonarr_api_key,
        config.jellyfin_api_key,
        config.jellyfin_user_id,
        config.prowlarr.secret,
        config.qbittorrent.secret,
        config.sabnzbd.secret,
        config.seerr.secret,
    )
    for key in sorted(filter(None, keys), key=len, reverse=True):
        text = text.replace(key, "[redacted]")
    text = " ".join(text.split())
    text = re.sub(r"(?i)https?://\S+", "[url]", text)
    text = re.sub(
        r"(?i)\b((?:x-)?api[-_ ]?key|token|password|bearer)[:=\s]+\S+", r"\1 [redacted]", text
    )
    return text[:400]


def records(value: Any, *, source: str = "Arr") -> list[Record]:
    """Reject malformed lists instead of treating them as an empty library or queue."""
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ArrError(f"Expected an array of records from {source}.")
    return value


class MediaServerAPI:
    """API client for Radarr, Sonarr and optional read-only Jellyfin lookups."""

    def __init__(self, config: ServerConfig, client: httpx.AsyncClient | None = None):
        self.config = config
        self.client = client or httpx.AsyncClient(timeout=30.0)
        self._owns_client = client is None

    async def __aenter__(self) -> "MediaServerAPI":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    @staticmethod
    async def _read_bounded_response(
        response: httpx.Response,
        service: str,
    ) -> bytes:
        body = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=RESPONSE_CHUNK_BYTES):
            if len(chunk) > MAX_RESPONSE_BYTES - len(body):
                raise ArrResponseTooLargeError(service)
            body.extend(chunk)
        return bytes(body)

    @asynccontextmanager
    async def _stream(
        self,
        method: str,
        url: str,
        **kwargs: Any,
    ) -> AsyncGenerator[httpx.Response, None]:
        if self.config.read_only and method != "GET":
            raise ArrError("Arr Assistant is in read-only mode.")
        request = self.client.build_request(method, url, **kwargs)
        # Arr and Jellyfin can share a reverse-proxy host. Their API calls use
        # explicit headers only, never ambient authentication or each other's cookies.
        request.headers.pop("cookie", None)
        for header in ("Authorization", "X-Api-Key"):
            if header not in kwargs.get("headers", {}):
                request.headers.pop(header, None)
        response = await self.client.send(request, stream=True, auth=None, follow_redirects=False)
        try:
            yield response
        finally:
            await response.aclose()

    async def _request(
        self,
        service: str,
        method: str,
        url: str,
        **kwargs: Any,
    ) -> httpx.Response:
        async with self._stream(method, url, **kwargs) as response:
            body = await self._read_bounded_response(response, service)
            # aiter_bytes has already decoded the body. Let HTTPX calculate its
            # new length and avoid decoding it again using the wire headers.
            headers = response.headers.copy()
            for header in ("Content-Encoding", "Content-Length", "Transfer-Encoding"):
                headers.pop(header, None)
            return httpx.Response(
                status_code=response.status_code,
                headers=headers,
                content=body,
                request=response.request,
            )

    def _extract_error_message(self, response: httpx.Response) -> str:
        """Preserve Arr validation messages without forwarding proxy pages or arbitrary bodies."""
        fallback = f"HTTP {response.status_code}"
        try:
            payload = response.json()
        except ValueError:
            return fallback

        if isinstance(payload, list) and payload:
            payload = payload[0]
        if isinstance(payload, dict):
            for key in ("errorMessage", "message", "error"):
                if message := message_text(payload.get(key), self.config):
                    return message
        return message_text(payload, self.config) or fallback

    @staticmethod
    def _get_first_valid_root_folder(root_folders: list[dict[str, Any]]) -> str | None:
        for root_folder in root_folders:
            path = root_folder.get("path")
            if (
                isinstance(path, str)
                and path.strip()
                and root_folder.get("accessible", True) is True
            ):
                return path
        return None

    def _target(self, service: Service, path: str) -> tuple[str, dict[str, str]]:
        key = self.config.api_key(service)
        if not key:
            raise ArrError(f"{service.capitalize()} API key not configured.")
        if not all(33 <= ord(c) < 127 for c in key):
            raise ArrError(f"Invalid {service.capitalize()} key format.")
        url = validated_url(service.capitalize(), self.config.base_url(service))
        return f"{url}/api/v3/{path}", {"X-Api-Key": key}

    async def _get(self, service: Service, path: str, params: Record) -> Any:
        url, headers = self._target(service, path)
        with _read_errors(service):
            response = await self._request(
                service.capitalize(), "GET", url, headers=headers, params=params
            )
            response.raise_for_status()
            return response.json()

    async def jellyfin_items(self, **params: Any) -> Record:
        """Jellyfin gets its own authorization header. User scope is deployment-only."""
        config = self.config
        if not config.jellyfin_url or not config.jellyfin_api_key:
            raise ArrError("Configure JELLYFIN_URL and JELLYFIN_API_KEY to use Jellyfin.")
        url = validated_url("Jellyfin", config.jellyfin_url)
        if not re.fullmatch(r"[a-zA-Z0-9._~+/=-]+", config.jellyfin_api_key):
            raise ArrError("Invalid Jellyfin API key format.")
        if config.jellyfin_user_id:
            try:
                user = UUID(config.jellyfin_user_id)
                if not user.int:
                    raise ValueError
                params["userId"] = user.hex
            except ValueError:
                raise ArrError("JELLYFIN_USER_ID must be a non-empty Jellyfin user UUID.") from None
        auth = (
            'MediaBrowser Client="Arr Assistant", Device="MCP", DeviceId="arr-assistant-mcp", '
            f'Version="{__version__}", Token="{config.jellyfin_api_key}"'
        )
        with _read_errors("jellyfin"):
            response = await self._request(
                "Jellyfin",
                "GET",
                f"{url}/Items",
                headers={"Authorization": auth},
                params=params,
            )
            response.raise_for_status()
            data = response.json()
        if not isinstance(data, dict):
            raise ArrError("Expected an item page from Jellyfin.")
        return data

    async def update(
        self,
        service: Service,
        path: Literal["movie/editor", "series/editor", "episode/monitor", "command"],
        payload: Record,
    ) -> Record | None:
        """Issue one scoped update. Never replay a timed-out mutation."""
        url, headers = self._target(service, path)
        method = "POST" if path == "command" else "PUT"
        with _read_errors(service):
            response = await self._request(
                service.capitalize(), method, url, headers=headers, json=payload
            )
            # A proxy timeout can leave the upstream outcome unknown.
            if 400 <= response.status_code < 500 and response.status_code != 408:
                raise ArrRejected(
                    f"{service.capitalize()} rejected the request (HTTP {response.status_code})."
                )
            response.raise_for_status()
            # Editors return different response shapes. The caller reads back
            # the specific record rather than trusting a bulk editor's response.
            if path != "command":
                return None
            command = response.json()
            if not isinstance(command, dict):
                raise ArrError("Arr did not return a command receipt.")
            return command

    async def get_object(self, service: Service, path: str, **params: Any) -> Record:
        data = await self._get(service, path, params)
        if not isinstance(data, dict):
            raise ArrError(f"Expected an object from {service.capitalize()}.")
        return data

    async def get_list(self, service: Service, path: str, **params: Any) -> list[Record]:
        return records(await self._get(service, path, params))

    async def collection(
        self, service: Service, path: str, **params: Any
    ) -> AsyncGenerator[Record, None]:
        """Stream unpaged library arrays. Keep at most one chunk's decoded rows at a time."""
        url, headers = self._target(service, path)
        with _read_errors(service):
            async with self._stream("GET", url, headers=headers, params=params) as response:
                response.raise_for_status()
                rows = ijson.sendable_list()
                parser = ijson.items_coro(rows, "item", use_float=True)
                try:
                    size = unfinished = 0
                    started = False
                    async for chunk in response.aiter_bytes(chunk_size=RESPONSE_CHUNK_BYTES):
                        size += len(chunk)
                        if size > MAX_COLLECTION_BYTES:
                            raise ArrResponseTooLargeError(
                                service.capitalize(), MAX_COLLECTION_BYTES
                            )
                        # An object or scalar would otherwise yield no items and look like [].
                        if not started:
                            chunk = chunk.lstrip()
                            if not chunk:
                                continue
                            if not chunk.startswith(b"["):
                                raise ArrError(f"Expected an array from {service.capitalize()}.")
                            started = True
                        parser.send(chunk)
                        # Bound very large individual records too. ijson retains a partial
                        # record across chunks until it sees the closing brace.
                        unfinished = 0 if rows else unfinished + len(chunk)
                        if unfinished > MAX_UNFINISHED_ROW_BYTES:
                            raise ArrError(f"{service.capitalize()} returned an oversized record.")
                        for row in records(rows):
                            yield row
                        rows.clear()
                except BaseException:
                    # Interrupted streams are incomplete by design. Preserve the original
                    # exception (including cancellation) when finalizing the parser.
                    with suppress(ijson.JSONError, ValueError, OverflowError, RecursionError):
                        parser.close()
                    raise
                # At normal EOF, validate that the entire document was complete.
                parser.close()

    async def _root_folders(self, service: Service) -> list[Record]:
        try:
            return await self.get_list(service, "rootfolder")
        except ArrError as exc:
            logger.error("Failed to get %s root folders: %s", service.capitalize(), exc)
            return []

    async def get_radarr_root_folders(self) -> list[Record]:
        return await self._root_folders("radarr")

    async def get_sonarr_root_folders(self) -> list[Record]:
        return await self._root_folders("sonarr")

    async def search_radarr_movies(self, query: str) -> list[Record]:
        return await self.get_list("radarr", "movie/lookup", term=query)

    async def search_sonarr_shows(self, query: str) -> list[Record]:
        return await self.get_list("sonarr", "series/lookup", term=query)

    async def add_movie_to_radarr(
        self,
        tmdb_id: int,
        title: str,
        root_folder: str | None = None,
        quality_profile_id: int | None = None,
    ) -> AddMediaResponse:
        return await self._add(
            "radarr",
            "movie",
            title or f"Movie (TMDb ID: {tmdb_id})",
            root_folder or self.config.radarr_root_folder,
            quality_profile_id,
            {
                "tmdbId": tmdb_id,
                "minimumAvailability": "announced",
                "addOptions": {"searchForMovie": True},
            },
        )

    async def add_series_to_sonarr(
        self,
        tvdb_id: int,
        title: str,
        root_folder: str | None = None,
        quality_profile_id: int | None = None,
    ) -> AddMediaResponse:
        return await self._add(
            "sonarr",
            "series",
            title,
            root_folder or self.config.sonarr_root_folder,
            quality_profile_id,
            {
                "tvdbId": tvdb_id,
                "seasonFolder": True,
                "addOptions": {"searchForMissingEpisodes": True},
            },
        )

    async def _add(
        self,
        service: Service,
        path: str,
        title: str,
        root: str | None,
        quality_profile_id: int | None,
        options: Record,
    ) -> AddMediaResponse:
        if self.config.read_only:
            return AddMediaResponse(success=False, message="Arr Assistant is in read-only mode.")
        name = service.capitalize()
        if not root:
            root = self._get_first_valid_root_folder(await self._root_folders(service))
            if not root:
                return AddMediaResponse(
                    success=False, message=f"No valid {name} root folder is configured or available"
                )

        payload = {
            "title": title,
            "qualityProfileId": quality_profile_id
            if quality_profile_id is not None
            else self.config.profile_id(service),
            "monitored": True,
            "rootFolderPath": root,
            **options,
        }
        try:
            url, headers = self._target(service, path)
            with _read_errors(service):
                response = await self._request(name, "POST", url, json=payload, headers=headers)
                if not response.is_success:
                    if not response.is_client_error or response.status_code == 408:
                        raise ArrError(f"{name} returned HTTP {response.status_code}.")
                    return AddMediaResponse(
                        success=False,
                        message=f"Failed to add {path}: {self._extract_error_message(response)}",
                    )
                result = response.json()
                provider = "tmdbId" if service == "radarr" else "tvdbId"
                if (
                    not isinstance(result, dict)
                    or type(result.get("id")) is not int
                    or not 0 < result["id"] <= 2_147_483_647
                    or (
                        provider in result
                        and (
                            type(result[provider]) is not int
                            or result[provider] != options[provider]
                        )
                    )
                ):
                    raise ArrError(f"{name} returned an invalid response while adding the {path}")
                return AddMediaResponse(
                    success=True,
                    message=f"Successfully added '{title}' to {name}",
                    media_id=result.get("id"),
                )
        except ArrError as exc:
            return AddMediaResponse(
                success=False,
                status="unconfirmed",
                message=f"{name}: {exc} Check the library before retrying.",
            )

    async def _status(self, service: Service) -> Record:
        try:
            raw = await self.get_object(service, "system/status")
            data: Record = {
                k: message_text(raw.get(k), self.config)
                for k in ("appName", "version", "buildTime", "branch", "startTime")
                if isinstance(raw.get(k), str)
            }
            if type(raw.get("isDocker")) is bool:
                data["isDocker"] = raw["isDocker"]
            return {"status": "connected", "data": data}
        except ArrError as exc:
            return {"status": "error", "message": str(exc)}

    async def check_radarr_status(self) -> Record:
        return await self._status("radarr")

    async def check_sonarr_status(self) -> Record:
        return await self._status("sonarr")


@asynccontextmanager
async def api_session(config: ServerConfig | None) -> AsyncGenerator[MediaServerAPI, None]:
    if config is None:
        raise ValueError("Server not configured.")
    async with MediaServerAPI(config) as api:
        try:
            yield api
        except ValidationError:
            # Pydantic validation errors can include the original response values.
            raise ArrError("Invalid media data returned by Arr.") from None
