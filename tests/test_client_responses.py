"""Response handling: JSON parsing, Decimal precision, size limits, cleanup (§5.8, §5.9)."""

from __future__ import annotations

import gzip
import zlib
from collections.abc import Callable
from decimal import Decimal

import httpx2
import pytest

from inventree_mcp.client import Endpoint, parse_json
from inventree_mcp.config import Settings
from inventree_mcp.errors import InvenTreeMCPError, ResponseTooLargeError, UnexpectedResponseError

from .helpers import JSON_HEADERS, TrackingStream, json_response, make_client, raw_response

MakeSettings = Callable[..., Settings]
pytestmark = pytest.mark.anyio

LIMIT = 1024


async def _fetch(settings: Settings, response: httpx2.Response, limit: int = LIMIT) -> object:
    client, _ = make_client(settings, lambda request: response, max_response_bytes=limit)
    async with client:
        return await client.get_json(Endpoint.API_ROOT)


# ------------------------------------------------------------------ JSON and Decimal


async def test_successful_json_object(make_settings: MakeSettings) -> None:
    result = await _fetch(
        make_settings(), json_response(b'{"server": "InvenTree", "apiVersion": 570}')
    )
    assert result == {"server": "InvenTree", "apiVersion": 570}
    assert isinstance(result, dict)
    assert type(result["apiVersion"]) is int


async def test_successful_json_array(make_settings: MakeSettings) -> None:
    assert await _fetch(make_settings(), json_response(b"[1, 2.5]")) == [1, Decimal("2.5")]


@pytest.mark.parametrize(
    "literal",
    [
        "0.1",
        "0.30000000000000004",
        "12345678901234567890.123456789012345678901234567890",
        "1E-12",
        "1.5e+300",
        "-0.000001",
        "100.000",
        "-0.0",
    ],
)
def test_decimal_precision_is_preserved(literal: str) -> None:
    parsed = parse_json(f'{{"q": {literal}}}'.encode())
    assert isinstance(parsed, dict)
    value = parsed["q"]
    assert isinstance(value, Decimal)
    assert str(value) == str(Decimal(literal))  # exact upstream representation, no float step
    assert value == Decimal(literal)


def test_integers_stay_exact_ints() -> None:
    parsed = parse_json(b'{"big": 123456789012345678901234567890, "n": -3}')
    assert parsed == {"big": 123456789012345678901234567890, "n": -3}


def test_no_float_values_anywhere() -> None:
    parsed = parse_json(b'{"a": [0.5, {"b": 1.25}], "c": 2}')

    def walk(value: object) -> None:
        assert not isinstance(value, float)
        if isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(parsed)


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_non_standard_numbers_rejected(literal: str) -> None:
    with pytest.raises(UnexpectedResponseError, match="non-standard JSON value"):
        parse_json(f'{{"q": {literal}}}'.encode())


@pytest.mark.parametrize(
    "body",
    [
        b"{",
        b"{'a': 1}",
        b"[1,]",
        b"undefined",
        b"\xef\xbb\xbf{}",
        b"\xff\xfe{}",
        b'"text"',
        b"42",
        b"null",
    ],
)
def test_invalid_json_rejected(body: bytes) -> None:
    with pytest.raises(UnexpectedResponseError):
        parse_json(body)


def test_duplicate_keys_rejected() -> None:
    with pytest.raises(UnexpectedResponseError, match="duplicate"):
        parse_json(b'{"a": 1, "a": 2}')


def test_deeply_nested_json_rejected_cleanly() -> None:
    with pytest.raises(UnexpectedResponseError):
        parse_json(b"[" * 200_000 + b"]" * 200_000)


async def test_empty_body_rejected(make_settings: MakeSettings) -> None:
    with pytest.raises(UnexpectedResponseError, match="empty"):
        await _fetch(make_settings(), json_response(b""))


async def test_invalid_json_response(make_settings: MakeSettings) -> None:
    with pytest.raises(UnexpectedResponseError, match="not valid JSON"):
        await _fetch(make_settings(), json_response(b"<html>oops</html>"))


