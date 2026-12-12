"""Exercise isolated credentials, strict allowlists and cross-service evidence."""

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from fastmcp import Client

from arr_assistant_mcp import downloads, main, remote
from arr_assistant_mcp.client import ArrError
from arr_assistant_mcp.config import Connection, ServerConfig


@pytest.fixture
def connected(healthy, monkeypatch):
    arr = healthy
    arr.config.prowlarr = Connection("https://media.test/prowlarr", "prowlarr-secret")
    arr.config.qbittorrent = Connection("https://media.test/qbt", "qbt-secret", "qbt-user")
    arr.config.sabnzbd = Connection("https://media.test/sab", "sab-secret")
    arr.optional = {
        "/prowlarr/api/v1/indexer": [
            {
                "id": 1,
                "name": "One",
                "enable": True,
                "protocol": "torrent",
                "fields": [{"value": "private"}],
            },
            {"id": 2, "name": "Two", "enable": False},
            {"id": 3, "name": "Three", "enable": True},
        ],
        "/prowlarr/api/v1/indexerstatus": [
            {"indexerId": 1, "disabledTill": (datetime.now(UTC) + timedelta(hours=1)).isoformat()},
            {"indexerId": 3, "disabledTill": "2022-01-01T00:00:00Z"},
        ],
        "/prowlarr/api/v1/indexerstats": {
            "indexers": [
                {
                    "indexerId": 1,
                    "numberOfQueries": 20,
                    "numberOfFailedQueries": 5,
                    "averageResponseTime": 1234,
                }
            ],
            "hosts": [{"host": "private"}],
        },
        "/qbt/api/v2/auth/login": httpx.Response(
            204, headers={"set-cookie": "QBT_SID_8080=private; Path=/; HttpOnly"}
        ),
        "/qbt/api/v2/auth/logout": httpx.Response(200),
        "/qbt/api/v2/torrents/info": [
            {
                "hash": "private-hash",
                "state": "stalledDL",
                "name": "Demo",
                "progress": 0.5,
                "amount_left": 50,
                "size": 100,
                "dlspeed": 0,
                "eta": 8640000,
                "last_activity": 1710000000,
                "save_path": "private",
                "tracker": "https://secret/",
            },
            {
                "hash": "hidden",
                "state": "forcedDL",
                "name": "Example",
                "progress": 0.01,
                "dlspeed": 32768,
                "eta": 100,
            },
        ],
        "/sab/api": {
            "queue": {
                "slots": [
                    {
                        "nzo_id": "private-nzo",
                        "filename": "Test",
                        "status": "Paused",
                        "mb": "2",
                        "mbleft": "1.5",
                        "percentage": "25",
                        "password": "private",
                    }
                ],
                "paused": True,
                "noofslots_total": 1,
                "kbpersec": "0.0",
                "version": "5",
            }
        },
    }
    arr.remote_calls = []

    async def handle(request: httpx.Request):
        assert request.url.host == "media.test"
        path = request.url.path
        assert path in arr.optional and "secret" not in str(request.url)
        assert "authorization" not in request.headers
        arr.remote_calls.append((path, dict(request.url.params)))
        if path.startswith("/qbt/"):
            assert "X-Api-Key" not in request.headers
            assert request.headers["Referer"] == "https://media.test/qbt/"
            if path.endswith("/login"):
                assert request.method == "POST" and not request.headers.get("Cookie")
                assert parse_qs(request.content.decode()) == {
                    "username": ["qbt-user"],
                    "password": ["qbt-secret"],
                }
            else:
                assert "private" in request.headers["Cookie"]
                if path.endswith("/logout"):
                    assert request.method == "POST" and not request.content
                else:
                    assert request.method == "GET" and request.url.params["filter"] == "incomplete"
        elif path == "/sab/api":
            assert request.method == "POST" and not request.headers.get("Cookie")
            assert "X-Api-Key" not in request.headers
            assert parse_qs(request.content.decode()) == {
                "mode": ["queue"],
                "apikey": ["sab-secret"],
                "output": ["json"],
                "limit": ["201"],
            }
        else:
            assert request.method == "GET" and not request.headers.get("Cookie")
            assert request.headers["X-Api-Key"] == "prowlarr-secret"
        data = arr.optional[path]
        if isinstance(data, Exception):
            raise data
        return data if isinstance(data, httpx.Response) else httpx.Response(200, json=data)

    monkeypatch.setattr(
        remote,
        "isolated_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle), follow_redirects=True),
    )
    return arr


