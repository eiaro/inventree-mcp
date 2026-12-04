"""HTTP security boundaries of the client."""

from __future__ import annotations

import logging
import ssl
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import (
    Endpoint,
    InvenTreeClient,
    _build_tls_verification,
    check_destination,
)
from inventree_mcp.config import Origin, Settings
from inventree_mcp.errors import (
    InvalidInputError,
    InvenTreeConnectionError,
    RedirectNotAllowedError,
    SecurityPolicyError,
)
from inventree_mcp.write.endpoints import MutationEndpoint, ParameterCreateBody

from .conftest import SENTINEL_TOKEN, NetworkBlockedError
from .helpers import json_response, make_client

MakeSettings = Callable[..., Settings]
ORIGIN = Origin(scheme="https", host="inventree.test.invalid", port=443)

pytestmark = pytest.mark.anyio


def _ok(request: httpx2.Request) -> httpx2.Response:
    return json_response(b'{"server": "InvenTree", "apiVersion": 570}')


# ------------------------------------------------------------------ authentication header


async def test_token_header_is_sent_exactly(make_settings: MakeSettings) -> None:
    client, transport = make_client(make_settings(), _ok)
    async with client:
        await client.get_json(Endpoint.API_ROOT)
    (request,) = transport.requests
    assert request.method == "GET"
    assert request.headers["Authorization"] == f"Token {SENTINEL_TOKEN}"
    assert str(request.url) == "https://inventree.test.invalid/api/"
    assert SENTINEL_TOKEN not in str(request.url)
    assert request.headers["Accept-Encoding"] == "identity"
    assert "cookie" not in request.headers


async def test_cookies_from_server_are_never_sent_back(make_settings: MakeSettings) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return json_response(b"{}", set_cookie="sessionid=abc; Path=/")

    client, transport = make_client(make_settings(), handler)
    async with client:
        await client.get_json(Endpoint.API_ROOT)
        await client.get_json(Endpoint.API_ROOT)
    assert all("cookie" not in r.headers for r in transport.requests)


def test_client_repr_does_not_reveal_token(make_settings: MakeSettings) -> None:
    client, _ = make_client(make_settings(), _ok)
    assert SENTINEL_TOKEN not in repr(client)
    assert SENTINEL_TOKEN not in str(vars(client).get("_credential"))


def test_construction_performs_no_network_io(make_settings: MakeSettings) -> None:
    # No transport injected: the real transport is built. The network guard would raise if
    # construction connected anywhere.
    InvenTreeClient(make_settings())


# ------------------------------------------------------------------ GET only (§5.2)


@pytest.mark.parametrize(
    "method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD", "TRACE", "CONNECT"]
)
async def test_non_get_methods_are_refused_before_sending(
    make_settings: MakeSettings, method: str
) -> None:
    client, transport = make_client(make_settings(), _ok)
    async with client:
        request = client._http.build_request(method, "https://inventree.test.invalid/api/")
        with pytest.raises(SecurityPolicyError, match="only GET"):
            await client._send(request, Endpoint.API_ROOT)
    assert transport.requests == []
    assert "authorization" not in request.headers


def test_client_has_only_allowlisted_request_interfaces() -> None:
    public = {name for name in dir(InvenTreeClient) if not name.startswith("_")}
    assert public == {"aclose", "get_json", "max_response_bytes", "mutate"}


async def test_mutation_requires_opt_in(make_settings: MakeSettings) -> None:
    client, transport = make_client(make_settings(), _ok)
    async with client:
        with pytest.raises(SecurityPolicyError, match="write mode is not enabled"):
            await client.mutate(
                MutationEndpoint.PARAMETER_CREATE,
                ParameterCreateBody(template=1, model_id=2, data="test"),
                budget=OperationBudget(),
            )
    assert transport.requests == []


# ------------------------------------------------------------------ endpoint allowlist (§5.3)


@pytest.mark.parametrize(
    "endpoint",
    [
        "/api/",
        "https://inventree.test.invalid/api/",
        "//evil.example/api/",
        "/api/part/",
        httpx2.URL("https://inventree.test.invalid/api/"),
        None,
        0,
    ],
)
async def test_get_json_requires_an_endpoint_member(
    make_settings: MakeSettings, endpoint: Any
) -> None:
    client, transport = make_client(make_settings(), _ok)
    async with client:
        with pytest.raises(SecurityPolicyError, match="allowlisted endpoint"):
            await client.get_json(endpoint)
    assert transport.requests == []


