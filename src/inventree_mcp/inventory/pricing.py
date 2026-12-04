"""Native InvenTree part pricing and quantity breaks."""

from typing import Literal

from pydantic import BaseModel

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint, JsonValue
from inventree_mcp.errors import UnexpectedResponseError
from inventree_mcp.inventory.decimals import DecimalString, parse_decimal
from inventree_mcp.inventory.models import Retrieval
from inventree_mcp.inventory.purchasing import _currency
from inventree_mcp.inventory.upstream import _object, _required_id, _text
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.pagination import PaginationLimits

PriceKind = Literal["internal", "sale"]
PRICE_LISTS = {"internal": Endpoint.INTERNAL_PRICE_LIST, "sale": Endpoint.SALE_PRICE_LIST}


class PartPricing(BaseModel):
    part_id: int
    currency: str | None
    updated: str | None
    scheduled_for_update: bool
    bom_cost_min: DecimalString | None
    bom_cost_max: DecimalString | None
    purchase_cost_min: DecimalString | None
    purchase_cost_max: DecimalString | None
    internal_cost_min: DecimalString | None
    internal_cost_max: DecimalString | None
    supplier_price_min: DecimalString | None
    supplier_price_max: DecimalString | None
    variant_cost_min: DecimalString | None
    variant_cost_max: DecimalString | None
    override_min: DecimalString | None
    override_min_currency: str | None
    override_max: DecimalString | None
    override_max_currency: str | None
    overall_min: DecimalString | None
    overall_max: DecimalString | None
    sale_price_min: DecimalString | None
    sale_price_max: DecimalString | None
    sale_history_min: DecimalString | None
    sale_history_max: DecimalString | None


class PartPrice(BaseModel):
    price_id: int
    part_id: int
    quantity: DecimalString
    price: DecimalString | None
    price_currency: str | None


class PartPriceList(BaseModel):
    prices: tuple[PartPrice, ...]
    retrieval: Retrieval


def parse_price(payload: JsonValue) -> PartPrice:
    row = _object(payload, "part price break")
    if not {"quantity", "price", "price_currency"} <= row.keys():
        raise UnexpectedResponseError("InvenTree omitted a part price break field")
    quantity = parse_decimal(row["quantity"], "price break quantity", nullable=False)
    if quantity is None or quantity < 1:
        raise UnexpectedResponseError("InvenTree returned an invalid price break quantity")
    return PartPrice(
        price_id=_required_id(row, "pk", "part price break identifier"),
        part_id=_required_id(row, "part", "part price break owner"),
        quantity=quantity,
        price=parse_decimal(row["price"], "price break amount"),
        price_currency=_currency(row["price_currency"], "price break currency"),
    )


async def get_part_pricing(
    ops: ProtectedOperations, budget: OperationBudget, part_id: int
) -> PartPricing:
    row = _object(
        await ops.get_json(Endpoint.PART_PRICING, budget=budget, object_id=part_id),
        "part pricing",
    )
    if not PartPricing.model_fields.keys() - {"part_id"} <= row.keys():
        raise UnexpectedResponseError("InvenTree omitted a part pricing field")
    scheduled = row["scheduled_for_update"]
    if type(scheduled) is not bool:
        raise UnexpectedResponseError("InvenTree returned an invalid pricing update flag")
    amounts = {
        field: parse_decimal(row[field], "part pricing amount")
        for field in PartPricing.model_fields
        if field.endswith(("_min", "_max"))
    }
    return PartPricing.model_validate(
        {
            **amounts,
            "part_id": part_id,
            "currency": _currency(row["currency"], "pricing currency"),
            "updated": _text(row["updated"], "pricing update time", 64, nullable=True),
            "scheduled_for_update": scheduled,
            "override_min_currency": _currency(row["override_min_currency"], "override currency"),
            "override_max_currency": _currency(row["override_max_currency"], "override currency"),
        }
    )


async def list_part_prices(
    ops: ProtectedOperations,
    budget: OperationBudget,
    part_id: int,
    kind: PriceKind,
    limit: int,
    offset: int,
) -> PartPriceList:
    page = await ops.get_paginated(
        PRICE_LISTS[kind],
        {"part": part_id},
        budget=budget,
        ordering=None,
        limits=PaginationLimits(page_size=limit, max_pages=1, max_items=limit),
        requested_limit=limit,
        start_offset=offset,
    )
    prices = tuple(parse_price(item) for item in page.items)
    if any(price.part_id != part_id for price in prices):
        raise UnexpectedResponseError("InvenTree ignored the part price break filter")
    return PartPriceList(prices=prices, retrieval=Retrieval.from_paged(page, offset))