@pytest.mark.parametrize(
    "content_type",
    [None, "text/html", "application/xml", "application/json-patch+json", "text/json"],
)
async def test_unexpected_content_type(
    make_settings: MakeSettings, content_type: str | None
) -> None:
    headers = {} if content_type is None else {"Content-Type": content_type}
    with pytest.raises(UnexpectedResponseError, match=r"content type|not JSON"):
        await _fetch(make_settings(), raw_response(200, headers, b"{}"))


@pytest.mark.parametrize(
    "content_type",
    ["application/json; charset=utf-8", "Application/JSON", 'application/json; charset="UTF-8"'],
)
async def test_accepted_content_types(make_settings: MakeSettings, content_type: str) -> None:
    response = raw_response(200, {"Content-Type": content_type}, b"{}")
    assert await _fetch(make_settings(), response) == {}


async def test_unsupported_charset(make_settings: MakeSettings) -> None:
    response = raw_response(200, {"Content-Type": "application/json; charset=iso-8859-1"}, b"{}")
    with pytest.raises(UnexpectedResponseError, match="character encoding"):
        await _fetch(make_settings(), response)


async def test_non_200_success_status_rejected(make_settings: MakeSettings) -> None:
    with pytest.raises(Exception, match="HTTP 204"):
        await _fetch(make_settings(), httpx2.Response(204, headers=JSON_HEADERS))


# ------------------------------------------------------------------ size limits (§5.8)


async def test_body_at_limit_is_accepted(make_settings: MakeSettings) -> None:
    body = b'{"p":"' + b"x" * (LIMIT - 8) + b'"}'
    assert len(body) == LIMIT
    result = await _fetch(make_settings(), json_response(body))
    assert isinstance(result, dict)


async def test_oversized_declared_length_rejected_before_reading(
    make_settings: MakeSettings,
) -> None:
    stream = TrackingStream([b"{}"])
    response = httpx2.Response(
        200, headers={**JSON_HEADERS, "Content-Length": str(LIMIT + 1)}, stream=stream
    )
    with pytest.raises(ResponseTooLargeError):
        await _fetch(make_settings(), response)
    assert stream.chunks_served == 0
    assert stream.closed


async def test_oversized_stream_without_content_length(make_settings: MakeSettings) -> None:
    chunks = [b"[" + b"1," * 100] + [b"1," * 100] * 1000  # far beyond the limit
    stream = TrackingStream(chunks)
    response = httpx2.Response(200, headers=JSON_HEADERS, stream=stream)
    with pytest.raises(ResponseTooLargeError):
        await _fetch(make_settings(), response)
    assert stream.chunks_served < 10  # reading stopped early, not after the whole body
    assert stream.closed


async def test_missing_content_length_small_body_ok(make_settings: MakeSettings) -> None:
    stream = TrackingStream([b'{"a":', b" 1}"])
    response = httpx2.Response(200, headers=JSON_HEADERS, stream=stream)
    assert await _fetch(make_settings(), response) == {"a": 1}
    assert stream.closed


async def test_understated_content_length_rejected(make_settings: MakeSettings) -> None:
    stream = TrackingStream([b'{"a": 1}', b" " * 50])
    response = httpx2.Response(200, headers={**JSON_HEADERS, "Content-Length": "8"}, stream=stream)
    with pytest.raises(UnexpectedResponseError, match="Content-Length"):
        await _fetch(make_settings(), response)
    assert stream.closed


async def test_understated_content_length_cannot_bypass_limit(make_settings: MakeSettings) -> None:
    stream = TrackingStream([b"x" * 600, b"x" * 600])
    response = httpx2.Response(200, headers={**JSON_HEADERS, "Content-Length": "10"}, stream=stream)
    with pytest.raises(UnexpectedResponseError):
        await _fetch(make_settings(), response)
    assert stream.chunks_served == 1


async def test_overstated_content_length_rejected(make_settings: MakeSettings) -> None:
    stream = TrackingStream([b"{}"])
    response = httpx2.Response(
        200, headers={**JSON_HEADERS, "Content-Length": "100"}, stream=stream
    )
    with pytest.raises(UnexpectedResponseError, match="Content-Length"):
        await _fetch(make_settings(), response)


