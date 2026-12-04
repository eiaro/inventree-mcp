"""The credential must not be reachable from exceptions, requests or logs.

These tests search the *object graph* reachable from exposed exceptions (``__cause__``,
``__context__``, exception-group members, attributes such as ``request`` and pydantic's
``errors()``), not just ``str(exc)``. The synthetic sentinel token is used throughout.

Out of scope (documented residual risk, docs/security.md section 7): traceback frame locals
reference the client object, which necessarily holds the credential. Reaching it requires
frame introspection, i.e. debugger-level access to the process.
"""

from __future__ import annotations

import contextlib
import io
import logging
import traceback
from collections.abc import Callable
from pathlib import Path

import httpx2
import pytest
from pydantic import SecretStr, ValidationError

from inventree_mcp.client import Endpoint, InvenTreeClient
from inventree_mcp.config import Settings
from inventree_mcp.errors import ConfigurationError, InvenTreeMCPError

from .conftest import SENTINEL_TOKEN
from .helpers import RecordingTransport, json_response
from .inventree_fixtures import encode, info_payload

MakeSettings = Callable[..., Settings]
pytestmark = pytest.mark.anyio
SENTINEL_FRAGMENT = SENTINEL_TOKEN.split("-", 2)[2]  # value fragment, not a variable name


def _reachable_secret(root: object, *, include_client: bool = False) -> list[str]:
    """Paths from ``root`` to any object containing the sentinel (bounded graph walk)."""
    found: list[str] = []
    seen: set[int] = set()
    stack: list[tuple[str, object, int]] = [("exc", root, 0)]
    while stack:
        path, obj, depth = stack.pop()
        if id(obj) in seen or depth > 8:
            continue
        seen.add(id(obj))
        if isinstance(obj, str | bytes):
            text = obj if isinstance(obj, str) else obj.decode("latin-1")
            if SENTINEL_FRAGMENT in text:
                found.append(path)
            continue
        if isinstance(obj, SecretStr):
            if SENTINEL_FRAGMENT in obj.get_secret_value():
                found.append(path + "<SecretStr>")
            continue
        if isinstance(obj, InvenTreeClient) and not include_client:
            continue
        children: list[tuple[str, object]] = []
        if isinstance(obj, BaseException):
            children += [("__cause__", obj.__cause__), ("__context__", obj.__context__)]
            children += [(f"args[{i}]", a) for i, a in enumerate(obj.args)]
            if isinstance(obj, BaseExceptionGroup):
                children += [(f"exceptions[{i}]", e) for i, e in enumerate(obj.exceptions)]
            if isinstance(obj, ValidationError):
                children.append(("errors()", obj.errors()))
        if isinstance(obj, httpx2.Headers):
            children += [(f"headers[{k}]", v) for k, v in obj.multi_items()]
        elif isinstance(obj, httpx2.Request):
            children += [("headers", obj.headers), ("url", str(obj.url))]
        elif isinstance(obj, dict):
            children += [(f"[{k!r}]", v) for k, v in obj.items()]
        elif isinstance(obj, list | tuple | set | frozenset):
            children += [(f"[{i}]", v) for i, v in enumerate(obj)]
        else:
            for name in ("request", "response", "_request"):
                try:
                    value = getattr(obj, name, None)
                except Exception:  # noqa: S112 - httpx raises if unset
                    continue
                if value is not None:
                    children.append((name, value))
            with contextlib.suppress(TypeError):
                children += list(vars(obj).items())
        stack.extend((f"{path}.{name}", child, depth + 1) for name, child in children)
    return found


def _formatted(exc: BaseException) -> str:
    buffer = io.StringIO()
    traceback.print_exception(exc, file=buffer)
    return buffer.getvalue()


# ------------------------------------------------------------------------ configuration


@pytest.mark.parametrize(
    "env",
    [
        {"INVENTREE_API_TOKEN": f"bad {SENTINEL_TOKEN}"},  # token itself invalid
        {"INVENTREE_API_TOKEN": SENTINEL_TOKEN + "\x01"},
        {"INVENTREE_REQUEST_TIMEOUT": "abc"},  # unrelated field invalid
        {"INVENTREE_BASE_URL": f"https://u:{SENTINEL_TOKEN}@inventree.example.com"},
    ],
)
def test_configuration_error_has_no_reachable_secret(
    make_settings: MakeSettings, env: dict[str, str]
) -> None:
    with pytest.raises(ConfigurationError) as info:
        make_settings(**env)
    assert info.value.__cause__ is None
    assert info.value.__context__ is None
    assert _reachable_secret(info.value) == []
    assert SENTINEL_FRAGMENT not in _formatted(info.value)


def test_pydantic_validation_error_would_leak_without_the_fix() -> None:
    """Control test: shows *why* the chain must be cut (errors() keeps the raw input)."""
    with pytest.raises(ValidationError) as info:
        Settings(INVENTREE_BASE_URL="https://x.test.invalid", INVENTREE_API_TOKEN=1)  # type: ignore[call-arg]
    leaked = [e for e in info.value.errors() if e.get("input") == 1]
    assert leaked, "pydantic keeps the input in errors(); chaining it would expose it"


# ------------------------------------------------------------------------ HTTP client


def _raise(error: Exception) -> Callable[[httpx2.Request], httpx2.Response]:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise error

    return handler


