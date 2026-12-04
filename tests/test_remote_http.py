"""Authenticated Streamable HTTP transport: protocol, authentication and HTTP limits.

Everything is synthetic and in-process: a generated RSA key plays the authorization server
(its JWKS is served through ``httpx2.MockTransport``), the MCP app runs behind
``httpx2.ASGITransport``, and InvenTree is ``MockInventory``. No socket is opened.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import anyio
import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import Client
from mcp.client._memory import InMemoryTransport
from mcp.client.streamable_http import streamable_http_client

from inventree_mcp.config import Settings
from inventree_mcp.errors import ConfigurationError
from inventree_mcp.remote.app import HttpGuard, auth_settings, build_http_app, build_verifier
from inventree_mcp.remote.settings import RemoteSettings, load_remote_settings
from inventree_mcp.remote.tokens import JwksCache
from inventree_mcp.server import create_server

from .helpers import RecordingTransport
from .part_fixtures import MockInventory
from .test_stdio import READ_TOOLS, WRITE_TOOLS
from .test_write import WriteServer

MakeSettings = Callable[..., Settings]
ISSUER = "https://auth.example.test/realms/example"
JWKS_URL = f"{ISSUER}/protocol/openid-connect/certs"
PUBLIC = "https://inventree-mcp.example.test/mcp"
BASE = "https://inventree-mcp.example.test"
SUBJECT = "6f1c3a52-0000-4000-8000-000000000001"
REMOTE_ENV = {
    "INVENTREE_MCP_PUBLIC_URL": PUBLIC,
    "INVENTREE_MCP_OAUTH_ISSUER": ISSUER,
    "INVENTREE_MCP_OAUTH_JWKS_URL": JWKS_URL,
    "INVENTREE_MCP_OAUTH_ALLOWED_SUBJECTS": SUBJECT,
}
# One key pair per test session: RSA generation is slow.
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def jwk(private: rsa.RSAPrivateKey, kid: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    return {**data, "kid": kid, "use": "sig", "alg": "RS256"}


def token(
    *,
    key: rsa.RSAPrivateKey = KEY,
    kid: str = "k1",
    algorithm: str = "RS256",
    **overrides: Any,
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "aud": [PUBLIC, "account"],
        "sub": SUBJECT,
        "azp": "claude-connector",
        "scope": "openid inventree:read",
        "iat": now,
        "exp": now + 300,
    }
    claims.update(overrides)
    claims = {name: value for name, value in claims.items() if value is not None}
    return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": kid})


class Jwks:
    """The synthetic authorization server's JWKS endpoint."""

    def __init__(self, *keys: dict[str, Any]) -> None:
        self.keys = list(keys)
        self.requests = 0

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        assert str(request.url) == JWKS_URL
        self.requests += 1
        return httpx2.Response(200, json={"keys": self.keys})


def remote_settings(**overrides: str) -> RemoteSettings:
    return RemoteSettings(**{**REMOTE_ENV, **overrides})  # type: ignore[arg-type]


@asynccontextmanager
async def lifespan(app: Any) -> AsyncIterator[None]:
    """Drive the ASGI lifespan protocol (httpx2.ASGITransport does not)."""
    to_app, app_inbox = anyio.create_memory_object_stream[dict[str, Any]](4)
    app_outbox, from_app = anyio.create_memory_object_stream[dict[str, Any]](4)
    async with to_app, app_inbox, app_outbox, from_app, anyio.create_task_group() as tg:
        tg.start_soon(
            app,
            {"type": "lifespan", "asgi": {"version": "3.0"}},
            app_inbox.receive,
            app_outbox.send,
        )
        await to_app.send({"type": "lifespan.startup"})
        assert (await from_app.receive())["type"] == "lifespan.startup.complete"
        try:
            yield
        finally:
            await to_app.send({"type": "lifespan.shutdown"})
            assert (await from_app.receive())["type"] == "lifespan.shutdown.complete"


