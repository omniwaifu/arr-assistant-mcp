"""Process liveness and authenticated Streamable HTTP transport."""

import hashlib
import hmac
import os
import re

from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, TokenVerifier
from starlette.requests import Request
from starlette.responses import JSONResponse


class BearerTokenVerifier(TokenVerifier):
    """Verify a shared deployment token without retaining its plaintext value."""

    def __init__(self, token: str):
        super().__init__()
        self._token_digest = hashlib.sha256(token.encode()).digest()

    async def verify_token(self, token: str) -> AccessToken | None:
        digest = hashlib.sha256(token.encode()).digest()
        if not hmac.compare_digest(digest, self._token_digest):
            return None
        return AccessToken(token=token, client_id="arr-assistant", scopes=[])


async def healthz(request: Request) -> JSONResponse:
    """Process liveness only; never expose credentials or contact Arr services."""
    return JSONResponse({"status": "ok"})


def run_http(mcp: FastMCP) -> None:
    token = os.getenv("ARR_MCP_TOKEN", "")
    if len(token) < 32 or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
        raise SystemExit(
            "HTTP requires ARR_MCP_TOKEN: at least 32 bearer-token characters; "
            "generate one with openssl rand -hex 32"
        )

    host = os.getenv("ARR_MCP_HOST", "127.0.0.1").strip()
    if not host:
        raise SystemExit("ARR_MCP_HOST must not be empty")
    try:
        port = int(os.getenv("ARR_MCP_PORT", "8000"))
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise SystemExit("ARR_MCP_PORT must be an integer between 1 and 65535") from None

    allowed_hosts = [
        value.strip()
        for value in os.getenv("ARR_MCP_ALLOWED_HOSTS", "").split(",")
        if value.strip()
    ]
    mcp.auth = BearerTokenVerifier(token)
    mcp.run(
        transport="http",
        show_banner=False,
        host=host,
        port=port,
        path="/mcp",
        stateless_http=True,
        json_response=True,
        host_origin_protection=True,
        allowed_hosts=allowed_hosts,
    )
