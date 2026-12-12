"""The same public release and safe prompt templates work in both MCP protocol modes."""

import httpx
import pytest
from fastmcp import Client

from arr_assistant_mcp import __version__, main, prompts
from arr_assistant_mcp.client import ArrError, MediaServerAPI, message_text
from arr_assistant_mcp.config import Connection


@pytest.mark.parametrize("read_only", [True, False])
async def test_config_omits_service_locations_in_both_mcp_representations(arr, read_only, tmp_path):
    arr.config.read_only = read_only
    arr.config.radarr_root_folder = "/private-mount/films"
    arr.config.sonarr_root_folder = ""
    arr.config.state_dir = tmp_path / "private-state"
    arr.routes["radarr/system/status"] = {"version": "7.0"}
    arr.routes["sonarr/system/status"] = httpx.Response(503, text="private-error")
    async with Client(main.create_server(read_only=read_only)) as client:
        response = await client.call_tool("test_config", {})
    data = response.structured_content
    assert data and data["radarr_root_folder_set"] and not data["sonarr_root_folder_set"]
    assert data["radarr_connectivity"] == "connected" and data["sonarr_connectivity"] == "error"
    assert data["read_only"] is read_only and data["history_enabled"]
    for value in (repr(arr.config), str(data), str(response.content)):
        assert all(s not in value for s in ("media.test", "private-", "sensitive-"))
    for name in ("radarr", "sonarr"):
        assert f"{name}_url" not in data and f"{name}_root_folder" not in data


def test_diagnostics_redact_overlapping_credentials_and_password_whitespace(arr):
    arr.config.qbittorrent = Connection(
        "https://media.test/qbt", arr.config.radarr_api_key + "  private suffix", "viewer"
    )
    arr.config.jellyfin_user_id = "12345678-abcd-4455-8888-123456789abc"
    result = message_text(
        f"Check {arr.config.qbittorrent.secret} and {arr.config.jellyfin_user_id}", arr.config
    )
    assert result == "Check [redacted] and [redacted]"


@pytest.mark.parametrize("mode", ["legacy", "auto"])
@pytest.mark.parametrize("read_only", [False, True])
async def test_discover_release_and_render_read_only_prompts(arr, mode, read_only):
    async with Client(main.create_server(read_only=read_only), mode=mode) as c:
        assert c.server_info and c.server_info.version == __version__
        assert c.instructions and "confirm_adds" in c.instructions
        assert {p.name for p in await c.list_prompts()} == {
            "library_checkup",
            "request_progress",
            "watch_tonight",
        }
        for name, args, content in [
            ("library_checkup", {}, "get_maintenance_plan"),
            ("request_progress", {"request_id": "423"}, "trace_request(request_id=423)"),
            ("watch_tonight", {"genre": "Animation"}, '"max_minutes": 120'),
            ("watch_tonight", {"genre": "Drama", "max_minutes": "90"}, '"max_minutes": 90'),
        ]:
            response = await c.get_prompt(name, args)
            assert len(response.messages) == 1 and response.messages[0].role == "user"
            text = response.messages[0].content
            assert text.type == "text" and content in text.text
        assert not arr.calls


@pytest.mark.parametrize("value", ["", "0", "-2", "12\n3", "1.5", "001", "2147483648", "One"])
def test_request_prompt_requires_a_single_valid_id(value):
    with pytest.raises(ValueError):
        prompts.request_progress(value)


@pytest.mark.parametrize(
    "genre,limit",
    [
        ("Animation", "0"),
        ("Adventure", "1441"),
        ("Drama", "1.5"),
        ("A|B", "12"),
        (" ", "95"),
        ("A\nB", "45"),
    ],
)
def test_watch_prompt_bounds(genre, limit):
    with pytest.raises(ValueError):
        prompts.watch_tonight(genre, limit)