class Service:
    def __init__(self, app: Any, upstream: RecordingTransport, jwks: Jwks) -> None:
        self.app = app
        self.upstream = upstream
        self.jwks = jwks

    def http(self, **headers: str) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app), base_url=BASE, headers=headers
        )

    def inventory_requests(self) -> list[str]:
        return [request.url.path for request in self.upstream.requests]


@asynccontextmanager
async def service(
    make_settings: MakeSettings,
    *,
    remote: RemoteSettings | None = None,
    jwks: Jwks | None = None,
    max_requests: int = 30,
    write: bool = False,
    handler: Callable[[httpx2.Request], httpx2.Response] | None = None,
) -> AsyncIterator[Service]:
    remote = remote or remote_settings()
    jwks = jwks or Jwks(jwk(KEY, "k1"))
    upstream = RecordingTransport(handler or MockInventory().handler)
    cache = JwksCache(JWKS_URL, transport=httpx2.MockTransport(jwks.handler))
    server = create_server(
        make_settings(INVENTREE_MCP_WRITE_ENABLED="true") if write else make_settings(),
        transport=upstream,
        max_requests=max_requests,
        auth=auth_settings(remote),
        token_verifier=build_verifier(remote, jwks=cache),
    )
    app = build_http_app(server, remote)  # type: ignore[arg-type]
    async with lifespan(app):
        yield Service(app, upstream, jwks)
    await cache.aclose()


def mcp_client(svc: Service, bearer: str) -> Client:
    http = svc.http(Authorization=f"Bearer {bearer}")
    return Client(streamable_http_client(PUBLIC, http_client=http))


INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "0"},
    },
}
POST_HEADERS = {"accept": "application/json, text/event-stream"}


# ------------------------------------------------------------------ protocol


@pytest.mark.anyio
async def test_authenticated_discovery_and_invocation(make_settings: MakeSettings) -> None:
    async with service(make_settings) as svc, mcp_client(svc, token()) as client:
        tools = (await client.list_tools()).tools
        info = await client.call_tool("get_server_info", {})
        parts = await client.call_tool("search_parts", {"limit": 2})
    assert [tool.name for tool in tools] == READ_TOOLS
    assert info.is_error is False
    assert info.structured_content is not None
    assert info.structured_content["ordinary_operations_allowed"] is True
    assert parts.is_error is False
    assert "/api/part/" in svc.inventory_requests()
    # The InvenTree token was used upstream only; it is never part of any HTTP response.
    assert all(r.headers["authorization"].startswith("Token ") for r in svc.upstream.requests)


OTHER_SUBJECT = "6f1c3a52-0000-4000-8000-000000000002"
PARAMETER_PLAN = {"part_id": 201, "values": [{"template_id": 14, "value": "25V"}]}


@pytest.mark.anyio
async def test_remote_and_local_catalogs_are_identical(make_settings: MakeSettings) -> None:
    """The transport never changes the tool catalog or the tool schemas."""
    for write in (False, True):
        local = create_server(
            make_settings(INVENTREE_MCP_WRITE_ENABLED="true") if write else make_settings(),
            transport=RecordingTransport(MockInventory().handler),
        )
        async with Client(InMemoryTransport(local)) as client:
            local_tools = (await client.list_tools()).tools
        async with service(make_settings, write=write) as svc, mcp_client(svc, token()) as client:
            remote_tools = (await client.list_tools()).tools
        expected = READ_TOOLS + (WRITE_TOOLS if write else [])
        assert [tool.name for tool in local_tools] == expected
        assert [t.model_dump() for t in remote_tools] == [t.model_dump() for t in local_tools]


@pytest.mark.anyio
async def test_identical_requests_produce_identical_results(make_settings: MakeSettings) -> None:
    calls = [("get_part", {"part_id": 201}), ("search_parts", {"limit": 5})]
    local = create_server(make_settings(), transport=RecordingTransport(MockInventory().handler))
    async with Client(InMemoryTransport(local)) as client:
        expected = [(await client.call_tool(name, args)).structured_content for name, args in calls]
    async with service(make_settings) as svc, mcp_client(svc, token()) as client:
        actual = [(await client.call_tool(name, args)).structured_content for name, args in calls]
    assert actual == expected


