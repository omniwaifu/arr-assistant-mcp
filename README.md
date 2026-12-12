# Arr Assistant MCP

Follow a request from Seerr through Radarr or Sonarr to the download client and the
Jellyfin library. Find missing episodes, explain a blocked import, check free space or
pick a movie that's already available to a viewer.

| Ask your assistant | Start with |
| --- | --- |
| “What needs attention today?” | [Maintenance plan and storage forecasts](#maintenance-and-history) |
| “What happened to request 402?” | [Follow a Seerr request](#seerr-requests) |
| “Why is the latest episode missing?” | [Diagnose an episode](#where-is-my-episode) |
| “Sonarr imported it. Can my viewer see it?” | [Check Jellyfin](#check-jellyfin) |
| “Find three animated movies under two hours.” | [Pick something to watch](#pick-something-to-watch) |
| “Which files fall below my cutoff?” | [Quality and monitoring](#quality-and-monitoring) |

Version 1.0.0 provides [44 tools](#tools) and three prompts over local stdio or authenticated
Streamable HTTP. Jellyfin, Seerr, Prowlarr, qBittorrent, SABnzbd and local history are optional.

## Choose access

**Start with read-only mode** when you only need to inspect services. Set the options in the
desktop bundle or use these environment variables. Restart the server and reconnect your client
after changing them. Check `test_config()` to see the active settings and connections.

| Access | Settings | Behavior |
| --- | --- | --- |
| Read-only | `ARR_MCP_READ_ONLY=true` | 32 tools. Hides all twelve write-capable tools, including local snapshots. |
| Confirm media changes | `ARR_MCP_CONFIRM_ADDS=true` with read-only off | Preview each add, edit, targeted search or request. Local snapshots write immediately when explicitly called. |
| Default | Both settings off | Preserves immediate adds for existing clients. Edits, targeted searches and Seerr changes still require confirmation. |

[Confirmation](#confirm-a-change) is a safeguard against mistakes. A client with write
access can perform both steps. Use read-only mode for callers who should only inspect
the library. All clients share the configured accounts and viewer scope.

### What a connected client can see

`test_config()` reports connection status, permissions and defaults. In 1.0 it omits
service URLs and replaces the Radarr and Sonarr root paths with `radarr_root_folder_set`
and `sonarr_root_folder_set`. Use `--check` for a smaller connectivity report.

**Read-only clients can still see private library information.** Tools can return titles,
queue and service messages, server versions, disk paths and labels. In writable mode an
add preview shows the destination folder so you can verify it. Only connect clients you
trust with this information. Check what your client sends to its model provider and review
tool output before sharing it. Keep your local `.env` file and history directory private.

## Setup

### Desktop bundle

Open the versioned `.mcpb` file in Claude Desktop and enter your service settings. The
bundle uses [uv](https://docs.astral.sh/uv/) to run the locked Python project, so make
`uv` available to the desktop app. See [Build an MCP bundle](#build-an-mcp-bundle) for a
local build. For a remote server, use [Docker](#docker--remote-mcp-server).

### Installed command

Install the built wheel with Python 3.12 or newer. Run the command from a terminal with
the service settings in its environment. The server does not automatically load a local
`.env` file.

```bash
uv tool install ./dist/arr_assistant_mcp-1.0.0-py3-none-any.whl
arr-assistant-mcp --version
arr-assistant-mcp --check
```

With no arguments, `arr-assistant-mcp` starts the server. The equivalent Python entry
point is `python -m arr_assistant_mcp`. Use the installed command as the executable for a
stdio client. Keep the service credentials in its environment.

- `--check` reports service connectivity as JSON without URLs or credentials. It exits
  with code 1 if a configured service fails or nothing connects. It does not start the
  HTTP listener or test an MCP client's bearer token.
- `--snapshot` saves one [local reading](#maintenance-and-history) and exits. It returns
  code 1 for partial or missing results. Both commands return code 2 for configuration
  errors. Run `--snapshot` with only a trusted local environment that allows writing.

### Development checkout

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/omniwaifu/arr-assistant-mcp.git
cd arr-assistant-mcp
uv sync --group dev
```

## Run From Source

Add this to your `claude_desktop_config.json` to run the checked-out project directly:

```json
{
  "mcpServers": {
    "arr-assistant": {
      "command": "uv",
      "args": [
        "run",
        "--locked",
        "--no-dev",
        "--directory",
        "/path/to/arr-assistant-mcp",
        "src/arr_assistant_mcp/main.py"
      ],
      "env": {
        "RADARR_URL": "https://radarr.example.com",
        "RADARR_API_KEY": "your-radarr-api-key",
        "SONARR_URL": "https://sonarr.example.com",
        "SONARR_API_KEY": "your-sonarr-api-key",
        "ARR_MCP_READ_ONLY": "true",
        "QUALITY_PROFILE_ID": "1",
        "RADARR_ROOT_FOLDER": "/storage/movies",
        "SONARR_ROOT_FOLDER": "/storage/shows"
      }
    }
  }
}
```

Trailing slashes in `RADARR_URL` and `SONARR_URL` are normalized automatically. API keys are
required for the corresponding service. Pass keys through your MCP client or local environment
and keep them out of Git. Prefer HTTPS because Arr API keys are sent with every request. The
server logs a warning when using plain HTTP outside loopback. Use plain HTTP only on networks
you trust.

## Docker / Remote MCP Server

Run this on your media server or VPS. Desktop clients connect to its Streamable HTTP endpoint
at `/mcp`. Service API keys stay on the server. HTTP mode requires a separate shared bearer token,
including on a private network. Everyone holding that token can use all enabled tools and see
the same library data, mount paths and queue messages. Writes are enabled by default. Read-only
mode applies to the entire deployment. Keep the token private in either mode.

```bash
cp .env.example .env
openssl rand -hex 32
# Edit .env: paste the generated value into ARR_MCP_TOKEN and configure the Arr URLs/API keys.
docker compose up -d --build
docker compose ps
docker compose run --rm arr-assistant --check
```

The image runs as a non-root user with locked runtime dependencies. Compose uses a read-only
container filesystem and publishes `127.0.0.1:8000` by default. The filesystem setting is
independent of `ARR_MCP_READ_ONLY`. The default setup needs no media mounts or persistent volumes.
[Optional history](#maintenance-and-history) uses one private data volume.
`/healthz` checks process liveness without contacting Arr or returning configuration.
Inspect startup failures with `docker compose logs arr-assistant`.

### Networking

- **SSH tunnel:** Leave the default loopback binding. On your desktop run
  `ssh -N -L 8000:127.0.0.1:8000 user@media-server`, then connect to
  `http://127.0.0.1:8000/mcp` with the bearer token.
- **Direct LAN/VPN:** Set `ARR_MCP_BIND_ADDRESS` to your server's LAN/VPN IP and add that IP
  or hostname to `ARR_MCP_ALLOWED_HOSTS`. For example, `192.168.1.50` for both settings makes
  the endpoint `http://192.168.1.50:8000/mcp`. Plain HTTP exposes the token to that network;
  use HTTPS or an SSH tunnel where the network is not trusted.
- **VPS / HTTPS:** Put a TLS reverse proxy in front of the loopback-published port and add
  the public hostname (e.g. `mcp.example.com`) to `ARR_MCP_ALLOWED_HOSTS`. Preserve the
  `Host` and `Authorization` headers and forward `/mcp` without rewriting its path. Keep the
  backend port private. Clients connect to `https://mcp.example.com/mcp`.
- **Alongside Arr in Compose:** Add the `arr-assistant` service to your existing Compose
  project, or attach it to the same Docker network. Use `RADARR_URL=http://radarr:7878` and
  `SONARR_URL=http://sonarr:8989`, substituting your service names. With a separate Compose
  project, use reachable server addresses or explicitly join the existing external network.

Inside the container, `localhost` refers to the assistant container, not your host or the Arr
containers. Root folders such as `/movies` are paths **as seen by Radarr/Sonarr**. You do not
need to mount those paths into this container.

### Connect Desktop Clients

Clients need Streamable HTTP support and the ability to supply
`Authorization: Bearer <ARR_MCP_TOKEN>`. Use the same token configured on the server, and
replace the URL in these examples with your LAN, tunnel, or HTTPS address.

For [Codex](https://developers.openai.com/codex/mcp), add this to `~/.codex/config.toml`:

```toml
[mcp_servers.arr-assistant]
url = "http://127.0.0.1:8000/mcp"
bearer_token_env_var = "ARR_MCP_TOKEN"
```

Make `ARR_MCP_TOKEN` available in the environment of the desktop/CLI process before starting
Codex. It is the client token, not a Radarr or Sonarr API key.

For [Claude Code](https://code.claude.com/docs/en/mcp), merge this into `.mcp.json`:

```json
{
  "mcpServers": {
    "arr-assistant": {
      "type": "http",
      "url": "http://127.0.0.1:8000/mcp",
      "headers": {
        "Authorization": "Bearer ${ARR_MCP_TOKEN}"
      }
    }
  }
}
```

Set `ARR_MCP_TOKEN` in Claude Code's environment before launching it. Other clients can use
the same URL/header pair. This server uses a pre-shared token, not an OAuth browser login;
clients that require OAuth or only support stdio need a compatible bridge, or can keep using
the local source/MCPB installation below. Cloud-hosted connectors also need a reachable endpoint;
they cannot connect directly to your desktop's SSH tunnel or a private LAN address.

### HTTP From Source

```bash
ARR_MCP_TRANSPORT=http ARR_MCP_TOKEN="your-generated-token-at-least-32-characters" \
  uv run --locked --no-dev python -m arr_assistant_mcp.main
```

Also supply your Arr environment variables. Source runs do not automatically load `.env`;
Compose reads it for interpolation. Keep local `.env` files private and out of Git.

| Variable | Default | Purpose |
| --- | --- | --- |
| `ARR_MCP_READ_ONLY` | `false` | Hide write-capable tools and block library and local state changes. |
| `ARR_MCP_CONFIRM_ADDS` | `false` | Require [confirmation for Arr adds](#catalog-configuration-and-adds) in writable mode. Both flags accept `true`, `false`, `1` or `0`. |
| `ARR_MCP_TRANSPORT` | `stdio` (`http` in image) | Select stdio or Streamable HTTP |
| `ARR_MCP_HOST` | `127.0.0.1` (`0.0.0.0` in image) | HTTP listen address |
| `ARR_MCP_PORT` | `8000` | Source listen port / Compose published port |
| `ARR_MCP_TOKEN` | None; required for HTTP | Random bearer token, at least 32 characters |
| `ARR_MCP_ALLOWED_HOSTS` | Loopback hosts | Extra accepted Host header names/IPs, comma-separated |
| `ARR_MCP_BIND_ADDRESS` | `127.0.0.1` | Compose host-side published address |

Allowed hosts omit schemes, paths, and ports. Host validation and browser Origin validation
are enabled. A `421` response usually means the client-facing hostname/IP needs to be added
to `ARR_MCP_ALLOWED_HOSTS`. A `401` means the bearer token is missing or incorrect. HTTP uses
stateless MCP sessions. Clients share the configured libraries and the server process holds
pending confirmations and short cooldowns in memory. Rotate the shared token
by changing it on the server, recreating the container, and updating clients.

## Build An MCP Bundle

Build the desktop bundle, check its contents against the source tree and verify that it
launches from an unrelated working directory.

```bash
npm ci --prefix .github/mcpb-tooling --ignore-scripts
npm audit --prefix .github/mcpb-tooling --audit-level=moderate
npm test --prefix .github/mcpb-tooling
npm exec --prefix .github/mcpb-tooling -- mcpb validate manifest.json
npm exec --prefix .github/mcpb-tooling -- mcpb pack . arr-assistant-mcp.mcpb
uv run --locked python scripts/test-bundle.py arr-assistant-mcp.mcpb
```

Open the resulting `.mcpb` file in Claude Desktop to install it.

The tooling pins Zod 4.6.6 to address
[GHSA-mrhx-c7xc-m3w5](https://github.com/advisories/GHSA-mrhx-c7xc-m3w5), since MCPB 2.1.2
still requests Zod 3. The tooling tests check our manifest's validation behavior with this
override. Revisit the override when MCPB updates its dependency.

## Configuration Notes

- Find each **Arr API key** under Settings → General → Security → API Key.
- Run `get_quality_profiles()` for profile IDs on each server. For new titles,
  the `quality_profile_id` in a tool call takes priority over `RADARR_QUALITY_PROFILE_ID`
  or `SONARR_QUALITY_PROFILE_ID`. Leave these two settings blank to use the shared
  `QUALITY_PROFILE_ID`, which defaults to 1.
- Leave **root folders** blank to use the first valid path reported by each service.
  Automatic selection skips folders that Arr marks as inaccessible.
  A folder passed to an add tool takes precedence over the configured default.
- [Jellyfin](#check-jellyfin) is optional. Leave all three Jellyfin settings blank to use
  Arr alone. Jellyfin tools stay discoverable and explain which settings they need.

## Tools

### Built-in prompts

Clients that support MCP prompts can start with `library_checkup`, `request_progress`
or `watch_tonight`. They work in either access mode. Rendering a prompt reads no service
data. The client decides whether to run the suggested read-only tools.

- `library_checkup` asks for up to three priorities, including any important unknowns.
- `request_progress(request_id="402")` asks for request, queue and library evidence.
- `watch_tonight(genre="Animation", max_minutes="120")` asks for up to three films. The
  runtime limit defaults to two hours.

### Inspect a library

| Tool | What it returns |
| --- | --- |
| `search_library(query, service="all", year=None)` | Local movies and series, including Arr IDs, monitoring status and file information. Matches titles, original titles, aliases and translations. |
| `get_series_details(series_id, season_number=None, missing_only=False)` | Season totals and a page of Sonarr episodes with local IDs, file status, air times and absolute episode numbers when available. Season 0 selects specials. |
| `get_download_queue(service="all")` | Downloads and unmatched queue items with progress, ETA, import state and warning messages. Unknown sizes give no percentage. |
| `get_missing_media(service="all", monitored=True)` | Each service's wanted/missing list. Set `monitored=False` to select only unmonitored items. |
| `get_upcoming(days=7, service="all", start=None, include_unmonitored=False)` | Episode airings and individual cinema, digital and physical releases for 1–31 whole UTC days. The optional `start` date uses `YYYY-MM-DD`. |
| `get_disk_space(service="all")` | Free and total bytes per mount. The same disk may appear under both services. |
| `diagnose_media(...)` | File status, up to five matching queue entries and five recent history events, optional Jellyfin visibility, a summary and a suggested next step. |

Multi-service tools accept `service="radarr"`, `"sonarr"` or `"all"`. Results are grouped
under `radarr` and `sonarr`. Check `errors` before concluding that a library is empty. A failure
in one service leaves the other service's results available.

Search, series episodes, queue, missing items, upgrades and calendar events accept `page` (from 1) and
`page_size` (1–50). Each page reports `items`, `total` and `has_more`. Paging applies independently
to each service. Season totals cover the whole selected season or series, even when
`missing_only=True` filters the episode list.

### Where is my episode?

Ask your MCP client **“Why is the latest episode of Frieren missing?”** A client can use the
following tool calls. The local IDs in this example are illustrative.

```text
search_library(query="Frieren", service="sonarr")
diagnose_media(series_id=21)
get_series_details(series_id=21, season_number=1, missing_only=True)
diagnose_media(series_id=21, season_number=1, episode_number=7)
```

Use exactly one local `movie_id`, `episode_id` or `series_id` for diagnosis. With a series ID
alone, the tool checks the latest regular episode with a confirmed past air time. Specify
a season to narrow the selection, or both numbers to check a particular episode. The
`missing` state requires a monitored series and episode, a past air time and no file.

A download can reach 100% and still be missing from the library. For example, when Sonarr
reports `importPending` with a warning that no files are eligible for import, the tool returns
`import_warning` and suggests checking the completed download folder for a supported file.
A blocked import, a paused download and an unaired episode each have distinct diagnoses.

When Arr reports no file and no matching activity, the tool leaves the cause unconfirmed.
Queue, history or optional Jellyfin failures appear in `errors`. Diagnosis never retries
downloads or changes monitoring. To skip Jellyfin, pass `include_jellyfin=False`.

### Check a movie before adding it

```text
search_movies(title="The Matrix")
search_library(query="tmdb:603")
diagnose_media(movie_id=11)
```

Use `tmdb:<id>` for Radarr or `tvdb:<id>` for Sonarr to check a known external ID directly.
Use the local ID from the matching library result for follow-up calls. Title searches scan the
selected libraries. The server streams unpaged library, episode and calendar arrays with
a 128 MiB decoded limit per response and rejects oversized individual records. Other responses
are limited to 4 MiB. Requesting a smaller page limits the output, though the server still
scans each selected library for title matches.

### Quality and monitoring

Use **local Arr IDs** from `search_library`, `get_series_details` or a wanted list. A TMDb,
TVDB or Jellyfin ID can point to a different item if used as an Arr ID.

| Tool | Behavior |
| --- | --- |
| `get_quality_profiles(service="all")` | List each service's profile IDs, allowed qualities, upgrade settings, cutoffs and format score thresholds. |
| `get_upgrade_candidates(service="all", monitored=True)` | Read Arr's cutoff-unmet lists with the current file quality and profile ID. Set `monitored=False` for unmonitored items only. |
| `get_command_status(service, command_id)` | Look up a command receipt on `"radarr"` or `"sonarr"`, including status, result and timestamps. |
| `set_monitoring(monitored, ...)` | Preview a change for one movie, series or episode. Changing the series leaves individual episode choices intact. |
| `set_quality_profile(quality_profile_id, ...)` | Preview a change for one movie or an entire series. The profile must exist on that service. |
| `retry_download(...)` | Preview one fresh automatic search for a missing movie or episode. Existing downloads stay in the queue. The tool never removes or blocklists a release. |
| `search_upgrade(...)` | Preview one automatic search for an existing file below cutoff. **Arr may replace the file with a new download.** |

Monitoring and profile changes do not start a search. For example, to review a movie's
quality, look up profiles and candidates first. Use the returned IDs in place of these examples.

```text
get_quality_profiles(service="radarr")
get_upgrade_candidates(service="radarr")
set_quality_profile(movie_id=11, quality_profile_id=6)
```

Both search tools accept one `movie_id` or `episode_id`. The target must be monitored and
available in Radarr or already aired in Sonarr. The parent series must also be monitored.
Upgrade searches require an identified file below cutoff and a profile that allows upgrades.
Both tools check the queue and active commands before offering a preview and again at confirmation.
An accepted or uncertain search blocks another search for that item for 60 seconds.

### Confirm a change

The same steps apply to `set_monitoring`, `set_quality_profile`, `retry_download` and `search_upgrade`.

1. Call the tool without `confirmation_token`. A `preview` contains the target, proposed action,
   impact and a single-use token. No write has been sent. An `unchanged` or `blocked` result
   explains why there is nothing to confirm.
2. Show the preview and wait for the user's approval. Repeat the same tool and arguments with
   the returned token within five minutes. The server reads the target again and rejects stale
   previews. After a blocked attempt, start with a fresh preview. Confirming one preview also
   retires identical pending previews.
3. An `applied` edit includes the updated record verified with Arr. A `submitted` search returns
   a command receipt. Use its `service` and `command_id` to check progress. Even a completed
   search may find zero releases. If the result is `unconfirmed`, inspect Arr before trying again.

```text
diagnose_media(episode_id=32)
retry_download(episode_id=32)
# Only after approval, use the token from the preview.
retry_download(episode_id=32, confirmation_token="<returned token>")
# Use the command ID from the submitted search.
get_command_status(service="sonarr", command_id=123)
get_download_queue(service="sonarr")
```

Confirmation helps prevent accidental changes. A client with write access can perform both
steps itself. Use read-only mode to prevent changes. Previews and cooldowns live in one
server process and reset on restart. Send both calls to the same process.

### Check Jellyfin

For library checks, configure the desktop bundle, your MCP client's environment or Compose
with a Jellyfin base URL and its own API key. Include the path prefix if you use one.

```dotenv
JELLYFIN_URL=https://media.example.com/jellyfin
JELLYFIN_API_KEY=your-jellyfin-api-key
JELLYFIN_USER_ID=
```

Set `JELLYFIN_USER_ID` to a viewer's UUID to limit all Jellyfin lookups to that viewer's
libraries. Leaving it blank gives server-wide results. All MCP clients share that choice.
It only affects Jellyfin lookups. Arr tools continue to expose the configured Arr libraries.

| Tool | Behavior |
| --- | --- |
| `search_jellyfin(query, media_type="all", year=None)` | Search titles, optionally filtering by `"movie"`, `"series"` or `"episode"`. Returns Jellyfin IDs and available provider IDs. |
| `check_jellyfin(...)` | Check one local Arr `movie_id`, `series_id` or `episode_id` against the Jellyfin listing. |

For example, `check_jellyfin(episode_id=31)` verifies the series TVDB ID, then looks in the
season for the episode TVDB ID or compatible episode numbering. Movies use TMDb IDs. Titles
and a fallback production year narrow the search, with up to 100 candidates per query.
Check `truncated` to see whether more results existed.

An `indexed` item is visible in the configured scope. A `placeholder` is a virtual or missing
item. Metadata gaps or incomplete results can produce `unverified`, and duplicate matches
produce `ambiguous`. A `no_match` result means no matching entry was found in the results
checked. If Arr reports a file, check library folders, scan status, metadata and viewer access.
These checks read listings only. They never start playback, change Jellyfin or return watch history.

### Library health and audits

Start with `get_library_health()` to see which problems affect the most titles. The report
groups similar symptoms and lists a few affected IDs. Check the per-service queue and
wanted totals, `errors` and `truncated` before drawing conclusions. A failure in the last
24 hours may have been followed by a successful import.

| Tool | Behavior |
| --- | --- |
| `get_library_health(service="all")` | Prioritize import problems, service warnings, recent failures and low disk space. Defaults to 10% free and a queue age of 24 hours. |
| `get_stalled_downloads(service="all", older_than_hours=24)` | Page through blocked, failed, paused and long-running entries among the first 200 queue rows per service. Age alone does not establish inactivity. |
| `audit_monitoring(service="all", series_id=None)` | Review available unmonitored movies without files, empty unmonitored shows and season differences. Pass a Sonarr series ID for episode-level checks. |
| `audit_jellyfin(service="all", page=1, page_size=10)` | Compare movies and series with files to Jellyfin in local ID order. Counts cover the current page of 1–20 titles per service. |
| `audit_episode_mapping(series_id, season_number=None)` | Compare one page of Sonarr episodes against up to 2,000 Jellyfin episodes, including specials and multi-episode files. |
| `explain_release_rejections(movie_id=None, episode_id=None)` | Run one interactive lookup, summarize rejection reasons and page through the results. This may use indexer quota. It never grabs a release. |

For anime, use `audit_episode_mapping(series_id=21)` to spot TVDB IDs that appear under
different numbers. An absolute number alone is only a clue. A gap of at least 45 days
between consecutive episodes of the same regular season on the page is marked as a possible
cour break. It can also be a production delay. Use season 0 to review specials.

### Confirm a batch

| Tool | Behavior |
| --- | --- |
| `preview_bulk_action(operation, targets, monitored=None, quality_profile_id=None)` | Review one of the four guarded operations for 1–10 distinct local targets. Each target names exactly one local ID. |
| `apply_bulk_action(confirmation_token)` | After approval, apply only the eligible previewed items. Returns individual outcomes including command receipts. |

```text
preview_bulk_action(operation="set_monitoring", targets=[{"episode_id": 31}, {"episode_id": 32}], monitored=True)
# Review every target and wait for approval before continuing.
apply_bulk_action(confirmation_token="<returned token>")
```

Use one service per profile change. Review series and episode changes separately. Batch
approval expires within five minutes. Every target gets fresh checks. Blocked or unchanged
items are excluded, even if they later become eligible. The operations run individually and
have no rollback. Inspect partial results and check Arr after an interruption.

### Optional download clients and indexers

Each connection is optional. Supply the base URL including any reverse proxy prefix.
Leave a service's settings blank to skip it. Use HTTPS, and treat access to this MCP
server as access to the names and status of transfers in the configured accounts.

| Service | Settings |
| --- | --- |
| Prowlarr | `PROWLARR_URL` and `PROWLARR_API_KEY` |
| qBittorrent | `QBITTORRENT_URL`, `QBITTORRENT_USERNAME` and `QBITTORRENT_PASSWORD` for its Web UI |
| SABnzbd | `SABNZBD_URL` and `SABNZBD_API_KEY` for its queue |

| Tool | Behavior |
| --- | --- |
| `get_indexer_health(days=7)` | Prowlarr availability, temporary backoff, recent failures and query times over 1–90 days. It never runs test searches. |
| `get_download_clients(client="all")` | Page through the first 200 incomplete qBittorrent transfers or SABnzbd queue entries per client. Select `"qbittorrent"` or `"sabnzbd"` for one account. |

Both tools are read-only. qBittorrent login and logout use POST, and SABnzbd uses a
read-only queue form so its API key stays out of the URL. No tool pauses, resumes,
removes or adds client transfers directly.

`diagnose_media` and `get_stalled_downloads` match client transfers by download ID only.
Results omit the IDs. Use `include_clients=False` to skip these lookups or
`get_library_health(include_integrations=False)` for Arr alone. Check `truncated` before
concluding that the queue is empty. A transfer state of `stalled` comes from the client.

### Pick something to watch

Use `recommend_media(genres=["Animation", "Adventure"], max_minutes=100)` for picks already
in Jellyfin. For similar titles, pass a movie or series ID from `search_jellyfin` as
`like_item_id`. You can combine both inputs. At least one supplied genre must match.
Use `media_type="movie"` or `"series"` to narrow the results. Each pick explains the match.

The tool ranks up to 400 candidates by favorite genres, genres shared with the seed and
community rating. It excludes placeholders, the seed and titles without a known runtime
when a time limit is set. `limit` defaults to five and accepts 1–20. Check `truncated` for a
partial scan. Set `unplayed_only=True` to check the played flag for the configured
`JELLYFIN_USER_ID`. Unknown play status is excluded. No play history is returned or saved.

### Seerr requests

Set `SEERR_URL` and `SEERR_API_KEY` to use an existing Seerr server. All MCP clients share
its access. Use a trusted deployment. A Jellyfin viewer restriction does not filter Seerr.
Request results omit requester profiles and routing details. Request status and library
availability are reported separately, including the requested quality tier.

| Tool | Behavior |
| --- | --- |
| `search_request_catalog(query, page=1)` | Find movie and TV TMDb IDs and availability at both quality tiers. |
| `get_requests(status="all", media_type="all")` | Filter by pending, approved, failed or completed requests and by movie or TV. Set `include_titles=True` for up to 10 extra catalog reads per page. |
| `get_request(request_id)` | Look up a request. Set `include_title=False` to skip the catalog. A missing title leaves the IDs usable. |
| `trace_request(request_id)` | Match the configured Arr library by provider ID and check file, queue, client and viewer evidence. |
| `request_media(media_type, tmdb_id, seasons=None, is_4k=False)` | Preview a movie or TV request. TV uses a **TMDb** ID here and requires 1–20 distinct season numbers. Season 0 selects specials. |
| `review_request(request_id, decision)` | Preview `"approve"` or `"decline"` for one pending request. |

**Seerr can automatically approve new requests and start downloads.** Show the user the
title or IDs, tier, seasons and decision. Only after approval repeat the same call with the
returned `confirmation_token` within five minutes. A changed target requires a fresh preview.
The server never requests all seasons by default or changes the requester or server defaults.
Check the queue before retrying an `unconfirmed` result. A submitted request may still fail
downstream. Use `get_request` to follow it.

To follow a request, use the Seerr request ID. The example numbers below are illustrative.

```text
get_requests(status="approved", media_type="tv")
trace_request(request_id=402)
get_series_details(series_id=21, season_number=1, missing_only=True)
```

The trace checks the configured Arr server by movie TMDb ID or series TVDB ID. Missing
identifiers, an unavailable service or multiple matches prevent a reliable diagnosis.
For TV, the trace summarizes only requested season numbers and selects one episode to
diagnose, prioritizing monitored missing episodes. Its queue, history and Jellyfin
evidence applies to that episode. Use `audit_episode_mapping` for the other episodes.
A title match alone cannot confirm a specific 4K edition or Seerr destination server.
Set `include_clients=False` or `include_jellyfin=False` to skip those optional checks.

### Maintenance and history

Run `get_maintenance_plan()` for a prioritized list of problems and next steps. It combines
live checks, backlog thresholds, the last saved readings, space warnings and pending Seerr
requests when configured. It never saves a snapshot or starts a job. Use
`include_integrations=False` to exclude download clients, indexers and requests.
Inspect `report.errors` and `report.truncated` before interpreting a clean result.

All thresholds are optional whole numbers. Restart the server to apply changes.

| Setting | Default | Meaning |
| --- | --- | --- |
| `ARR_MCP_STALLED_HOURS` | 24 | Queue age or observed time without progress, 1–2160 hours |
| `ARR_MCP_RESERVE_PERCENT` | 10 | Warn at or below this free space percentage, 0–100 |
| `ARR_MCP_FORECAST_DAYS` | 30 | Warn when projected to reach the reserve within 1–365 days |
| `ARR_MCP_MISSING_LIMIT` | 10 | Monitored missing count per service, 0–1,000,000. Zero disables this reminder. |
| `ARR_MCP_UPGRADE_LIMIT` | 50 | Below-cutoff count per service, 0–1,000,000. Zero disables this reminder. |

History is **off by default**. For stdio or HTTP from source, set `ARR_MCP_STATE_DIR` to a
private absolute directory outside the project. For the desktop bundle, use **History directory**.
For Docker, use the optional override on each Compose command. It adds a named volume at
`/data` and keeps the container root filesystem read-only.

```bash
docker compose -f compose.yaml -f compose.history.yaml up -d --build
# Record one snapshot using the same volume as the running server.
docker compose -f compose.yaml -f compose.history.yaml run --rm arr-assistant --snapshot
```

| Tool | Behavior |
| --- | --- |
| `record_snapshot(service="all")` | Save the current Arr readings locally. Requires writable mode. No approval token or external writes. |
| `get_library_history(service="all", days=30)` | Compare the first and latest readings and see each UTC day's last counts. Rolling 24-hour failures overlap. Avoid summing them. |
| `get_storage_forecast(service="all", days=90, reserve_percent=None)` | Compare live free space with recorded measurements per mount. Never add the totals across services. |

Call `record_snapshot` or run `arr-assistant-mcp --snapshot` on separate days to build a baseline. Reads never record history.
Repeated snapshots in one UTC hour replace that hour's reading. A snapshot prunes readings
older than 90 days. Each service can record up to 64 mounts.
The SQLite file `arr-assistant.sqlite3` contains counts, timestamps,
capacities and current transfer comparisons. The service URLs, mount paths and download
identifiers used for matching are hashed. It stores no credentials, titles or watch history.
Changing a server URL starts a separate history. Read-only mode can inspect existing history.

The forecast estimates daily consumption from the median of the rates between pairs of
daily readings, including the live measurement. It needs three UTC dates spanning at least
48 hours at a consistent total capacity. Stable or recovering space produces no projected
deadline. Resizing a disk resets its trend. Changes to usage patterns can invalidate estimates.

A `no_observed_progress` finding means the same transfer reported equal bytes remaining
across the configured interval. It cannot establish what happened between observations.
`long_running` alone describes age. Check the download client before deciding to retry.

### Catalog, configuration and adds

| Tool | Behavior |
| --- | --- |
| `test_config()` | Reports permissions, defaults and connectivity without service URLs, API keys or root paths. |
| `get_server_status()` | Checks Radarr and Sonarr version, build, branch, start time and container status. |
| `search_movies(title)` | Searches Radarr's external movie catalog. |
| `search_shows(title)` | Searches Sonarr’s external TV catalog without adding anything. |
| `add_movie_by_id(tmdb_id, root_folder=None, quality_profile_id=None)` | Adds a movie to Radarr and starts a search. |
| `search_and_add_show(description, auto_add=False, quality_profile_id=None)` | Looks up shows in Sonarr. With `auto_add=True`, adds only a single unambiguous match and reports `auto_add_result`. |
| `add_show_by_tvdb_id(tvdb_id, title, root_folder=None, quality_profile_id=None)` | Adds a show to Sonarr and searches for missing episodes. |

The three add tools are hidden in read-only mode. **Adds start a search immediately by
default.** For a deployment that previews adds, enable **Confirm Arr adds** or set
`ARR_MCP_CONFIRM_ADDS=true`. Each add then checks for duplicates, verifies the catalog
identity, root folder and profile, and returns a preview with `success=false` because
nothing has been added yet. For `search_and_add_show`, look inside `auto_add_result`.

```text
test_config()
# With confirm_adds enabled
add_movie_by_id(tmdb_id=603, quality_profile_id=4)
# Only after reviewing the title, folder, profile and impact with the user
add_movie_by_id(tmdb_id=603, quality_profile_id=4, confirmation_token="<returned token>")
```

The token expires after five minutes or one attempt. An `unconfirmed` outcome means
the response could not establish what Arr did. Check `search_library` before retrying.
Use `search_shows` for lookup only, including in read-only mode.

## Development and Testing

Run these checks locally before submitting a change.

```bash
uv run ruff check src tests scripts
uv run ruff format --check src tests scripts
uv run pytest
uv run pip-audit --local
bash scripts/test-container.sh
```

CI also runs weekly and can be triggered manually, so dependency advisories are checked even
when there are no code changes. Runtime examples use `--locked --no-dev` to install the checked-in
dependency versions without development tools.

The default suite uses simulated services. The opt-in live tests cover connectivity,
library reads, profiles, cutoff lists and configured integrations, including Seerr. They inspect small
pages and individual examples when present. Both Arr services need a valid root folder.
Live tests force read-only mode. Configured client checks can authenticate. The Jellyfin test skips when
Jellyfin is unconfigured.

```bash
ARR_ASSISTANT_LIVE_TESTS=1 ARR_MCP_READ_ONLY=true \
RADARR_URL=https://radarr.example.com \
RADARR_API_KEY=your-radarr-api-key \
SONARR_URL=https://sonarr.example.com \
SONARR_API_KEY=your-sonarr-api-key \
uv run pytest tests/test_live.py -v
```

Use environment variables or a local ignored `.env` file for credentials. Do not paste real API
keys into source files, test fixtures, shell scripts, or commits.

## Releases

A matching version tag such as `v1.0.0` runs the release workflow. It checks the tag
against the project metadata, exercises both desktop access modes, compares the source
files across all three distributions, and includes SHA-256 checksums with the
[GitHub release](https://github.com/omniwaifu/arr-assistant-mcp/releases).

To build and verify the versioned release set locally after installing the MCPB tooling,
run the following from the project root.

```bash
uv build
npm exec --prefix .github/mcpb-tooling -- mcpb pack . dist/arr-assistant-mcp-v1.0.0.mcpb
uv run --locked python scripts/test-bundle.py dist/arr-assistant-mcp-v1.0.0.mcpb
uv run --locked python scripts/check-release.py
(cd dist && sha256sum -c arr-assistant-mcp-v1.0.0.sha256)
```
