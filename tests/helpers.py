"""Shared helpers for client tests: mock transports and controllable response streams."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from typing import Any

import httpx2

from inventree_mcp.client import InvenTreeClient
from inventree_mcp.config import Settings

Handler = Callable[[httpx2.Request], httpx2.Response | Awaitable[httpx2.Response]]

JSON_HEADERS = {"Content-Type": "application/json"}


class TrackingStream(httpx2.AsyncByteStream):
    """An async body stream that records how much was read and whether it was closed."""

    def __init__(self, chunks: Iterable[bytes]) -> None:
        self._chunks = list(chunks)
        self.closed = False
        self.chunks_served = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.chunks_served += 1
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class RecordingTransport(httpx2.MockTransport):
    """MockTransport that records a snapshot of every request it receives.

    The client removes the ``Authorization`` header from its request object once the
    exchange ends, so the snapshot is taken at send time, as seen "on the wire".
    """

    def __init__(self, handler: Handler) -> None:
        self.requests: list[httpx2.Request] = []
        self.originals: list[httpx2.Request] = []

        def recording(request: httpx2.Request) -> httpx2.Response | Awaitable[httpx2.Response]:
            self.originals.append(request)
            self.requests.append(
                httpx2.Request(request.method, request.url, headers=request.headers.copy())
            )
            return handler(request)

        super().__init__(recording)  # type: ignore[arg-type]  # sync or async handler


def raw_response(
    status: int, headers: dict[str, str], body: bytes, *, content_length: bool = True
) -> httpx2.Response:
    """A streamed response, like one received from the network (never pre-read).

    ``httpx2.Response(content=...)`` reads and decodes its body on construction, which a real
    network response never does, so tests always build streamed responses.
    """
    merged = dict(headers)
    if content_length:
        merged.setdefault("Content-Length", str(len(body)))
    return httpx2.Response(status, headers=merged, stream=TrackingStream([body]))


def json_response(body: bytes, status: int = 200, **headers: Any) -> httpx2.Response:
    merged = {**JSON_HEADERS, **{k.replace("_", "-"): v for k, v in headers.items()}}
    return raw_response(status, merged, body)


def make_client(
    settings: Settings, handler: Handler, *, max_response_bytes: int | None = None
) -> tuple[InvenTreeClient, RecordingTransport]:
    transport = RecordingTransport(handler)
    if max_response_bytes is None:
        client = InvenTreeClient(settings, transport=transport)
    else:
        client = InvenTreeClient(
            settings, transport=transport, max_response_bytes=max_response_bytes
        )
    return client, transport