async def test_shared_hosts_do_not_transfer_cookies_or_ambient_headers(arr):
    arr.config.jellyfin_url = "https://media.test/jellyfin"
    arr.config.jellyfin_api_key = "sensitive-jellyfin-key"
    requests = []

    def handle(req):
        requests.append(req.url.path)
        assert req.url.host == "media.test" and "Cookie" not in req.headers
        if req.url.path.startswith("/jellyfin"):
            assert "X-Api-Key" not in req.headers
            assert "sensitive-jellyfin-key" in req.headers["Authorization"]
            data = {"Items": [], "TotalRecordCount": 0}
        else:
            assert "Authorization" not in req.headers
            assert req.headers["X-Api-Key"] == arr.config.api_key(req.url.path.split("/")[1])
            data = [] if req.url.path.endswith("series") else {"version": "1"}
        return httpx.Response(200, headers={"set-cookie": "SID=private; Path=/"}, json=data)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle),
        headers={"Authorization": "hidden", "X-Api-Key": "hidden"},
        cookies={"user": "hidden"},
        auth=("dummy", "dummy"),
    ) as transport:
        api = MediaServerAPI(arr.config, transport)
        await api.get_object("radarr", "system/status")
        assert [r async for r in api.collection("sonarr", "series")] == []
        await api.jellyfin_items(limit=1)
        await api.get_object("sonarr", "system/status")
    assert len(requests) == 4


async def test_no_redirects_for_array_reads_single_reads_or_writes(arr):
    calls = []

    def handle(req):
        assert req.url.host == "media.test"
        calls.append(req.method)
        return httpx.Response(307, headers={"Location": "https://other.test/"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), follow_redirects=True
    ) as transport:
        api = MediaServerAPI(arr.config, transport)
        with pytest.raises(ArrError, match="HTTP 307"):
            await api.get_object("radarr", "system/status")
        with pytest.raises(ArrError, match="HTTP 307"):
            _ = [r async for r in api.collection("sonarr", "series")]
        assert (await api.add_movie_to_radarr(3, "Test", "/movies")).status == "unconfirmed"
    assert calls == ["GET", "GET", "POST"]


@pytest.mark.parametrize(
    "value",
    [
        "https://user:secret@media.test/",
        "file:///media",
        "https://media.test:99999/",
        "https://[bad",
        "https://media.test?key=secret",
        "https://media.test/#secret",
        "https://media.test/\nradarr",
        "https://media.test\\radarr",
    ],
)
async def test_invalid_service_urls_fail_independently_without_sending_a_key(arr, value):
    arr.config.radarr_url = value
    arr.routes["sonarr/system/status"] = {"version": "4.0"}
    result = await main.get_server_status()
    assert result["radarr"]["status"] == "error" and result["sonarr"]["status"] == "connected"
    assert "secret" not in str(result) and not any(p.startswith("radarr") for p in arr.calls)


async def test_server_status_excludes_machine_details_and_unexpected_fields(arr):
    for s in ("radarr", "sonarr"):
        arr.routes[s + "/system/status"] = {
            "appName": s,
            "version": "7.2.1",
            "branch": "stable",
            "isDocker": True,
            "instanceName": "private label",
            "appData": "/private",
            "startupPath": "/private",
            "osVersion": "private",
            "authentication": "private",
            "buildTime": {"secret": "private"},
            "unknown": {"token": "private"},
        }
    result = await main.get_server_status()
    assert "private" not in str(result)
    assert result["radarr"]["data"] == {
        "appName": "radarr",
        "version": "7.2.1",
        "branch": "stable",
        "isDocker": True,
    }
    arr.config.radarr_api_key = "private\n"
    assert (await main.get_server_status())["radarr"]["status"] == "error"


def test_documented_configuration_and_entry_points_stay_in_sync():
    import json
    import re
    import tomllib
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    manifest = json.loads((root / "manifest.json").read_text())
    project = tomllib.loads((root / "pyproject.toml").read_text())
    docs = (root / "README.md").read_text()
    env = set(re.findall(r"^([A-Z_0-9]+)=", (root / ".env.example").read_text(), re.MULTILINE))
    http_only = {
        "ARR_MCP_" + k
        for k in ("TRANSPORT", "HOST", "PORT", "TOKEN", "BIND_ADDRESS", "ALLOWED_HOSTS")
    }
    assert env - http_only == manifest["server"]["mcp_config"]["env"].keys()
    assert project["project"]["scripts"]["arr-assistant-mcp"] == "arr_assistant_mcp.__main__:cli"
    assert all(key in docs for key in env)
    assert all(tool["name"] in docs for tool in manifest["tools"])
    assert manifest["prompts_generated"] is True
    assert f"[{len(manifest['tools'])} tools]" in docs
    assert (root / "compose.history.yaml").is_file()
    compose = (root / "compose.yaml").read_text()
    for key in env - http_only - {"ARR_MCP_STATE_DIR"}:
        assert f"      {key}:" in compose
    assert "ARR_MCP_STATE_DIR" not in compose
