"""Test isolation.

* Every test runs with ``INVENTREE_*``, proxy and ``SSL_CERT_*`` variables removed from the
  environment, and with the working directory set to an empty temporary directory, so the
  developer's real ``.env`` and shell configuration can never change a test target.
* Every test runs with real network access blocked: DNS resolution and socket connects
  raise :class:`NetworkBlockedError`. Tests marked ``loopback`` may reach 127.0.0.1, ::1 and
  localhost only (used for a local TLS server).
* Tests use synthetic configuration and the sentinel credential below.
"""

from __future__ import annotations

import asyncio
import os
import socket
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from inventree_mcp.config import Settings, load_settings

#: Synthetic credential. Tests assert it never appears in messages, reprs, logs or tracebacks.
SENTINEL_TOKEN = "inv-SENTINEL-7f3c9a1e5b2d4f60-DO-NOT-LEAK"
SYNTHETIC_BASE_URL = "https://inventree.test.invalid"

_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
_HTTP_ENV = frozenset(
    {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR"}
)


class NetworkBlockedError(RuntimeError):
    """Raised when code under test attempts real network access."""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in list(os.environ):
        upper = name.upper()
        if upper.startswith("INVENTREE_") or upper in _HTTP_ENV:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    allow_loopback = request.node.get_closest_marker("loopback") is not None
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_socketpair = socket.socketpair
    in_socketpair = threading.local()

    def guarded_socketpair(*args: Any, **kwargs: Any) -> Any:
        # On Windows socket.socketpair() is emulated with a loopback connect; asyncio uses
        # it for its internal self-pipe. That connection never leaves the process.
        in_socketpair.active = True
        try:
            return real_socketpair(*args, **kwargs)
        finally:
            in_socketpair.active = False

    def _permitted(host: object) -> bool:
        if getattr(in_socketpair, "active", False):
            return True
        return allow_loopback and isinstance(host, str) and host in _LOOPBACK

    def guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(host, bytes):
            host = host.decode("ascii", errors="replace")
        if _permitted(host):
            return real_getaddrinfo(host, *args, **kwargs)
        raise NetworkBlockedError(f"network access attempted during tests (resolve {host!r})")

    def _address_host(address: Any) -> object:
        return address[0] if isinstance(address, tuple) else address

    def guarded_connect(self: socket.socket, address: Any) -> None:
        if _permitted(_address_host(address)):
            return real_connect(self, address)
        raise NetworkBlockedError("network access attempted during tests (connect)")

    def guarded_connect_ex(self: socket.socket, address: Any) -> int:
        if _permitted(_address_host(address)):
            return real_connect_ex(self, address)
        raise NetworkBlockedError("network access attempted during tests (connect_ex)")

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "socketpair", guarded_socketpair)

    # anyio connects with loop.create_connection(); for IP literals it skips getaddrinfo and,
    # on Windows (Proactor loop), never calls socket.connect. Guard that path as well.
    real_create_connection = asyncio.base_events.BaseEventLoop.create_connection

    async def guarded_create_connection(
        self: asyncio.AbstractEventLoop,
        protocol_factory: Any,
        host: Any = None,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        if _permitted(host):
            return await real_create_connection(self, protocol_factory, host, *args, **kwargs)  # type: ignore[call-overload]
        raise NetworkBlockedError(f"network access attempted during tests (connect {host!r})")

    monkeypatch.setattr(
        asyncio.base_events.BaseEventLoop, "create_connection", guarded_create_connection
    )


@pytest.fixture
def make_settings(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Settings]:
    """Build Settings from synthetic environment variables (overridable per test)."""

    def factory(**env: str | None) -> Settings:
        values: dict[str, str | None] = {
            "INVENTREE_BASE_URL": SYNTHETIC_BASE_URL,
            "INVENTREE_API_TOKEN": SENTINEL_TOKEN,
        }
        values.update(env)
        for name, value in values.items():
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        return load_settings()

    return factory
