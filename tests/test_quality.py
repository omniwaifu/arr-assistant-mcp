"""Quality profiles, file evidence and upgrade candidates use service-local IDs."""

import httpx
import pytest
from fastmcp import Client

from arr_assistant_mcp import main


async def test_quality_profiles_resolve_group_and_individual_cutoffs(arr):
    profile = {
        "id": 6,
        "name": "HD",
        "upgradeAllowed": True,
        "items": [
            {"quality": {"id": 4, "name": "HDTV-720p"}, "allowed": True},
            {"id": 1002, "name": "WEB 1080p", "allowed": True, "items": [{"private": "hidden"}]},
            {"quality": {"id": 7, "name": "Bluray-1080p"}, "allowed": False},
        ],
        "minFormatScore": -1,
        "cutoffFormatScore": 12,
    }
    arr.routes["radarr/qualityprofile"] = [{**profile, "cutoff": 1002}]
    arr.routes["sonarr/qualityprofile"] = [{**profile, "cutoff": 4, "upgradeAllowed": False}]
    async with Client(main.mcp) as mcp:
        result = (await mcp.call_tool("get_quality_profiles", {})).structured_content
    assert not result["errors"] and "hidden" not in str(result)
    movie, series = result["radarr"][0], result["sonarr"][0]
    assert movie["allowed_qualities"] == ["HDTV-720p", "WEB 1080p"]
    assert movie["cutoff_name"] == "WEB 1080p" and series["cutoff_name"] == "HDTV-720p"
    assert movie["upgrade_allowed"] and not series["upgrade_allowed"]
    assert movie["min_format_score"] == -1 and movie["cutoff_format_score"] == 12


@pytest.mark.parametrize(
    "bad",
    [
        {"id": 1, "name": "Missing flag"},
        {"id": 1, "upgradeAllowed": False, "name": "Test", "items": [{"quality": "private"}]},
        {"id": 1, "name": "Broken", "upgradeAllowed": True, "cutoff": "private"},
    ],
)
async def test_invalid_profile_is_scoped_to_one_service(arr, bad):
    arr.routes["radarr/qualityprofile"] = [bad]
    arr.routes["sonarr/qualityprofile"] = []
    result = await main.get_quality_profiles()
    assert result.radarr is None and result.sonarr == []
    assert "radarr" in result.errors and "private" not in str(result)


async def test_cutoff_lists_include_only_safe_file_fields(arr):
    file = {
        "id": 123,
        "quality": {"quality": {"id": 4, "name": "HDTV-720p"}},
        "qualityCutoffNotMet": True,
        "size": 123456,
        "path": "/private/path.mkv",
    }
    movie = {
        "id": 11,
        "movieFileId": 123,
        "movieFile": file,
        "title": "Example",
        "qualityProfileId": 6,
    }
    episode = {
        "id": 20,
        "episodeFileId": 123,
        "episodeFile": file,
        "seasonNumber": 0,
        "episodeNumber": 3,
        "seriesId": 6,
        "series": {"id": 6, "title": "Test", "qualityProfileId": 3},
    }
    for service, row in (("radarr", movie), ("sonarr", episode)):
        arr.routes[f"{service}/wanted/cutoff"] = {"page": 2, "totalRecords": 4, "records": [row]}
    result = await main.get_upgrade_candidates(page=2, page_size=1, monitored=False)
    assert result.radarr is not None and result.sonarr is not None
    m, e = result.radarr.items[0], result.sonarr.items[0]
    assert m.quality_profile_id == 6 and e.quality_profile_id == 3
    assert m.file == e.file and m.file is not None
    assert m.file.model_dump() == {
        "file_id": 123,
        "quality": "HDTV-720p",
        "quality_cutoff_not_met": True,
        "size_bytes": 123456,
    }
    assert "private" not in result.model_dump_json()
    params = {"page": "2", "pageSize": "1", "monitored": "false"}
    assert arr.calls == {
        "radarr/wanted/cutoff": params,
        "sonarr/wanted/cutoff": {**params, "includeSeries": "true", "includeEpisodeFile": "true"},
    }


async def test_inconsistent_file_identity_is_not_used_as_upgrade_evidence(arr):
    movie = {"id": 10, "movieFileId": 7, "movieFile": {"id": 9}}
    arr.routes["radarr/wanted/cutoff"] = {"totalRecords": 1, "records": [movie]}
    result = await main.get_upgrade_candidates("radarr")
    assert result.radarr is None and "different media file" in result.errors["radarr"]


async def test_profile_lookup_error_does_not_mask_healthy_library(arr):
    arr.routes["radarr/qualityprofile"] = httpx.Response(401)
    arr.routes["sonarr/qualityprofile"] = [{"id": 3, "name": "HD", "upgradeAllowed": False}]
    result = await main.get_quality_profiles()
    assert result.sonarr and result.sonarr[0].profile_id == 3
    assert "authentication" in result.errors["radarr"]