@pytest.mark.anyio
async def test_remote_write_plan_and_apply(make_settings: MakeSettings) -> None:
    writer = WriteServer(MockInventory())
    async with (
        service(make_settings, write=True, handler=writer.handler) as svc,
        mcp_client(svc, token()) as client,
    ):
        planned = await client.call_tool("plan_part_parameter_values", PARAMETER_PLAN)
        assert planned.is_error is False, planned.content
        assert writer.posts == []  # planning changes nothing
        p = planned.structured_content
        assert p is not None
        args = {"plan_id": p["plan_id"], "digest": p["digest"]}
        applied = await client.call_tool("apply_write_plan", args)
        replay = await client.call_tool("apply_write_plan", args)
    assert applied.is_error is False, applied.content
    assert applied.structured_content is not None
    assert applied.structured_content["completed"] is True
    assert len(writer.posts) == 1
    assert replay.is_error is True  # single use, exactly as over stdio
    assert len(writer.posts) == 1


@pytest.mark.anyio
async def test_remote_plans_are_isolated_between_clients(make_settings: MakeSettings) -> None:
    writer = WriteServer(MockInventory())
    remote = remote_settings(INVENTREE_MCP_OAUTH_ALLOWED_SUBJECTS=f"{SUBJECT},{OTHER_SUBJECT}")
    async with service(make_settings, remote=remote, write=True, handler=writer.handler) as svc:
        async with mcp_client(svc, token()) as owner:
            planned = await owner.call_tool("plan_part_parameter_values", PARAMETER_PLAN)
        p = planned.structured_content
        assert p is not None
        args = {"plan_id": p["plan_id"], "digest": p["digest"]}
        # Another user, and the same user through another OAuth client, cannot see the plan.
        for other in (token(sub=OTHER_SUBJECT), token(azp="other-connector")):
            async with mcp_client(svc, other) as client:
                stolen = await client.call_tool("apply_write_plan", args)
                pending = await client.call_tool("verify_write_outcome", args)
            assert stolen.is_error is True
            assert "unknown, expired or already used plan" in str(stolen.content)
            assert pending.is_error is True
        assert writer.posts == []
        async with mcp_client(svc, token()) as owner:
            applied = await owner.call_tool("apply_write_plan", args)
    assert applied.is_error is False, applied.content
    assert len(writer.posts) == 1


@pytest.mark.anyio
async def test_protected_resource_metadata(make_settings: MakeSettings) -> None:
    async with service(make_settings) as svc, svc.http() as http:
        response = await http.get("/.well-known/oauth-protected-resource/mcp")
    assert response.status_code == 200
    body = response.json()
    assert body["resource"] == PUBLIC
    assert [s.rstrip("/") for s in body["authorization_servers"]] == [ISSUER]
    assert body["scopes_supported"] == ["inventree:read"]


@pytest.mark.anyio
async def test_health_needs_no_token_and_reveals_nothing(make_settings: MakeSettings) -> None:
    async with service(make_settings) as svc, svc.http() as http:
        response = await http.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert svc.inventory_requests() == []


# ------------------------------------------------------------------ authentication failures


def _bad_tokens() -> dict[str, str]:
    now = int(time.time())
    return {
        "expired": token(iat=now - 3600, exp=now - 600),
        "not yet valid": token(nbf=now + 600),
        "wrong issuer": token(iss="https://evil.example.test/realms/example"),
        "wrong audience": token(aud="https://other.example.test/mcp"),
        "no audience": token(aud=None),
        "unauthorised subject": token(sub="someone-else"),
        "no subject": token(sub=None),
        "foreign key": token(key=OTHER_KEY),
        "unknown kid": token(kid="k9"),
        "symmetric algorithm": jwt.encode(
            {"iss": ISSUER, "aud": PUBLIC, "sub": SUBJECT, "exp": now + 300},
            "x" * 32,
            algorithm="HS256",
            headers={"kid": "k1"},
        ),
        "unsigned": jwt.encode(
            {"iss": ISSUER, "aud": PUBLIC, "sub": SUBJECT, "exp": now + 300},
            None,  # type: ignore[arg-type]
            algorithm="none",
            headers={"kid": "k1"},
        ),
        "garbage": "not-a-jwt",
    }


