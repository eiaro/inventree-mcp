"""The authenticated Streamable HTTP application.

Layers, outermost first:

1. :class:`HttpGuard` (this module): ``GET /healthz``, a global concurrency limit (503),
   a per-client rate limit (429), and sanitised one-line request logging. The client
   address comes from the TCP peer, or from ``X-Forwarded-For`` only when the peer is a
   configured trusted proxy (Uvicorn's proxy-header handling).
2. The SDK's Starlette app: Host/Origin validation (DNS-rebinding protection), the request
   body limit, bearer authentication through :class:`JwtTokenVerifier` (401 with
   ``WWW-Authenticate: Bearer resource_metadata=…``), the required scope (403
   ``insufficient_scope``), RFC 9728 protected-resource metadata, and stateless
   Streamable HTTP with JSON responses.
3. The unchanged MCP server: the same tools, access gate, endpoint allowlist
   and per-call operation budgets as stdio. The InvenTree token never leaves the server.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import Final
from urllib.parse import urlsplit

import anyio
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

from inventree_mcp.config import Settings
from inventree_mcp.remote.settings import RemoteSettings
from inventree_mcp.remote.tokens import JwksCache, JwtTokenVerifier

__all__ = ["HttpGuard", "build_http_app", "run_http"]

logger = logging.getLogger(__name__)

MAX_REQUEST_BODY_BYTES: Final = 256 * 1024
HEALTH_PATH: Final = "/healthz"
_RATE_WINDOW_SECONDS: Final = 60.0
_MAX_TRACKED_CLIENTS: Final = 10_000


class HttpGuard:
    """Outer ASGI layer: health endpoint, concurrency and rate limits, request logging."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        mcp_path: str = "/mcp",
        max_concurrent: int,
        rate_per_minute: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._app = app
        self._mcp_path = mcp_path
        self._slots = anyio.Semaphore(max_concurrent)
        self._rate = rate_per_minute
        self._clock = clock
        self._windows: dict[str, tuple[float, int]] = {}

    def _allow(self, client: str) -> bool:
        now = self._clock()
        start, count = self._windows.get(client, (now, 0))
        if now - start >= _RATE_WINDOW_SECONDS:
            start, count = now, 0
        if count >= self._rate:
            return False
        if client not in self._windows and len(self._windows) >= _MAX_TRACKED_CLIENTS:
            self._windows = {
                key: value
                for key, value in self._windows.items()
                if now - value[0] < _RATE_WINDOW_SECONDS
            }
        self._windows[client] = (start, count + 1)
        return True

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)  # lifespan
            return
        path = scope.get("path", "")
        if path == HEALTH_PATH and scope.get("method") == "GET":
            await _respond(send, 200, {"status": "ok"})
            return
        peer = scope.get("client")
        client = peer[0] if peer else "unknown"
        if not self._allow(client):
            logger.warning("rate limit exceeded")
            await _respond(send, 429, {"error": "rate_limited"}, {"retry-after": "60"})
            return
        if path == self._mcp_path and scope.get("method") in ("GET", "DELETE"):
            # Stateless server: no server-initiated messages and no
            # sessions, so no standalone SSE stream and nothing to delete. A GET stream would
            # otherwise stay open for the client's lifetime and hold a concurrency slot.
            # 405 is the response the MCP transport specification prescribes.
            await _respond(send, 405, {"error": "method_not_allowed"}, {"allow": "POST"})
            return
        try:
            self._slots.acquire_nowait()
        except anyio.WouldBlock:
            logger.warning("concurrency limit reached")
            await _respond(send, 503, {"error": "busy"}, {"retry-after": "1"})
            return
        status: list[int] = []
        started = self._clock()

        async def send_wrapper(message: dict[str, object]) -> None:
            if message["type"] == "http.response.start":
                status.append(int(message["status"]))  # type: ignore[call-overload]
            await send(message)

        try:
            await self._app(scope, receive, send_wrapper)  # type: ignore[arg-type]
        finally:
            self._slots.release()
            # Path, status and duration only: no query strings, headers or bodies (tokens).
            logger.info(
                "%s %s -> %s (%.2fs)",
                scope.get("method"),
                path,
                status[0] if status else "-",
                self._clock() - started,
            )


async def _respond(
    send: Send, status: int, body: dict[str, str], headers: dict[str, str] | None = None
) -> None:
    payload = json.dumps(body).encode()
    raw = [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
    raw += [(key.encode(), value.encode()) for key, value in (headers or {}).items()]
    await send({"type": "http.response.start", "status": status, "headers": raw})
    await send({"type": "http.response.body", "body": payload})


def auth_settings(remote: RemoteSettings) -> AuthSettings:
    return AuthSettings(
        issuer_url=remote.issuer,  # type: ignore[arg-type]
        resource_server_url=remote.public_url,  # type: ignore[arg-type]
        required_scopes=[remote.required_scope],
        validate_token_resource=False,  # JwtTokenVerifier checks the audience itself
    )


def build_verifier(remote: RemoteSettings, *, jwks: JwksCache | None = None) -> JwtTokenVerifier:
    cache = jwks or JwksCache(remote.jwks_url, verify=remote.oauth_ca_bundle or True)
    return JwtTokenVerifier(
        issuer=remote.issuer,
        audience=remote.resource,
        allowed_subjects=remote.allowed_subjects,
        allowed_algorithms=remote.allowed_algorithms,
        jwks=cache,
    )


def build_http_app(server: MCPServer[object], remote: RemoteSettings) -> HttpGuard:
    """Wrap the SDK's authenticated Streamable HTTP app. ``server`` must carry the auth."""
    if server.settings.auth is None:
        # Fail closed: there is no unauthenticated remote mode.
        raise RuntimeError("the HTTP transport requires authentication")
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[remote.public_host],
        allowed_origins=sorted(remote.allowed_origins),
    )
    path = urlsplit(remote.public_url).path
    inner = server.streamable_http_app(
        streamable_http_path=path,
        stateless_http=True,
        json_response=True,
        max_request_body_size=MAX_REQUEST_BODY_BYTES,
        transport_security=security,
        host=remote.host,
    )
    return HttpGuard(
        inner,
        mcp_path=path,
        max_concurrent=remote.max_concurrent_requests,
        rate_per_minute=remote.rate_limit_per_minute,
    )


def run_http(settings: Settings, remote: RemoteSettings) -> None:
    """Serve until SIGINT/SIGTERM; Uvicorn drains in-flight requests (graceful shutdown)."""
    import uvicorn

    from inventree_mcp.server import create_server

    verifier = build_verifier(remote)
    server = create_server(settings, auth=auth_settings(remote), token_verifier=verifier)
    app = build_http_app(server, remote)  # type: ignore[arg-type]
    config = uvicorn.Config(
        app,
        host=remote.host,
        port=remote.port,
        proxy_headers=bool(remote.trusted_proxies),
        forwarded_allow_ips=sorted(remote.trusted_proxies) or None,
        server_header=False,
        date_header=False,
        access_log=False,  # HttpGuard logs a sanitised line instead
        log_config=None,  # keep the application's stderr logging
        timeout_graceful_shutdown=15,
        lifespan="on",
    )
    logger.info(
        "serving Streamable HTTP on %s:%d for %s", remote.host, remote.port, remote.public_url
    )
    uvicorn.Server(config).run()