@pytest.mark.parametrize("value", ["abc", "-1", "1e3", " 12x"])
async def test_invalid_content_length_rejected(make_settings: MakeSettings, value: str) -> None:
    response = httpx2.Response(
        200, headers={**JSON_HEADERS, "Content-Length": value}, stream=TrackingStream([b"{}"])
    )
    with pytest.raises(UnexpectedResponseError, match="Content-Length"):
        await _fetch(make_settings(), response)


async def test_conflicting_content_length_rejected(make_settings: MakeSettings) -> None:
    headers = [
        ("Content-Type", "application/json"),
        ("Content-Length", "2"),
        ("Content-Length", "3"),
    ]
    response = httpx2.Response(200, headers=headers, stream=TrackingStream([b"{}"]))
    with pytest.raises(UnexpectedResponseError, match="conflicting"):
        await _fetch(make_settings(), response)


# ------------------------------------------------------------------ compressed bodies


@pytest.mark.parametrize(
    ("coding", "compress"),
    [("gzip", gzip.compress), ("deflate", zlib.compress)],
)
async def test_compressed_small_body_decoded(
    make_settings: MakeSettings, coding: str, compress: Callable[[bytes], bytes]
) -> None:
    body = compress(b'{"q": 0.1}')
    response = json_response(body, content_encoding=coding)
    assert await _fetch(make_settings(), response) == {"q": Decimal("0.1")}


async def test_compressed_bomb_rejected_on_decoded_size(make_settings: MakeSettings) -> None:
    decoded = b'{"p":"' + b"0" * (512 * 1024) + b'"}'  # 512 KiB decoded
    compressed = gzip.compress(decoded)
    assert len(compressed) < LIMIT  # passes the raw-size check
    stream = TrackingStream([compressed])
    response = httpx2.Response(
        200, headers={**JSON_HEADERS, "Content-Encoding": "gzip"}, stream=stream
    )
    with pytest.raises(ResponseTooLargeError, match="decompression"):
        await _fetch(make_settings(), response)
    assert stream.closed


async def test_truncated_compressed_body_rejected(make_settings: MakeSettings) -> None:
    compressed = gzip.compress(b'{"a": 1}')[:-6]
    with pytest.raises(UnexpectedResponseError, match=r"truncated|decompressed"):
        await _fetch(make_settings(), json_response(compressed, content_encoding="gzip"))


async def test_trailing_data_after_compressed_body_rejected(make_settings: MakeSettings) -> None:
    compressed = gzip.compress(b'{"a": 1}') + b"garbage"
    with pytest.raises(UnexpectedResponseError, match="after the end"):
        await _fetch(make_settings(), json_response(compressed, content_encoding="gzip"))


async def test_corrupt_compressed_body_rejected(make_settings: MakeSettings) -> None:
    with pytest.raises(UnexpectedResponseError, match="decompressed"):
        await _fetch(make_settings(), json_response(b"not gzip at all", content_encoding="gzip"))


@pytest.mark.parametrize("coding", ["br", "zstd", "compress", "gzip, gzip"])
async def test_unsupported_content_encoding_rejected(
    make_settings: MakeSettings, coding: str
) -> None:
    with pytest.raises(UnexpectedResponseError, match="content encoding"):
        await _fetch(make_settings(), json_response(b"{}", content_encoding=coding))


# ------------------------------------------------------------------ cleanup


async def test_stream_closed_after_success(make_settings: MakeSettings) -> None:
    stream = TrackingStream([b"{}"])
    await _fetch(make_settings(), httpx2.Response(200, headers=JSON_HEADERS, stream=stream))
    assert stream.closed


@pytest.mark.parametrize("status", [302, 401, 404, 429, 500])
async def test_stream_closed_after_error_status(make_settings: MakeSettings, status: int) -> None:
    stream = TrackingStream([b'{"detail": "x"}'])
    with pytest.raises(InvenTreeMCPError):  # the exact mapping is covered in test_client_errors
        await _fetch(make_settings(), httpx2.Response(status, headers=JSON_HEADERS, stream=stream))
    assert stream.closed
    assert stream.chunks_served == 0  # error bodies are never read


async def test_stream_closed_after_parse_failure(make_settings: MakeSettings) -> None:
    stream = TrackingStream([b"{not json"])
    with pytest.raises(UnexpectedResponseError):
        await _fetch(make_settings(), httpx2.Response(200, headers=JSON_HEADERS, stream=stream))
    assert stream.closed
