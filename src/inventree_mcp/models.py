"""Strict parser for the InvenTree API version diagnostic."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from inventree_mcp.client import JsonValue

__all__ = ["FieldState", "ServerInfo", "parse_server_info"]

_MAX_PLAUSIBLE_API_VERSION: Final = 100_000
# InvenTree's version string: inventreeVersion() returns INVENTREE_SW_VERSION lower-cased,
# for example "1.7.4" or a development suffix such as "1.8.0 dev".
_SERVER_VERSION: Final = re.compile(r"\d{1,4}\.\d{1,4}\.\d{1,4}(?:[ .+-][a-z0-9.+-]{1,32})?")


class FieldState(StrEnum):
    PRESENT = "present"
    MISSING = "missing"
    NULL = "null"
    WRONG_TYPE = "wrong_type"
    OUT_OF_RANGE = "out_of_range"
    MALFORMED = "malformed"


@dataclass(frozen=True, slots=True)
class ServerInfo:
    """The validated parts of ``GET /api/``. Other fields are ignored and not kept."""

    is_inventree: bool
    server_version: str | None
    server_version_state: FieldState
    api_version: int | None
    api_version_state: FieldState


def parse_server_info(payload: JsonValue) -> ServerInfo:
    if not isinstance(payload, dict):
        return ServerInfo(
            is_inventree=False,
            server_version=None,
            server_version_state=FieldState.MISSING,
            api_version=None,
            api_version_state=FieldState.MISSING,
        )
    server_version, server_state = _server_version(payload)
    api_version, api_state = _api_version(payload)
    return ServerInfo(
        is_inventree=payload.get("server") == "InvenTree",
        server_version=server_version,
        server_version_state=server_state,
        api_version=api_version,
        api_version_state=api_state,
    )


def _server_version(payload: dict[str, JsonValue]) -> tuple[str | None, FieldState]:
    if "version" not in payload:
        return None, FieldState.MISSING
    value = payload["version"]
    if value is None:
        return None, FieldState.NULL
    if type(value) is not str:
        return None, FieldState.WRONG_TYPE
    if not _SERVER_VERSION.fullmatch(value):
        return None, FieldState.MALFORMED
    return value, FieldState.PRESENT


def _api_version(payload: dict[str, JsonValue]) -> tuple[int | None, FieldState]:
    if "apiVersion" not in payload:
        return None, FieldState.MISSING
    value = payload["apiVersion"]
    if value is None:
        return None, FieldState.NULL
    # Exact type: bool is a subclass of int, Decimal and "570" are not accepted.
    if type(value) is not int:
        return None, FieldState.WRONG_TYPE
    if not 1 <= value <= _MAX_PLAUSIBLE_API_VERSION:
        return None, FieldState.OUT_OF_RANGE
    return value, FieldState.PRESENT