@pytest.mark.parametrize(
    "url",
    [
        "https://inventree.test.invalid/api/part/",
        "https://inventree.test.invalid/api/user/me/roles/extra/",
        "https://inventree.test.invalid/api",
        "https://inventree.test.invalid/API/",
        "https://inventree.test.invalid/api/user/me/roles/../../",
        "https://inventree.test.invalid/api/user/me/roles/%2e%2e/%2e%2e/admin/",
        "https://inventree.test.invalid/api/%2E%2E/admin/",
        "https://inventree.test.invalid/api/user%2Fme%2Froles/",
        "https://inventree.test.invalid//api/",
        "https://inventree.test.invalid/api/;x",
        "https://inventree.test.invalid/api/#fragment",
        "https://user:pw@inventree.test.invalid/api/",
        "https://inventree.test.invalid/api/user/me/token/",
    ],
)
def test_destination_check_rejects_unapproved_paths(url: str) -> None:
    with pytest.raises(SecurityPolicyError):
        check_destination(httpx2.URL(url), ORIGIN, Endpoint.API_ROOT)
    with pytest.raises(SecurityPolicyError):
        check_destination(httpx2.URL(url), ORIGIN, Endpoint.CATEGORY_LIST)


def test_destination_check_rejects_mismatched_endpoint() -> None:
    url = httpx2.URL("https://inventree.test.invalid/api/user/me/roles/")
    with pytest.raises(SecurityPolicyError, match="allowlist"):
        check_destination(url, ORIGIN, Endpoint.API_ROOT)


@pytest.mark.parametrize(
    "url",
    [
        "https://inventree.test.invalid/api/",
        "https://inventree.test.invalid:443/api/",
        "https://INVENTREE.test.invalid/api/",
        "https://inventree.test.invalid/api/?limit=1",
    ],
)
def test_destination_check_accepts_configured_origin(url: str) -> None:
    check_destination(httpx2.URL(url), ORIGIN, Endpoint.API_ROOT)


@pytest.mark.parametrize(
    "url",
    [
        "http://inventree.test.invalid/api/",  # scheme
        "https://inventree.test.invalid:8443/api/",  # port
        "https://evil.example/api/",  # host
        "https://inventree.test.invalid.evil.example/api/",
        "https://evil.example/inventree.test.invalid/api/",
        "https://127.0.0.1/api/",
    ],
)
def test_destination_check_rejects_foreign_origin(url: str) -> None:
    with pytest.raises(SecurityPolicyError, match="origin"):
        check_destination(httpx2.URL(url), ORIGIN, Endpoint.API_ROOT)


async def test_foreign_origin_request_never_gets_token(make_settings: MakeSettings) -> None:
    client, transport = make_client(make_settings(), _ok)
    async with client:
        request = client._http.build_request("GET", "https://evil.example/api/")
        with pytest.raises(SecurityPolicyError):
            await client._send(request, Endpoint.API_ROOT)
    assert "authorization" not in request.headers
    assert transport.requests == []


async def test_query_parameters_must_be_allowlisted(make_settings: MakeSettings) -> None:
    client, transport = make_client(make_settings(), _ok)
    async with client:
        with pytest.raises(SecurityPolicyError, match="query parameter"):
            await client.get_json(Endpoint.API_ROOT, {"link_nonce": "x"})
    assert transport.requests == []


async def test_closed_client_refuses_requests(make_settings: MakeSettings) -> None:
    client, transport = make_client(make_settings(), _ok)
    await client.aclose()
    with pytest.raises(Exception, match="closed"):
        await client.get_json(Endpoint.API_ROOT)
    assert transport.requests == []


def test_query_value_validation() -> None:
    from inventree_mcp.client import _validate_params

    class Fake:
        value = type("Spec", (), {"allowed_params": frozenset({"q"})})()
        path = "/api/"

    with pytest.raises(InvalidInputError):
        _validate_params(Fake, {"q": "a\nb"})  # type: ignore[arg-type]
    with pytest.raises(InvalidInputError):
        _validate_params(Fake, {"q": 1.5})  # type: ignore[arg-type,dict-item]
    assert _validate_params(Fake, {"q": True}) == {"q": "true"}  # type: ignore[arg-type]
    assert _validate_params(Fake, {"q": 7}) == {"q": "7"}  # type: ignore[arg-type]


