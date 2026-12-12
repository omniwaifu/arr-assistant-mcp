#!/usr/bin/env bash
# Exercise both tool sets with the release container, without real Arr credentials.
set -euo pipefail

image="arr-assistant-mcp:test"
containers=()
cleanup() {
  for container in "${containers[@]}"; do
    docker logs "$container"
    docker rm -f "$container" >/dev/null
  done
}
trap cleanup EXIT

docker build --tag "$image" .
version=$(uv run --locked python -c 'from arr_assistant_mcp import __version__; print(__version__)')
test "$(docker run --rm --network none --read-only "$image" --version)" = "arr-assistant-mcp $version"
# Without service credentials --check must exit unsuccessfully without starting HTTP.
result=0
report=$(docker run --rm --network none --read-only "$image" --check) || result=$?
test "$result" -eq 1
uv run --locked python -c '
import json, sys
report = json.load(sys.stdin)
assert report["version"] == sys.argv[1]
assert len(report["services"]) == 7 and "connected" not in report["services"].values()
' "$version" <<< "$report"

for read_only in false true; do
  container=$(docker run -d --read-only --cap-drop ALL \
    --security-opt no-new-privileges:true -p 127.0.0.1::8000 \
    -e ARR_MCP_TOKEN="test-token-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" \
    -e ARR_MCP_ALLOWED_HOSTS=media.example.com \
    -e ARR_MCP_READ_ONLY="$read_only" \
    -e RADARR_API_KEY= -e SONARR_API_KEY= "$image")
  containers+=("$container")
  binding=$(docker port "$container" 8000/tcp)
  if [[ "$read_only" == true ]]; then
    export ARR_ASSISTANT_TEST_READ_ONLY_URL="http://$binding"
  else
    export ARR_ASSISTANT_TEST_HTTP_URL="http://$binding"
  fi
done

uv run --locked python - <<'PY'
import os
import time

import httpx

with httpx.Client(timeout=2) as client:
    for name in ("ARR_ASSISTANT_TEST_HTTP_URL", "ARR_ASSISTANT_TEST_READ_ONLY_URL"):
        url = os.environ[name]
        for attempt in range(60):
            try:
                if client.get(f"{url}/healthz").status_code == 200:
                    break
            except httpx.TransportError:
                pass
            time.sleep(0.5)
        else:
            raise SystemExit(f"{name} did not become ready within 30 seconds")
PY

uv run --locked pytest tests/test_http.py -v \
  -k 'authentication_and_request_guards or concurrent_http_clients or read_only_server'

# Exercise the image's own health check too, as the non-root runtime user.
for container in "${containers[@]}"; do
  docker exec "$container" python -c \
    "import httpx; httpx.get('http://127.0.0.1:8000/healthz').raise_for_status()"
done