async def test_mcp_client_queue_summaries_exclude_secrets_and_preserve_units(connected):
    async with Client(main.mcp) as mcp:
        res = (await mcp.call_tool("get_download_clients", {"page_size": 1})).structured_content
    assert not res["errors"] and all(k not in str(res) for k in ("secret", "private", "hidden"))
    qbt = res["clients"]["qbittorrent"]
    assert qbt["reported_total"] == 2 and qbt["transfers"]["has_more"]
    item = qbt["transfers"]["items"][0]
    assert (item["state"], item["progress_percent"], item["eta_seconds"]) == ("stalled", 50.0, None)
    assert item["last_activity"] and item["speed_bytes_per_second"] == 0
    sab = res["clients"]["sabnzbd"]
    assert sab["paused"] and not sab["truncated"]
    nzb = sab["transfers"]["items"][0]
    assert nzb["state"] == "paused" and nzb["size_bytes"] == 2 * 1024 * 1024
    assert nzb["remaining_bytes"] == 1572864 and nzb["progress_percent"] == 25
    assert ("/qbt/api/v2/auth/logout", {}) in connected.remote_calls


async def test_indexer_health_is_ranked_and_excludes_settings(connected):
    async with Client(main.mcp) as mcp:
        data = (await mcp.call_tool("get_indexer_health", {})).structured_content
    assert data["enabled"] == 2 and data["backoff"] == 1 and not data["errors"]
    assert "private" not in str(data) and "secret" not in str(data)
    first = data["indexers"]["items"][0]
    assert first["name"] == "One" and first["state"] == "backoff"
    assert first["failed_queries"] == 5 and first["average_response_ms"] == 1234
    assert {i["state"] for i in data["indexers"]["items"]} == {"backoff", "disabled", "enabled"}
    assert set(connected.remote_calls[-1][1]) == {"startDate", "endDate"}


async def test_stall_evidence_requires_unambiguous_download_id_and_respects_opt_out(connected):
    row = {
        "id": 12,
        "title": "Demo",
        "movieId": 5,
        "status": "downloading",
        "downloadId": "PRIVATE-HASH",
    }
    connected.routes["radarr/movie/5"] = {"id": 5, "hasFile": False}
    connected.routes["radarr/queue/details"] = [row]
    connected.routes["radarr/queue"] = {"records": [row], "totalRecords": 1}
    assert (await main.diagnose_media(movie_id=5, include_clients=False)).state == "downloading"
    assert not connected.remote_calls
    diagnosis = await main.diagnose_media(movie_id=5)
    assert diagnosis.state == "stalled" and len(diagnosis.transfers) == 1
    assert "private" not in diagnosis.model_dump_json().lower()
    report = await main.get_library_health()
    assert {f.kind for f in report.findings} == {"stalled", "indexers", "client_paused"}
    assert report.integrations["qbittorrent"]["stalled"] == 1
    stalls = await main.get_stalled_downloads("radarr")
    assert stalls.radarr and stalls.radarr.findings.items[0].reason == "stalled"
    assert stalls.radarr.findings.items[0].transfer
    row["downloadId"] = "different"
    assert (await main.diagnose_media(movie_id=5)).transfers == []
    row["downloadId"] = "private-hash"
    connected.optional["/sab/api"]["queue"]["slots"][0]["nzo_id"] = "private-hash"
    assert not (await main.diagnose_media(movie_id=5)).transfers


async def test_integration_failure_never_erases_arr_findings(connected):
    connected.optional["/qbt/api/v2/torrents/info"] = httpx.ReadTimeout("private")
    connected.optional["/prowlarr/api/v1/indexerstatus"] = httpx.Response(500, text="private")
    connected.optional["/prowlarr/api/v1/indexerstats"] = [{"private": True}]
    connected.routes["sonarr/health"] = [{"type": "error", "message": "No indexers"}]
    data = await main.get_library_health()
    assert data.status == "critical" and any(f.service == "sonarr" for f in data.findings)
    assert set(data.errors) == {"prowlarr.statistics", "prowlarr.status", "qbittorrent"}
    assert "private" not in str(data)
    assert ("/qbt/api/v2/auth/logout", {}) in connected.remote_calls
    assert data.integrations["prowlarr"]["unknown"] == 2
    connected.remote_calls.clear()
    assert not (await main.get_library_health(include_integrations=False)).errors
    assert not connected.remote_calls


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(403, text="private"),
        httpx.Response(302, headers={"Location": "https://other.test/private"}),
        httpx.Response(200, text="Fails."),
        httpx.Response(200, text="Ok."),
        httpx.ConnectError("private"),
    ],
)
async def test_bad_login_does_not_repeat_or_try_another_endpoint(connected, failure):
    connected.optional["/qbt/api/v2/auth/login"] = failure
    report = await main.get_download_clients()
    assert list(report.errors) == ["qbittorrent"] and "sabnzbd" in report.clients
    assert "private" not in str(report)
    assert [p for p, _ in connected.remote_calls if "/qbt" in p] == ["/qbt/api/v2/auth/login"]