@pytest.mark.anyio
@pytest.mark.parametrize("case", list(_bad_tokens()))
async def test_invalid_tokens_get_401_and_reach_nothing(
    make_settings: MakeSettings, case: str
) -> None:
    bad = _bad_tokens()[case]
    async with service(make_settings) as svc, svc.http(Authorization=f"Bearer {bad}") as http:
        response = await http.post("/mcp", json=INITIALIZE, headers=POST_HEADERS)
    assert response.status_code == 401
    challenge = response.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert "resource_metadata=" in challenge
    assert svc.inventory_requests() == []


@pytest.mark.anyio
async def test_missing_token_gets_401(make_settings: MakeSettings) -> None:
    async with service(make_settings) as svc, svc.http() as http:
        response = await http.post("/mcp", json=INITIALIZE, headers=POST_HEADERS)
    assert response.status_code == 401
    assert "resource_metadata=" in response.headers["www-authenticate"]
    assert svc.inventory_requests() == []


@pytest.mark.anyio
async def test_missing_scope_gets_403_insufficient_scope(make_settings: MakeSettings) -> None:
    weak = token(scope="openid profile")
    async with service(make_settings) as svc, svc.http(Authorization=f"Bearer {weak}") as http:
        response = await http.post("/mcp", json=INITIALIZE, headers=POST_HEADERS)
    assert response.status_code == 403
    assert "insufficient_scope" in response.headers["www-authenticate"]
    assert svc.inventory_requests() == []


@pytest.mark.anyio
async def test_scp_claim_is_accepted(make_settings: MakeSettings) -> None:
    alt = token(scope=None, scp=["inventree:read"])
    async with service(make_settings) as svc, mcp_client(svc, alt) as client:
        tools = (await client.list_tools()).tools
    assert len(tools) == len(READ_TOOLS)


# ------------------------------------------------------------------ JWKS cache


@pytest.mark.anyio
async def test_key_rotation_and_bounded_refetch() -> None:
    clock = [1000.0]
    jwks = Jwks(jwk(KEY, "k1"))
    cache = JwksCache(
        JWKS_URL, transport=httpx2.MockTransport(jwks.handler), clock=lambda: clock[0]
    )
    remote = remote_settings()
    verifier = build_verifier(remote, jwks=cache)
    assert await verifier.verify_token(token()) is not None
    assert await verifier.verify_token(token()) is not None
    assert jwks.requests == 1  # cached
    # The provider rotates to k2. Within the refetch interval an unknown kid is refused
    # without another fetch; afterwards one refetch picks up the new key.
    jwks.keys = [jwk(KEY, "k1"), jwk(OTHER_KEY, "k2")]
    clock[0] += 5
    assert await verifier.verify_token(token(key=OTHER_KEY, kid="k2")) is None
    assert await verifier.verify_token(token(key=OTHER_KEY, kid="k3")) is None
    assert jwks.requests == 1
    clock[0] += 60
    assert await verifier.verify_token(token(key=OTHER_KEY, kid="k2")) is not None
    assert jwks.requests == 2
    await cache.aclose()


