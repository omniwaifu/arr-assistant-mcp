from __future__ import annotations

import os
from collections.abc import Generator

import pytest

from arr_assistant_mcp import main as server_main
from arr_assistant_mcp.library import Episode, Movie
from arr_assistant_mcp.main import MediaServerAPI


@pytest.fixture
def live_config(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    if os.getenv("ARR_ASSISTANT_LIVE_TESTS") != "1":
        pytest.skip("set ARR_ASSISTANT_LIVE_TESTS=1 to run read-only live tests")

    required = ("RADARR_URL", "RADARR_API_KEY", "SONARR_URL", "SONARR_API_KEY")
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        pytest.fail(f"missing live-test environment variables: {', '.join(missing)}")

    monkeypatch.setenv("ARR_MCP_READ_ONLY", "true")
    previous = server_main.config, server_main.mcp
    server_main.load_config_from_env()
    yield
    server_main.config, server_main.mcp = previous


@pytest.mark.live
@pytest.mark.asyncio
async def test_live_connectivity_and_root_folder_reads(live_config: None) -> None:
    status = await server_main.test_config()

    assert status["read_only"] is True
    assert status["radarr_connectivity"] == "connected"
    assert status["sonarr_connectivity"] == "connected"
    assert status["radarr_version"]
    assert status["sonarr_version"]
    assert server_main.config is not None

    async with MediaServerAPI(server_main.config) as api:
        radarr_root_folders = await api.get_radarr_root_folders()
        sonarr_root_folders = await api.get_sonarr_root_folders()

    assert MediaServerAPI._get_first_valid_root_folder(radarr_root_folders)
    assert MediaServerAPI._get_first_valid_root_folder(sonarr_root_folders)


@pytest.mark.live
async def test_live_library_reads(live_config: None) -> None:
    # Use tiny pages and external IDs to avoid fetching an entire production library.
    for response in (
        await server_main.get_download_queue(page_size=1),
        await server_main.get_disk_space(),
        await server_main.get_upcoming(days=1, page_size=1),
    ):
        assert not response.errors
        assert response.radarr is not None and response.sonarr is not None

    missing = await server_main.get_missing_media(page_size=1)
    assert not missing.errors
    assert missing.radarr is not None and missing.sonarr is not None
    if missing.radarr.items:
        movie = missing.radarr.items[0]
        if movie.tmdb_id:
            lookup = await server_main.search_library(f"tmdb:{movie.tmdb_id}")
            assert not lookup.errors and lookup.radarr is not None
            assert any(hit.movie_id == movie.movie_id for hit in lookup.radarr.items)
        diagnosis = await server_main.diagnose_media(movie_id=movie.movie_id)
        assert not diagnosis.errors
        assert isinstance(diagnosis.media, Movie)
        assert diagnosis.media.movie_id == movie.movie_id
    if missing.sonarr.items:
        episode = missing.sonarr.items[0]
        detail = await server_main.get_series_details(
            episode.series_id, season_number=episode.season_number, page_size=1
        )
        assert detail.series.series_id == episode.series_id
        diagnosis = await server_main.diagnose_media(episode_id=episode.episode_id)
        assert not diagnosis.errors
        assert isinstance(diagnosis.media, Episode)
        assert diagnosis.media.episode_id == episode.episode_id


@pytest.mark.live
async def test_live_quality_and_cutoff_reads(live_config: None) -> None:
    profiles = await server_main.get_quality_profiles()
    assert not profiles.errors and profiles.radarr and profiles.sonarr
    candidates = await server_main.get_upgrade_candidates(page_size=1)
    assert not candidates.errors
    assert candidates.radarr is not None and candidates.sonarr is not None
    for page, available in (
        (candidates.radarr, profiles.radarr),
        (candidates.sonarr, profiles.sonarr),
    ):
        for item in page.items:
            assert item.quality_profile_id in {profile.profile_id for profile in available}


@pytest.mark.live
async def test_live_jellyfin_visibility(live_config: None) -> None:
    if not server_main.config or not server_main.config.jellyfin_enabled:
        pytest.skip("set JELLYFIN_URL and JELLYFIN_API_KEY to test optional Jellyfin checks")
    assert (await server_main.test_config())["jellyfin_connectivity"] == "connected"
    candidates = await server_main.get_upgrade_candidates(page_size=1)
    assert candidates.radarr is not None and candidates.sonarr is not None
    if candidates.radarr.items:
        movie = candidates.radarr.items[0]
        results = await server_main.search_jellyfin(movie.title, "movie", page_size=1)
        assert len(results.items) <= 1
        listing = await server_main.check_jellyfin(movie_id=movie.movie_id)
        if listing.item:
            assert listing.item.tmdb_id == movie.tmdb_id
    if candidates.sonarr.items:
        episode = candidates.sonarr.items[0]
        listing = await server_main.check_jellyfin(episode_id=episode.episode_id)
        if listing.item:
            assert listing.item.media_type == "Episode"


@pytest.mark.live
async def test_live_health_check_filters_and_monitoring(live_config: None) -> None:
    report = await server_main.get_library_health()
    assert not report.errors
    for svc in report.services.values():
        assert svc.queue_total is not None and svc.recent_failures is not None
    audit = await server_main.audit_monitoring(page_size=1)
    assert not audit.errors and audit.radarr and audit.sonarr


@pytest.mark.live
async def test_live_indexers_and_clients(live_config: None) -> None:
    settings = server_main.config
    assert settings is not None
    if not any(c.enabled for c in (settings.prowlarr, settings.qbittorrent, settings.sabnzbd)):
        pytest.skip("Configure a download client or Prowlarr to test these optional reads")
    if settings.prowlarr.enabled:
        indexers = await server_main.get_indexer_health(page_size=1)
        assert not indexers.errors
    if settings.qbittorrent.enabled or settings.sabnzbd.enabled:
        report = await server_main.get_download_clients(page_size=1)
        assert report.clients and not report.errors


@pytest.mark.live
async def test_live_seerr_requests(live_config: None) -> None:
    if not server_main.config or not server_main.config.seerr.enabled:
        pytest.skip("Configure Seerr to test request reads")
    listing = await server_main.get_requests(page_size=1)
    assert listing.total >= len(listing.items)
    if listing.items:
        item = listing.items[0]
        detail = await server_main.get_request(item.request_id, include_title=False)
        assert detail.target == item.target