async def test_legacy_login_and_bounded_queue(connected, monkeypatch):
    connected.optional["/qbt/api/v2/auth/login"] = httpx.Response(
        200, text="Ok.", headers={"set-cookie": "SID=private; Path=/"}
    )
    monkeypatch.setattr(downloads, "MAX_TRANSFERS", 1)
    report = await main.get_download_clients("qbittorrent")
    q = report.clients["qbittorrent"]
    assert q.truncated and q.reported_total is None and q.transfers.total == 1
    assert not report.errors


@pytest.mark.parametrize(
    "bad",
    [
        {"error": "private"},
        None,
        {"queue": {"slots": [{"private": 1}], "paused": True, "noofslots": 1}},
        {"queue": {"slots": [], "paused": "yes", "noofslots": 1}},
        {"queue": {"slots": [], "paused": True, "noofslots": -1}},
        httpx.Response(200, text="private"),
    ],
)
async def test_bad_sab_response_is_a_partial_error(connected, bad):
    connected.optional["/sab/api"] = bad
    report = await main.get_download_clients()
    assert "sabnzbd" in report.errors and "qbittorrent" in report.clients
    assert "private" not in str(report)


@pytest.mark.parametrize(
    "base",
    [
        "http://",
        "https://abc@secret.test",
        "file:///tmp",
        "https://example.com:0",
        "https://test/path?token=private",
        "http://test/path#fragment",
        "http://bad host",
    ],
)
async def test_optional_clients_reject_malformed_origins(connected, base):
    connected.config.prowlarr = Connection(base, "private")
    with pytest.raises(ArrError, match="base URL"):
        await main.get_indexer_health()
    assert connected.remote_calls == []


async def test_optional_service_defaults_and_explicit_errors(arr):
    with pytest.raises(ArrError, match="Configure"):
        await main.get_download_clients()
    assert "qbittorrent" in (await main.get_download_clients("qbittorrent")).errors
    with pytest.raises(ArrError, match="Configure"):
        await main.get_indexer_health()
    assert not arr.calls


async def test_optional_connection_settings_are_opaque_and_scoped(connected, monkeypatch):
    for name, value in {
        "PROWLARR_URL": "https://media.test/prowlarr/",
        "PROWLARR_API_KEY": "prowlarr-secret",
        "QBITTORRENT_URL": "https://media.test/qbt",
        "QBITTORRENT_USERNAME": "qbt-user",
        "QBITTORRENT_PASSWORD": "qbt-secret",
        "SABNZBD_URL": "https://media.test/sab",
        "SABNZBD_API_KEY": "sab-secret",
        "ARR_MCP_READ_ONLY": "true",
    }.items():
        monkeypatch.setenv(name, value)
    config = ServerConfig.from_env()
    assert (
        config.prowlarr == connected.config.prowlarr
        and config.qbittorrent == connected.config.qbittorrent
    )
    assert config.sabnzbd == connected.config.sabnzbd and "secret" not in repr(config)
    monkeypatch.setattr(main, "config", config)
    status = await main.test_config()
    assert all(
        status[f"{svc}_connectivity"] == "connected"
        for svc in ("prowlarr", "qbittorrent", "sabnzbd")
    )
    assert "secret" not in str(status) and status["read_only"] is True


@pytest.mark.parametrize(
    ("state", "kind"),
    [
        ("missingFiles", "failed"),
        ("pausedDL", "paused"),
        ("queuedDL", "queued"),
        ("checkingDL", "checking"),
        ("future", "other"),
    ],
)
def test_untrusted_numeric_values_are_never_used_for_progress(connected, state, kind):
    row = {
        "state": state,
        "name": "Demo",
        "hash": "private",
        "size": False,
        "progress": "NaN",
        "eta": -1,
        "amount_left": "Infinity",
        "added_on": "invalid",
    }
    t = downloads.transfer("qbittorrent", row, connected.config)
    assert t.state == kind and t.progress_percent is None and t.size_bytes is None
    assert t.eta_seconds is None and t.remaining_bytes is None and t.added_at is None


async def test_sabnzbd_paused_jobs_count_toward_matching_rows(connected):
    # Observed on SABnzbd 5.1 with a paused 512 KiB synthetic job.
    queue = connected.optional["/sab/api"]["queue"]
    queue.update(noofslots_total=0, noofslots=1, mb="0.00", mbleft="0.00")
    queue["slots"][0].update(mb="0.50", mbleft="0.50", percentage="0")
    report = await main.get_download_clients("sabnzbd")
    assert not report.errors
    sab = report.clients["sabnzbd"]
    assert sab.reported_total == 1 and not sab.truncated and sab.paused
    job = sab.transfers.items[0]
    assert job.state == "paused" and job.remaining_bytes == job.size_bytes == 524288
    assert not job.progress_percent
    queue.update(noofslots=201)
    assert (await main.get_download_clients("sabnzbd")).clients["sabnzbd"].truncated
