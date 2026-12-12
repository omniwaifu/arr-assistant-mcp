"""Launch a packaged MCPB as a desktop client would, outside the bundle directory."""

import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from jsonschema import Draft202012Validator


async def check_bundle(archive: Path) -> None:
    repo = Path(__file__).resolve().parents[1]
    expected_files = {"manifest.json", "README.md", "pyproject.toml", "uv.lock", "LICENSE"}
    expected_files.update(
        path.relative_to(repo).as_posix() for path in (repo / "src/arr_assistant_mcp").glob("*.py")
    )
    with TemporaryDirectory() as temp:
        root = Path(temp) / "Arr Assistant"
        with ZipFile(archive) as bundle:
            # Fail the release if local files slipped into the archive or code is stale.
            if sorted(bundle.namelist()) != sorted(expected_files):
                raise ValueError("Unexpected, duplicate or missing files in desktop bundle.")
            for name in expected_files:
                if bundle.read(name) != (repo / name).read_bytes():
                    raise ValueError(f"Bundle differs from the source tree at {name}.")
            bundle.extractall(root)
        manifest = json.loads((root / "manifest.json").read_text())
        launch = manifest["server"]["mcp_config"]
        args = [arg.replace("${__dirname}", str(root)) for arg in launch["args"]]
        defaults = {k: v.get("default", "") for k, v in manifest["user_config"].items()}
        defaults.update(radarr_url="https://radarr.test", sonarr_url="https://sonarr.test")
        expected = {t["name"] for t in manifest["tools"]}
        writes = {
            "add_movie_by_id",
            "add_show_by_tvdb_id",
            "search_and_add_show",
            "set_monitoring",
            "set_quality_profile",
            "retry_download",
            "search_upgrade",
            "record_snapshot",
            "request_media",
            "review_request",
            "preview_bulk_action",
            "apply_bulk_action",
        }
        for read_only in (False, True):
            settings = (
                defaults
                | {
                    "read_only": True,
                    "sonarr_quality_profile_id": "6",
                    "sonarr_root_folder": "/private-test-root",
                    "confirm_adds": True,
                    "arr_mcp_stalled_hours": "12",
                }
                if read_only
                else defaults
            )
            # Resolve the actual manifest bindings, including the default for read_only.
            values = {f"${{user_config.{k}}}": str(v) for k, v in settings.items()}
            env = {k: values[v] for k, v in launch["env"].items()}
            assert env["RADARR_API_KEY"] == env["SONARR_API_KEY"] == env["JELLYFIN_API_KEY"] == ""
            transport = StdioTransport(
                command=launch["command"],
                args=args,
                cwd=temp,
                env={
                    **env,
                    "ARR_MCP_TRANSPORT": "stdio",
                    "FASTMCP_CHECK_FOR_UPDATES": "off",
                    "UV_PROJECT_ENVIRONMENT": str(root / ".venv"),
                },
                keep_alive=False,
            )
            async with Client(transport, timeout=60) as client:
                assert client.server_info and client.server_info.version == manifest["version"]
                assert {p.name for p in await client.list_prompts()} == {
                    "library_checkup",
                    "request_progress",
                    "watch_tonight",
                }
                tools = await client.list_tools()
                for tool in tools:
                    assert tool.output_schema and tool.annotations
                    assert tool.annotations.read_only_hint is (tool.name not in writes)
                    Draft202012Validator.check_schema(tool.input_schema)
                    Draft202012Validator.check_schema(tool.output_schema)
                names = {t.name for t in tools}
                assert names == (expected - writes if read_only else expected)
                status = (await client.call_tool("test_config", {})).data
                assert status["config_loaded"] and status["read_only"] is read_only
                assert status["confirm_adds"] is read_only and not status["history_enabled"]
                assert status["maintenance_rules"]["stalled_hours"] == (12 if read_only else 24)
                assert status["radarr_quality_profile_id"] == 1
                assert status["sonarr_quality_profile_id"] == (6 if read_only else 1)
                assert status["jellyfin_connectivity"] == "not_configured"
                assert status["sonarr_root_folder_set"] is read_only
                assert "/private-test-root" not in str(status)
                for name in ("radarr", "sonarr"):
                    assert f"{name}_url" not in status and f"{name}_root_folder" not in status
                    assert defaults[f"{name}_url"] not in str(status)
                    assert status[f"{name}_connectivity"] == "no_api_key"
            print(f"Verified {len(tools)} tools from {archive.name} (read_only={read_only})")


if __name__ == "__main__":
    asyncio.run(check_bundle(Path(sys.argv[1])))