@pytest.mark.anyio
async def test_jwks_failures_reject_tokens() -> None:
    def broken(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(302, headers={"location": "https://evil.example.test/jwks"})

    cache = JwksCache(JWKS_URL, transport=httpx2.MockTransport(broken))
    verifier = build_verifier(remote_settings(), jwks=cache)
    assert await verifier.verify_token(token()) is None  # redirects are not followed
    await cache.aclose()


# ------------------------------------------------------------------ HTTP boundaries


@pytest.mark.anyio
async def test_wrong_host_and_foreign_origin_are_refused(make_settings: MakeSettings) -> None:
    good = token()
    async with service(make_settings) as svc, svc.http(Authorization=f"Bearer {good}") as http:
        wrong_host = await http.post(
            "/mcp", json=INITIALIZE, headers={**POST_HEADERS, "host": "attacker.example"}
        )
        foreign_origin = await http.post(
            "/mcp",
            json=INITIALIZE,
            headers={**POST_HEADERS, "origin": "https://attacker.example"},
        )
    assert wrong_host.status_code in (400, 421)
    assert foreign_origin.status_code == 403
    assert svc.inventory_requests() == []


@pytest.mark.anyio
async def test_oversized_body_is_refused(make_settings: MakeSettings) -> None:
    params = {**INITIALIZE["params"], "pad": "x" * 300_000}  # type: ignore[dict-item]
    big = {**INITIALIZE, "params": params}
    bearer = f"Bearer {token()}"
    async with service(make_settings) as svc, svc.http(Authorization=bearer) as http:
        response = await http.post("/mcp", json=big, headers=POST_HEADERS)
    assert response.status_code == 413


@pytest.mark.anyio
async def test_rate_limit(make_settings: MakeSettings) -> None:
    remote = remote_settings(INVENTREE_MCP_HTTP_RATE_LIMIT_PER_MINUTE="2")
    async with service(make_settings, remote=remote) as svc, svc.http() as http:
        statuses = [
            (await http.post("/mcp", json=INITIALIZE, headers=POST_HEADERS)).status_code
            for _ in range(3)
        ]
    assert statuses == [401, 401, 429]


@pytest.mark.anyio
async def test_concurrency_limit() -> None:
    release = anyio.Event()

    async def slow(scope: Any, receive: Any, send: Any) -> None:
        await release.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    guard = HttpGuard(slow, max_concurrent=1, rate_per_minute=100)
    transport = httpx2.ASGITransport(app=guard)
    async with httpx2.AsyncClient(transport=transport, base_url=BASE) as http:
        results: list[int] = []

        async def first() -> None:
            results.append((await http.post("/mcp")).status_code)

        async with anyio.create_task_group() as tg:
            tg.start_soon(first)
            await anyio.sleep(0.05)
            second = await http.post("/mcp")
            release.set()
    assert second.status_code == 503
    assert results == [200]


@pytest.mark.anyio
async def test_concurrent_calls_have_separate_budgets(make_settings: MakeSettings) -> None:
    # get_part_parameters needs exactly 4 requests. With a budget of 6 per
    # operation, two concurrent calls succeed only if each has its own budget.
    async with service(make_settings, max_requests=6) as svc, mcp_client(svc, token()) as client:
        await client.call_tool("get_server_info", {})  # gate decision outside the budgets
        results: list[bool] = []

        async def call() -> None:
            result = await client.call_tool("get_part_parameters", {"part_id": 202})
            results.append(result.is_error)

        async with anyio.create_task_group() as tg:
            tg.start_soon(call)
            tg.start_soon(call)
    assert results == [False, False]


# ------------------------------------------------------------------ configuration


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"INVENTREE_MCP_PUBLIC_URL": "http://inventree-mcp.example.test/mcp"}, "https"),
        ({"INVENTREE_MCP_PUBLIC_URL": "https://inventree-mcp.example.test"}, "path"),
        ({"INVENTREE_MCP_OAUTH_ISSUER": "http://auth.example.test/realms/example"}, "https"),
        ({"INVENTREE_MCP_OAUTH_JWKS_URL": "https://elsewhere.example.test/certs"}, "issuer's host"),
        ({"INVENTREE_MCP_OAUTH_ALLOWED_SUBJECTS": " , "}, "at least one subject"),
        ({"INVENTREE_MCP_OAUTH_ALGORITHMS": "HS256"}, "asymmetric"),
        ({"INVENTREE_MCP_OAUTH_REQUIRED_SCOPE": "bad scope"}, "valid scope"),
        ({"INVENTREE_MCP_HTTP_TRUSTED_PROXIES": "caddy"}, "IP addresses"),
    ],
)
def test_remote_configuration_fails_closed(
    monkeypatch: pytest.MonkeyPatch, override: dict[str, str], message: str
) -> None:
    for name, value in {**REMOTE_ENV, **override}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ConfigurationError, match=message) as caught:
        load_remote_settings()
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_missing_remote_configuration_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in REMOTE_ENV:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ConfigurationError, match="INVENTREE_MCP_OAUTH_ISSUER"):
        load_remote_settings()


