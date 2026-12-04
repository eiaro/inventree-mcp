"""Decimal quantities: parsing and the decimal-string output contract (ADR-0010).

Upstream JSON numbers are parsed as ``Decimal`` by the client (``parse_float=Decimal``), so
the exact JSON text survives; integers arrive as ``int``. In MCP output, quantities and numeric
parameter values are **decimal strings**:

* always positional, never exponent form: upstream ``1E-12`` becomes ``"0.000000000001"``,
  and ``1.5E+3`` becomes ``"1500"``;
* digits are kept as received, including trailing zeros (``100.000`` stays ``"100.000"``);
  there is no rounding;
* negative zero is emitted as ``"0"``;
* a value whose adjusted exponent is outside ±40 is rejected as an unexpected response;
* the pattern is ``^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$`` and the schema type is ``string``.

Identifiers and counts stay integers. No ``float`` is produced anywhere.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Final

from pydantic import PlainSerializer, WithJsonSchema

from inventree_mcp.client import JsonValue
from inventree_mcp.errors import UnexpectedResponseError

__all__ = ["DECIMAL_PATTERN", "DecimalString", "format_decimal", "parse_decimal"]

DECIMAL_PATTERN: Final = r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?$"
_MAX_ADJUSTED_EXPONENT: Final = 40


def parse_decimal(value: JsonValue, what: str, *, nullable: bool = True) -> Decimal | None:
    """An upstream number as ``Decimal`` (``bool`` and strings are refused)."""
    if value is None and nullable:
        return None
    if type(value) is int:
        return Decimal(value)
    if not isinstance(value, Decimal) or not value.is_finite():
        raise UnexpectedResponseError(f"InvenTree returned an unexpected {what}")
    if value and abs(value.adjusted()) > _MAX_ADJUSTED_EXPONENT:
        raise UnexpectedResponseError(f"InvenTree returned an implausible {what}")
    return value


def format_decimal(value: Decimal) -> str:
    """Plain positional notation; digits as received; ``-0`` becomes ``0``."""
    text = format(value, "f")
    if text.startswith("-") and not value:
        text = text[1:]
    return text


#: A ``Decimal`` published as a decimal string with an exact string schema.
DecimalString = Annotated[
    Decimal,
    PlainSerializer(format_decimal, return_type=str, when_used="always"),
    WithJsonSchema(
        {
            "type": "string",
            "pattern": DECIMAL_PATTERN,
            "description": "Decimal number encoded as a string (positional notation).",
        }
    ),
]
