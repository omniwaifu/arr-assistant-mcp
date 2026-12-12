"""Arr connection settings shared by stdio and HTTP."""

import ipaddress
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from arr_assistant_mcp.confirmation import Confirmations, Previews

if TYPE_CHECKING:
    from arr_assistant_mcp.bulk import PendingBatch

logger = logging.getLogger(__name__)

Service = Literal["radarr", "sonarr"]
Scope = Literal["all", "radarr", "sonarr"]

DEFAULT_RADARR_URL = "http://localhost:7878"
DEFAULT_SONARR_URL = "http://localhost:8989"
DEFAULT_QUALITY_PROFILE_ID = 1


class MaintenanceRules(BaseModel):
    """Deployment defaults for on-demand reports. Zero disables a backlog alert."""

    model_config = ConfigDict(frozen=True)
    stalled_hours: int = Field(default=24, ge=1, le=2160)
    reserve_percent: int = Field(default=10, ge=0, le=100)
    forecast_days: int = Field(default=30, ge=1, le=365)
    missing_limit: int = Field(default=10, ge=0, le=1_000_000)
    upgrade_limit: int = Field(default=50, ge=0, le=1_000_000)

    @classmethod
    def from_env(cls) -> "MaintenanceRules":
        values = {}
        for field_name in cls.model_fields:
            key = f"ARR_MCP_{field_name.upper()}"
            if raw := os.getenv(key, "").strip():
                if not (raw.isascii() and raw.isdigit() and len(raw) <= 10):
                    raise ValueError(f"{key} must be a whole number.")
                values[field_name] = int(raw)
        try:
            return cls.model_validate(values)
        except ValidationError as exc:
            field_name = str(exc.errors()[0]["loc"][0]).upper()
            raise ValueError(f"ARR_MCP_{field_name} is outside the supported range.") from None


@dataclass(frozen=True)
class Connection:
    """Optional service credentials. Omit the entire connection from reports."""

    url: str = field(default="", repr=False)
    secret: str = field(default="", repr=False)
    username: str = field(default="", repr=False)

    @property
    def enabled(self) -> bool:
        return bool(self.url or self.secret or self.username)

    @classmethod
    def from_env(cls, name: str) -> "Connection":
        prefix = name.upper()
        url = os.getenv(f"{prefix}_URL", "").strip().rstrip("/")
        if name == "qbittorrent":
            return cls(
                url, os.getenv("QBITTORRENT_PASSWORD", ""), os.getenv("QBITTORRENT_USERNAME", "")
            )
        return cls(url, os.getenv(f"{prefix}_API_KEY", ""))


