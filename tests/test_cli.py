import json
from pathlib import Path

import httpx
import pytest

from arr_assistant_mcp import __version__, main, state
from arr_assistant_mcp.__main__ import _inspect, cli
from arr_assistant_mcp.config import ServerConfig


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch):
    previous = main.config, main.mcp
    monkeypatch.setenv("RADARR_URL", "https://media.test/radarr")
    monkeypatch.setenv("RADARR_API_KEY", "sensitive-radarr-key")
    monkeypatch.setenv("SONARR_URL", "https://media.test/sonarr")
    monkeypatch.setenv("SONARR_API_KEY", "sensitive-sonarr-key")
    yield
    main.config, main.mcp = previous


def test_version_does_not_load_credentials_or_start_a_transport(monkeypatch, capsys):
    monkeypatch.setenv("ARR_MCP_READ_ONLY", "bad")
    with pytest.raises(SystemExit) as exit_info:
        cli(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out == f"arr-assistant-mcp {__version__}\n"


def test_no_arguments_starts_the_server(monkeypatch):
    started = []
    monkeypatch.setattr(main, "main", lambda: started.append(True))
    assert cli([]) == 0 and started == [True]


@pytest.mark.parametrize("args", [["--check", "--snapshot"], ["--snap"], ["--api-key"]])
def test_unrecognized_flags_do_not_start_a_server(args):
    with pytest.raises(SystemExit) as exc:
        cli(args)
    assert exc.value.code == 2


def test_check_does_not_infer_a_working_service_from_absent_configuration(
    settings, monkeypatch, capsys
):
    monkeypatch.delenv("RADARR_API_KEY")
    monkeypatch.delenv("SONARR_API_KEY")
    assert cli(["--check"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["services"]["radarr"] == "no_api_key"
    assert result["services"]["jellyfin"] == "not_configured"


async def test_check_has_actionable_exit_codes_without_public_settings(arr, settings, capsys):
    arr.routes.update(
        {"radarr/system/status": {"version": "7"}, "sonarr/system/status": {"version": "4"}}
    )
    assert await _inspect(False) == 0
    text = capsys.readouterr().out
    assert all(secret not in text for secret in ["sensitive", "media.test", "version_hidden"])
    assert json.loads(text)["services"]["radarr"] == "connected"
    arr.routes["sonarr/system/status"] = httpx.Response(503, text="private")
    assert await _inspect(False) == 1
    assert json.loads(capsys.readouterr().out)["services"]["sonarr"] == "error"


def test_snapshot_requires_enabled_writable_storage(settings, tmp_path, monkeypatch, capsys):
    assert cli(["--snapshot"]) == 2
    assert "ARR_MCP_STATE_DIR" in capsys.readouterr().err
    monkeypatch.setenv("ARR_MCP_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ARR_MCP_READ_ONLY", "true")
    assert cli(["--snapshot"]) == 2 and not list(tmp_path.iterdir())
    assert "read-only" in capsys.readouterr().err


async def test_single_snapshot_partial_outcome_and_no_service_mutations(
    healthy, settings, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("ARR_MCP_STATE_DIR", str(tmp_path))
    assert await _inspect(True) == 0
    assert json.loads(capsys.readouterr().out)["recorded"] == ["radarr", "sonarr"]
    assert state.location(ServerConfig.from_env()) == Path(tmp_path) / state.DATABASE
    assert state.location(ServerConfig.from_env()).exists()
    healthy.routes["sonarr/diskspace"] = httpx.Response(503)
    assert await _inspect(True) == 1
    report = json.loads(capsys.readouterr().out)
    assert "sonarr.disks" in report["errors"]