# ------------------------------------------------------------------ redirects (§5.4)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_redirects_are_rejected_and_not_followed(
    make_settings: MakeSettings, status: int
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "inventree.test.invalid":
            return httpx2.Response(status, headers={"Location": "https://evil.example/steal"})
        raise AssertionError("redirect target must never be requested")

    client, transport = make_client(make_settings(), handler)
    async with client:
        with pytest.raises(RedirectNotAllowedError) as info:
            await client.get_json(Endpoint.API_ROOT)
    assert info.value.status_code == status
    assert len(transport.requests) == 1
    assert "evil.example" not in str(info.value)


# ------------------------------------------------------------------ proxy / environment


def test_ambient_proxy_and_cert_variables_are_ignored(
    make_settings: MakeSettings, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.setenv(name, "http://proxy.evil.example:3128")
    monkeypatch.setenv("NO_PROXY", "")
    # With trust_env=True httpx2 would try to load this file and fail during construction.
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "does-not-exist.pem"))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path / "missing-dir"))
    client = InvenTreeClient(make_settings())
    assert client._http.trust_env is False
    assert client._http._mounts == {}  # no proxy transports were mounted


async def test_proxy_variables_do_not_redirect_traffic(
    make_settings: MakeSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a real transport, a request must target InvenTree itself, not the proxy.

    The network guard raises on DNS resolution; the attempted host tells us where the request
    would have gone.
    """
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.evil.example:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.evil.example:3128")
    client = InvenTreeClient(make_settings())
    async with client:
        with pytest.raises((NetworkBlockedError, InvenTreeConnectionError, ExceptionGroup)) as info:
            await client.get_json(Endpoint.API_ROOT)
    blocked = [e for e in _chain(info.value) if isinstance(e, NetworkBlockedError)]
    assert blocked, "expected the network guard to stop the request"
    assert "inventree.test.invalid" in str(blocked[0])
    assert "proxy.evil.example" not in str(blocked[0])


def _chain(exc: BaseException) -> list[BaseException]:
    out: list[BaseException] = []
    stack = [exc]
    while stack and len(out) < 64:
        current = stack.pop()
        out.append(current)
        if isinstance(current, BaseExceptionGroup):
            stack.extend(current.exceptions)
        stack.extend(e for e in (current.__cause__, current.__context__) if e is not None)
    return out


# ------------------------------------------------------------------ TLS defaults (§5.6)


def test_tls_verification_enabled_by_default(make_settings: MakeSettings) -> None:
    verify = _build_tls_verification(make_settings())
    assert isinstance(verify, ssl.SSLContext)
    assert verify.verify_mode == ssl.CERT_REQUIRED
    assert verify.check_hostname is True


def test_custom_ca_bundle_builds_verifying_context(
    make_settings: MakeSettings, tmp_path: Any
) -> None:
    cryptography = pytest.importorskip("cryptography")
    del cryptography
    from .tls_utils import write_self_signed

    cert_path, _ = write_self_signed(tmp_path)
    verify = _build_tls_verification(make_settings(INVENTREE_CA_BUNDLE=str(cert_path)))
    assert isinstance(verify, ssl.SSLContext)
    assert verify.verify_mode == ssl.CERT_REQUIRED
    assert verify.check_hostname is True


def test_invalid_ca_bundle_is_a_configuration_error(
    make_settings: MakeSettings, tmp_path: Any
) -> None:
    from inventree_mcp.errors import ConfigurationError

    bundle = tmp_path / "ca.pem"
    bundle.write_text("not a certificate", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="could not be loaded"):
        InvenTreeClient(make_settings(INVENTREE_CA_BUNDLE=str(bundle)))


def test_disabled_verification_logs_warning(
    make_settings: MakeSettings, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    settings = make_settings(
        INVENTREE_BASE_URL="https://localhost:8443", INVENTREE_VERIFY_TLS="false"
    )
    assert _build_tls_verification(settings) is False
    assert "DISABLED" in caplog.text