@dataclass
class ServerConfig:
    radarr_url: str = field(repr=False)
    radarr_api_key: str = field(repr=False)
    sonarr_url: str = field(repr=False)
    sonarr_api_key: str = field(repr=False)
    quality_profile_id: int = 1
    radarr_root_folder: str | None = field(default=None, repr=False)
    sonarr_root_folder: str | None = field(default=None, repr=False)
    read_only: bool = False
    jellyfin_url: str = field(default="", repr=False)
    jellyfin_api_key: str = field(default="", repr=False)
    jellyfin_user_id: str = field(default="", repr=False)
    radarr_quality_profile_id: int | None = None
    sonarr_quality_profile_id: int | None = None
    prowlarr: Connection = field(default_factory=Connection)
    qbittorrent: Connection = field(default_factory=Connection)
    seerr: Connection = field(default_factory=Connection)
    sabnzbd: Connection = field(default_factory=Connection)
    state_dir: Path | None = field(default=None, repr=False)
    rules: MaintenanceRules = field(default_factory=MaintenanceRules)
    confirm_adds: bool = False
    confirmations: Confirmations = field(
        default_factory=Confirmations, init=False, repr=False, compare=False
    )
    batches: Previews["PendingBatch"] = field(
        default_factory=Previews, init=False, repr=False, compare=False
    )

    @property
    def jellyfin_enabled(self) -> bool:
        return bool(self.jellyfin_url or self.jellyfin_api_key or self.jellyfin_user_id)

    def api_key(self, service: Service) -> str:
        return self.radarr_api_key if service == "radarr" else self.sonarr_api_key

    def profile_id(self, service: Service) -> int:
        """Profile IDs are local to each Arr installation."""
        override = (
            self.radarr_quality_profile_id
            if service == "radarr"
            else self.sonarr_quality_profile_id
        )
        return self.quality_profile_id if override is None else override

    def base_url(self, service: Service) -> str:
        return self.radarr_url if service == "radarr" else self.sonarr_url

    @classmethod
    def from_env(cls) -> "ServerConfig":
        directory = os.getenv("ARR_MCP_STATE_DIR", "").strip()
        return cls(
            state_dir=Path(directory) if directory else None,
            rules=MaintenanceRules.from_env(),
            read_only=_boolean_env("ARR_MCP_READ_ONLY"),
            confirm_adds=_boolean_env("ARR_MCP_CONFIRM_ADDS"),
            jellyfin_url=os.getenv("JELLYFIN_URL", ""),
            jellyfin_api_key=os.getenv("JELLYFIN_API_KEY", ""),
            jellyfin_user_id=os.getenv("JELLYFIN_USER_ID", ""),
            prowlarr=Connection.from_env("prowlarr"),
            qbittorrent=Connection.from_env("qbittorrent"),
            seerr=Connection.from_env("seerr"),
            sabnzbd=Connection.from_env("sabnzbd"),
            radarr_url=os.getenv("RADARR_URL", DEFAULT_RADARR_URL),
            radarr_api_key=os.getenv("RADARR_API_KEY", ""),
            sonarr_url=os.getenv("SONARR_URL", DEFAULT_SONARR_URL),
            sonarr_api_key=os.getenv("SONARR_API_KEY", ""),
            quality_profile_id=_get_int_env("QUALITY_PROFILE_ID", DEFAULT_QUALITY_PROFILE_ID),
            radarr_quality_profile_id=_profile_override("RADARR_QUALITY_PROFILE_ID"),
            sonarr_quality_profile_id=_profile_override("SONARR_QUALITY_PROFILE_ID"),
            radarr_root_folder=os.getenv("RADARR_ROOT_FOLDER"),
            sonarr_root_folder=os.getenv("SONARR_ROOT_FOLDER"),
        )

    def __post_init__(self) -> None:
        if self.state_dir is not None and not self.state_dir.is_absolute():
            raise ValueError("ARR_MCP_STATE_DIR must be an absolute directory or blank.")
        self.radarr_url = self.radarr_url.rstrip("/")
        self.sonarr_url = self.sonarr_url.rstrip("/")
        self.jellyfin_url = self.jellyfin_url.strip().rstrip("/")
        for name, url in (
            ("Radarr", self.radarr_url),
            ("Sonarr", self.sonarr_url),
            ("Jellyfin", self.jellyfin_url),
            ("Prowlarr", self.prowlarr.url),
            ("qBittorrent", self.qbittorrent.url),
            ("Seerr", self.seerr.url),
            ("SABnzbd", self.sabnzbd.url),
        ):
            try:
                self._warn_for_plaintext_credentials(name, url)
            except ValueError:
                # Validate individual services at lookup time to preserve partial results.
                logger.warning("Invalid %s URL. Check %s_URL.", name, name.upper())

    @staticmethod
    def _warn_for_plaintext_credentials(service: str, url: str) -> None:
        parsed = urlsplit(url)
        if parsed.scheme.lower() != "http" or not parsed.hostname:
            return

        hostname = parsed.hostname.rstrip(".").lower()
        is_loopback = hostname == "localhost" or hostname.endswith(".localhost")
        if not is_loopback:
            try:
                is_loopback = ipaddress.ip_address(hostname).is_loopback
            except ValueError:
                pass

        if is_loopback:
            return

        logger.warning(
            "%s uses plaintext HTTP. Protect credentials with HTTPS or a trusted private network.",
            service,
        )


def _boolean_env(name: str) -> bool:
    value = os.getenv(name, "false").strip().lower()
    if value not in {"true", "false", "1", "0"}:
        raise ValueError(f"{name} must be true, false, 1 or 0.")
    return value in {"true", "1"}


def _get_int_env(name: str, default: int) -> int:
    value = os.getenv(name)
    if value in (None, ""):
        return default

    try:
        return int(value)
    except ValueError:
        logger.warning("Invalid %s value. Falling back to %s.", name, default)
        return default


def _profile_override(name: str) -> int | None:
    value = os.getenv(name, "").strip()
    if not value:
        return None
    if not (
        len(value) <= 10 and value.isascii() and value.isdigit() and 0 < int(value) <= 2_147_483_647
    ):
        raise ValueError(f"{name} must be a positive integer profile ID or blank.")
    return int(value)
