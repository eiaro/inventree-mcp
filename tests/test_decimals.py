"""Decimal-string contract (ADR-0010) and the native parameter-filter allowlist."""

from __future__ import annotations

import re
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel

from inventree_mcp.client import Endpoint, InvenTreeClient, parse_json
from inventree_mcp.config import Settings
from inventree_mcp.errors import SecurityPolicyError, UnexpectedResponseError
from inventree_mcp.inventory.decimals import (
    DECIMAL_PATTERN,
    DecimalString,
    format_decimal,
    parse_decimal,
)

from .helpers import RecordingTransport
from .part_fixtures import MockInventory

MakeSettings = Callable[..., Settings]


class Quantity(BaseModel):
    value: DecimalString | None


def through_json(text: str) -> Any:
    """Upstream JSON text -> client parsing -> parse_decimal -> pydantic JSON output."""
    parsed = parse_json(f'{{"q": {text}}}'.encode(), endpoint="/api/x/")
    assert isinstance(parsed, dict)
    return Quantity(value=parse_decimal(parsed["q"], "quantity")).model_dump(mode="json")["value"]


@pytest.mark.parametrize(
    ("upstream", "published"),
    [
        ("0.1", "0.1"),
        ("100.000", "100.000"),
        ("734.250", "734.250"),
        ("12345678901234567.123456789", "12345678901234567.123456789"),
        ("1E-12", "0.000000000001"),
        ("1e-7", "0.0000001"),
        ("1.5E+3", "1500"),
        ("-0.0", "0.0"),
        ("-0", "0"),
        ("-2.5", "-2.5"),
        ("42", "42"),
        ("0", "0"),
    ],
)
def test_exact_decimal_path(upstream: str, published: str) -> None:
    out = through_json(upstream)
    assert out == published
    assert isinstance(out, str)
    assert re.fullmatch(DECIMAL_PATTERN, out)


def test_null_stays_null() -> None:
    assert through_json("null") is None


@pytest.mark.parametrize("value", [True, "1.5", [1], 1.5, Decimal("NaN"), Decimal("Infinity")])
def test_non_numbers_are_refused(value: Any) -> None:
    with pytest.raises(UnexpectedResponseError):
        parse_decimal(value, "quantity")


@pytest.mark.parametrize("text", ["1E+41", "1E-42"])
def test_implausible_magnitudes_are_refused(text: str) -> None:
    with pytest.raises(UnexpectedResponseError, match="implausible"):
        parse_decimal(Decimal(text), "quantity")


def test_required_quantity_cannot_be_null() -> None:
    with pytest.raises(UnexpectedResponseError):
        parse_decimal(None, "quantity", nullable=False)


def test_schema_is_an_exact_string() -> None:
    schema = Quantity.model_json_schema(mode="serialization")["properties"]["value"]
    assert schema["anyOf"][0] == {
        "type": "string",
        "pattern": DECIMAL_PATTERN,
        "description": "Decimal number encoded as a string (positional notation).",
    }


def test_format_never_uses_exponents() -> None:
    assert format_decimal(Decimal("1E+5")) == "100000"
    assert "E" not in format_decimal(Decimal("1E-30"))


# ---------------------------------------------------------- parameter filter allowlist


@pytest.mark.parametrize(
    "name",
    ["parameter_1", "parameter_12_gte", "parameter_99_icontains", "parameter_5_ne"],
)
def test_parameter_filter_names_are_accepted(name: str) -> None:
    pattern = Endpoint.PART_LIST.value.param_name_pattern
    assert pattern is not None
    assert pattern.fullmatch(name)


@pytest.mark.parametrize(
    "name",
    [
        "parameter_0",
        "parameter_01",
        "parameter_5_regex",
        "parameter_5_",
        "parameter_x",
        "parameter_5x",
        "parameter_5_gte_lt",
        "parameter_12345678901",
        "parameters",
        "Parameter_5",
        "export",
        "parameter_5%5Fgte",
    ],
)
@pytest.mark.anyio
async def test_other_parameter_names_are_refused(make_settings: MakeSettings, name: str) -> None:
    mock = MockInventory()
    transport = RecordingTransport(mock.handler)
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        sent = len(transport.requests)
        with pytest.raises(SecurityPolicyError, match="query parameter not permitted"):
            await client.get_json(Endpoint.PART_LIST, {name: "1", "limit": 1})
    assert len(transport.requests) == sent
