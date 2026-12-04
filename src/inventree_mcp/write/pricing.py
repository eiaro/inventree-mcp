"""Planning safeguards for native internal and sale price breaks."""

from decimal import Decimal

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint, JsonValue
from inventree_mcp.errors import InvalidInputError, UnexpectedResponseError
from inventree_mcp.inventory.decimals import format_decimal
from inventree_mcp.inventory.part_service import fetch_part
from inventree_mcp.inventory.pricing import parse_price
from inventree_mcp.inventory.purchasing import supported_currencies
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.write.structure_models import (
    PartPriceCreate,
    PartPriceUpdate,
    PriceBreakPatch,
    Scalar,
)

PREFIXES = ("internal_price_", "sale_price_")
DETAILS = {
    "internal_price": (Endpoint.INTERNAL_PRICE_DETAIL, ("part", *PriceBreakPatch.model_fields)),
    "sale_price": (Endpoint.SALE_PRICE_DETAIL, ("part", *PriceBreakPatch.model_fields)),
}
_PRICE_STEP = Decimal("0.000001")


def snapshot(payload: JsonValue) -> dict[str, Scalar]:
    price = parse_price(payload)
    return {
        "part": price.part_id,
        "quantity": format_decimal(price.quantity.normalize()),
        "price": None if price.price is None else format_decimal(price.price.normalize()),
        "price_currency": price.price_currency,
    }


def matches(payload: JsonValue, expected: dict[str, Scalar]) -> bool | None:
    try:
        actual = snapshot(payload)
    except UnexpectedResponseError:
        return None
    for key in ("quantity", "price"):
        value = expected.get(key)
        if isinstance(value, str):
            expected[key] = format_decimal(Decimal(value).normalize())
    return actual == expected


def require_verifiable_price(amount: str) -> None:
    """Refuse amounts whose native float encoding collides with another stored amount."""
    price = Decimal(amount)
    encoded = float(price)
    if Decimal(str(encoded)) != price or encoded in (
        float(price - _PRICE_STEP),
        float(price + _PRICE_STEP),
    ):
        raise InvalidInputError("price cannot be verified at InvenTree's six-place precision")


def update_body(change: PartPriceUpdate, before: dict[str, Scalar]) -> PriceBreakPatch:
    fields = change.changes.model_dump(exclude_unset=True)
    if "price" in fields or "price_currency" in fields:
        for key in ("price", "price_currency"):
            if key not in fields:
                fields[key] = before[key]
        if type(fields["price_currency"]) is not str:
            raise UnexpectedResponseError("InvenTree returned an invalid price break currency")
    return PriceBreakPatch.model_validate(fields)


async def validate(
    ops: ProtectedOperations,
    budget: OperationBudget,
    change: PartPriceCreate | PartPriceUpdate,
    before: dict[str, Scalar] | None,
) -> None:
    body: PriceBreakPatch
    if isinstance(change, PartPriceCreate):
        body = change.fields
        part = await fetch_part(ops, budget, change.fields.part)
        if change.action == "sale_price_create" and not part.flags["salable"]:
            raise InvalidInputError("sale price breaks require a salable part")
    else:
        if before is None:
            raise UnexpectedResponseError("InvenTree omitted the part price break state")
        body = update_body(change, before)
    if "price" in body.model_fields_set and body.price is not None:
        require_verifiable_price(body.price)
    if (
        "price_currency" in body.model_fields_set
        and body.price_currency not in await supported_currencies(ops, budget)
    ):
        raise InvalidInputError("price currency is not enabled in InvenTree")