def test_http_app_refuses_a_server_without_auth(make_settings: MakeSettings) -> None:
    server = create_server(make_settings())
    with pytest.raises(RuntimeError, match="requires authentication"):
        build_http_app(server, remote_settings())  # type: ignore[arg-type]


def test_cli_http_without_remote_configuration_exits_3(
    make_settings: MakeSettings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from inventree_mcp.__main__ import run

    make_settings()  # sets the synthetic INVENTREE_* environment
    for name in REMOTE_ENV:
        monkeypatch.delenv(name, raising=False)
    assert run(["--transport", "http"]) == 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Invalid remote configuration" in captured.err


# ------------------------------------------------------------------ deployed-Keycloak shapes


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("aud", "accepted"),
    [
        (PUBLIC, True),  # a single string
        ([PUBLIC, "account"], True),  # Keycloak's array form
        ([f"{PUBLIC}/", "account"], False),  # exact membership: no normalisation
        ("https://inventree-mcp.example.test", False),
        ([PUBLIC.upper()], False),
    ],
)
async def test_audience_string_or_array_with_exact_membership(
    aud: str | list[str], accepted: bool
) -> None:
    jwks = Jwks(jwk(KEY, "k1"))
    cache = JwksCache(JWKS_URL, transport=httpx2.MockTransport(jwks.handler))
    verifier = build_verifier(remote_settings(), jwks=cache)
    assert (await verifier.verify_token(token(aud=aud)) is not None) is accepted
    await cache.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "scope",
    [
        "openid inventree:readwrite",
        "openid xinventree:read",
        "openid inventree",
        "inventree:read,openid",
    ],
)
async def test_scope_needs_an_exact_space_delimited_member(
    make_settings: MakeSettings, scope: str
) -> None:
    weak = token(scope=scope)
    async with service(make_settings) as svc, svc.http(Authorization=f"Bearer {weak}") as http:
        response = await http.post("/mcp", json=INITIALIZE, headers=POST_HEADERS)
    assert response.status_code == 403
    assert svc.inventory_requests() == []


@pytest.mark.anyio
async def test_keycloak_scope_string_is_accepted(make_settings: MakeSettings) -> None:
    ok = token(scope="openid profile email inventree:read")
    async with service(make_settings) as svc, mcp_client(svc, ok) as client:
        assert len((await client.list_tools()).tools) == len(READ_TOOLS)


@pytest.mark.anyio
async def test_encryption_keys_are_never_used_for_signatures() -> None:
    # Keycloak publishes an RS256 signing key and an RSA-OAEP encryption key. A token whose
    # kid names the encryption key is refused, even though that key is a valid RSA key.
    enc = {**jwk(OTHER_KEY, "enc-1"), "use": "enc", "alg": "RSA-OAEP"}
    jwks = Jwks(jwk(KEY, "sig-1"), enc)
    cache = JwksCache(JWKS_URL, transport=httpx2.MockTransport(jwks.handler))
    verifier = build_verifier(remote_settings(), jwks=cache)
    assert await verifier.verify_token(token(kid="sig-1")) is not None
    assert await verifier.verify_token(token(key=OTHER_KEY, kid="enc-1")) is None
    await cache.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["GET", "DELETE"])
async def test_stream_and_session_methods_get_405_without_holding_a_slot(
    make_settings: MakeSettings, method: str
) -> None:
    # A stateless server offers no standalone SSE stream and no sessions. An open
    # GET stream would hold one of the concurrency slots for the client's lifetime.
    remote = remote_settings(INVENTREE_MCP_HTTP_MAX_CONCURRENT_REQUESTS="1")
    bearer = {"Authorization": f"Bearer {token()}", "accept": "text/event-stream"}
    async with service(make_settings, remote=remote) as svc, svc.http(**bearer) as http:
        refused = [(await http.request(method, "/mcp")).status_code for _ in range(3)]
        allowed = (await http.post("/mcp", json=INITIALIZE, headers=POST_HEADERS)).status_code
    assert refused == [405, 405, 405]
    assert allowed == 200