@pytest.mark.parametrize(
    "factory",
    [
        lambda: httpx2.ConnectError("refused"),
        lambda: httpx2.ReadTimeout("slow"),
        lambda: httpx2.RemoteProtocolError("broken"),
        lambda: httpx2.ConnectError("tls"),
    ],
)
async def test_transport_errors_are_raised_without_chain(
    make_settings: MakeSettings, factory: Callable[[], Exception]
) -> None:
    error = factory()
    if "tls" in str(error):
        import ssl

        error.__cause__ = ExceptionGroup("tls", [ssl.SSLCertVerificationError("bad")])
    transport = RecordingTransport(_raise(error))
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        with pytest.raises(InvenTreeMCPError) as info:
            await client.get_json(Endpoint.API_ROOT)
    assert info.value.__cause__ is None
    assert info.value.__context__ is None
    assert _reachable_secret(info.value) == []
    assert SENTINEL_FRAGMENT not in _formatted(info.value)
    # The original httpx error still references the request: the header must be gone.
    assert "authorization" not in transport.originals[0].headers


@pytest.mark.parametrize("status", [200, 302, 401, 403, 404, 429, 500, 503])
async def test_request_object_loses_the_credential_after_any_exchange(
    make_settings: MakeSettings, status: int
) -> None:
    headers = {"Location": "https://evil.example/"} if status == 302 else {}
    transport = RecordingTransport(lambda r: json_response(b"{}", status=status, **headers))
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        failure: InvenTreeMCPError | None = None
        try:
            await client.get_json(Endpoint.API_ROOT)
        except InvenTreeMCPError as exc:
            failure = exc
    if failure is not None:
        assert failure.__cause__ is None
        assert failure.__context__ is None
        assert _reachable_secret(failure) == []
    # It was sent (snapshot) ...
    assert transport.requests[0].headers["authorization"] == f"Token {SENTINEL_TOKEN}"
    # ... and is no longer on the request object that responses and errors reference.
    assert "authorization" not in transport.originals[0].headers


@pytest.mark.parametrize("failure", ["connection", "status"])
async def test_no_frame_local_request_keeps_the_credential(
    make_settings: MakeSettings, failure: str
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if failure == "connection":
            raise httpx2.ConnectError("refused", request=request)
        return json_response(b"{}", status=403)

    transport = RecordingTransport(handler)
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        with pytest.raises(InvenTreeMCPError) as info:
            await client.get_json(Endpoint.API_ROOT)
    tb = info.value.__traceback__
    frames = 0
    while tb is not None:
        if "inventree_mcp" not in tb.tb_frame.f_code.co_filename:
            tb = tb.tb_next
            continue  # the test's own frame holds the recording transport's snapshots
        frames += 1
        for name, value in tb.tb_frame.f_locals.items():
            if name == "self" and isinstance(value, InvenTreeClient):
                continue  # residual: the client holds the credential by design
            assert _reachable_secret(value) == [], name
        tb = tb.tb_next
    assert frames > 0


def test_request_and_header_representations_hide_the_token() -> None:
    request = httpx2.Request(
        "GET", "https://x.test.invalid/api/", headers={"Authorization": f"Token {SENTINEL_TOKEN}"}
    )
    assert SENTINEL_FRAGMENT not in repr(request)
    assert SENTINEL_FRAGMENT not in repr(request.headers)


def test_client_and_settings_representations_hide_the_token(make_settings: MakeSettings) -> None:
    settings = make_settings()
    client = InvenTreeClient(settings, transport=httpx2.MockTransport(lambda r: None))  # type: ignore[arg-type]
    for text in (repr(client), str(client), repr(settings), str(settings)):
        assert SENTINEL_FRAGMENT not in text
    assert SENTINEL_FRAGMENT not in str(settings.model_dump())


# ------------------------------------------------------------------------------ logging


async def test_debug_logging_with_exc_info_never_contains_the_token(
    make_settings: MakeSettings, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)  # root: our loggers, httpx2, httpcore, asyncio
    statuses = iter([200, 401, 500])

    def handler(request: httpx2.Request) -> httpx2.Response:
        return json_response(encode(info_payload()), status=next(statuses))

    async with InvenTreeClient(make_settings(), transport=httpx2.MockTransport(handler)) as client:
        await client.get_json(Endpoint.API_ROOT)
        for _ in range(2):
            try:
                await client.get_json(Endpoint.API_ROOT)
            except InvenTreeMCPError:
                logging.getLogger("test").exception("failure with exc_info")
    text = "\n".join(
        record.getMessage() + (_formatted(record.exc_info[1]) if record.exc_info else "")
        for record in caplog.records
        if record.exc_info is None or record.exc_info[1] is not None
    )
    assert "failure with exc_info" in text
    assert SENTINEL_FRAGMENT not in text


@pytest.mark.loopback
async def test_real_transport_debug_logging_never_contains_the_token(
    make_settings: MakeSettings, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """httpcore/h11 debug logging over a real loopback TLS connection."""
    pytest.importorskip("cryptography")
    from .tls_utils import loopback_https_server, write_self_signed

    caplog.set_level(logging.DEBUG)
    cert_path, key_path = write_self_signed(tmp_path)
    with loopback_https_server(cert_path, key_path) as (port, seen_auth):
        settings = make_settings(
            INVENTREE_BASE_URL=f"https://localhost:{port}", INVENTREE_CA_BUNDLE=str(cert_path)
        )
        async with InvenTreeClient(settings) as client:
            await client.get_json(Endpoint.API_ROOT)
    assert seen_auth == [f"Token {SENTINEL_TOKEN}"]
    assert any(record.name.startswith("httpcore") for record in caplog.records)
    assert all(SENTINEL_FRAGMENT not in record.getMessage() for record in caplog.records)
    assert all(SENTINEL_FRAGMENT not in repr(record.args) for record in caplog.records)


def test_access_denied_error_carries_no_payload() -> None:
    from inventree_mcp.errors import IncompatibleVersionError

    error = IncompatibleVersionError("denied", reasons=("API version is unverified",))
    assert _reachable_secret(error) == []
    assert repr(error) == "IncompatibleVersionError('denied')"
