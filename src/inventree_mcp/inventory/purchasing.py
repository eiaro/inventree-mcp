"""Bounded, permission-scoped purchase order reads."""

import re
from decimal import Decimal

from pydantic import BaseModel

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint, JsonValue, QueryValue
from inventree_mcp.errors import InvalidInputError, UnexpectedResponseError
from inventree_mcp.inventory.decimals import DECIMAL_PATTERN, DecimalString, parse_decimal
from inventree_mcp.inventory.models import Retrieval
from inventree_mcp.inventory.stock import _history_id
from inventree_mcp.inventory.upstream import (
    _identifier,
    _object,
    _required_id,
    _required_text,
    _text,
)
from inventree_mcp.operations import ProtectedOperations


class PurchaseOrder(BaseModel):
    order_id: int
    reference: str
    description: str
    supplier_id: int | None
    supplier_reference: str | None
    status_code: int
    status_custom_key: int | None
    target_date: str | None
    destination_id: int | None
    # Native order total; null when InvenTree has no total. It is in the order currency, which is
    # ``order_currency`` or, when that is null, the supplier or default currency in InvenTree.
    total_price: DecimalString | None = None
    order_currency: str | None = None


class PurchaseLine(BaseModel):
    line_id: int
    order_id: int
    supplier_part_id: int | None
    part_id: int | None
    build_order_id: int | None
    reference: str
    ordered: DecimalString
    received: DecimalString
    outstanding: DecimalString
    destination_id: int | None
    target_date: str | None
    # Native unit price per supplier pack and line total; null means unpriced, unlike zero.
    unit_price: DecimalString | None = None
    currency: str | None = None
    total_price: DecimalString | None = None


class Currencies(BaseModel):
    # Codes InvenTree accepts for prices (its CURRENCY_CODES setting).
    supported_codes: list[str]
    # Default currency, and rates from it to each currency InvenTree has a rate for. Totals
    # in another currency need a rate; InvenTree reports a null order total without one.
    base_currency: str
    exchange_rates: dict[str, DecimalString]
    rates_updated: str | None


class PurchaseOrders(BaseModel):
    orders: list[PurchaseOrder]
    retrieval: Retrieval


class PurchaseLines(BaseModel):
    lines: list[PurchaseLine]
    retrieval: Retrieval


class PurchaseHistoryEntry(BaseModel):
    entry_id: int
    timestamp: str
    action: str
    event: str | None
    notes: str | None


class PurchaseHistory(BaseModel):
    entries: list[PurchaseHistoryEntry]
    retrieval: Retrieval


def _price(value: JsonValue, what: str) -> Decimal | None:
    """A native money amount: API 570 sends decimal strings; JSON numbers are also accepted."""
    if isinstance(value, str):
        if len(value) > 32 or re.fullmatch(DECIMAL_PATTERN, value) is None:
            raise UnexpectedResponseError(f"InvenTree returned an invalid {what}")
        value = Decimal(value)
    return parse_decimal(value, what)


def _currency(value: JsonValue, what: str) -> str | None:
    return _text(value, what, 10, nullable=True) or None


# InvenTree's fallback when CURRENCY_CODES is empty (common.currency.currency_codes).
_DEFAULT_CURRENCY_CODES = ("AUD", "CAD", "CNY", "EUR", "GBP", "JPY", "NZD", "USD")
_CODE = re.compile(r"[A-Z]{3}")


async def supported_currencies(ops: ProtectedOperations, budget: OperationBudget) -> list[str]:
    """The live CURRENCY_CODES setting, normalised as InvenTree's ``currency_codes()`` does."""
    row = _object(
        await ops.get_json(Endpoint.CURRENCY_CODES_SETTING, budget=budget), "currency setting"
    )
    if row.get("key") != "CURRENCY_CODES":
        raise UnexpectedResponseError("InvenTree returned a different setting")
    value = row.get("value")
    if value is None:
        value = ""
    if not isinstance(value, str) or len(value) > 2000:
        raise UnexpectedResponseError("InvenTree returned invalid supported currency codes")
    codes: list[str] = []
    for part in value.split(","):
        code = part.strip().upper()
        if _CODE.fullmatch(code) and code not in codes:
            codes.append(code)
    return codes or list(_DEFAULT_CURRENCY_CODES)


async def get_currencies(ops: ProtectedOperations, budget: OperationBudget) -> Currencies:
    codes = await supported_currencies(ops, budget)
    row = _object(await ops.get_json(Endpoint.CURRENCY_EXCHANGE, budget=budget), "exchange rates")
    rates = row.get("exchange_rates")
    if not isinstance(rates, dict) or len(rates) > 500:
        raise UnexpectedResponseError("InvenTree returned invalid exchange rates")
    parsed: dict[str, Decimal] = {}
    for code, rate in rates.items():
        value = parse_decimal(rate, "exchange rate", nullable=False)
        if _CODE.fullmatch(code) is None or value is None or value <= 0:
            raise UnexpectedResponseError("InvenTree returned an invalid exchange rate")
        parsed[code] = value
    base = _required_text(row, "base_currency", "base currency", 3)
    if _CODE.fullmatch(base) is None:
        raise UnexpectedResponseError("InvenTree returned an invalid base currency")
    return Currencies(
        supported_codes=codes,
        base_currency=base,
        exchange_rates=parsed,
        rates_updated=_text(row.get("updated"), "exchange rate update time", 64, nullable=True),
    )


def parse_order(row: dict[str, JsonValue]) -> PurchaseOrder:
    return PurchaseOrder(
        order_id=_required_id(row, "pk", "purchase order identifier"),
        reference=_required_text(row, "reference", "purchase order reference", 100),
        description=_required_text(row, "description", "purchase description", 250),
        supplier_id=_identifier(row.get("supplier"), "supplier", nullable=True),
        supplier_reference=_text(
            row.get("supplier_reference"), "supplier reference", 100, nullable=True
        ),
        status_code=_required_id(row, "status", "purchase order status"),
        status_custom_key=_identifier(row.get("status_custom_key"), "custom status", nullable=True),
        target_date=_text(row.get("target_date"), "purchase target date", 32, nullable=True),
        destination_id=_identifier(row.get("destination"), "purchase destination", nullable=True),
        total_price=_price(row.get("total_price"), "purchase order total"),
        order_currency=_currency(row.get("order_currency"), "purchase order currency"),
    )


def parse_line(row: dict[str, JsonValue]) -> PurchaseLine:
    ordered = parse_decimal(row.get("quantity"), "ordered quantity")
    received = parse_decimal(row.get("received"), "received quantity")
    if ordered is None or received is None or ordered < 0 or received < 0:
        raise UnexpectedResponseError("InvenTree returned invalid purchasing quantities")
    return PurchaseLine(
        line_id=_required_id(row, "pk", "purchase line identifier"),
        order_id=_required_id(row, "order", "purchase line order"),
        supplier_part_id=_identifier(row.get("part"), "supplier part", nullable=True),
        part_id=_identifier(row.get("internal_part"), "internal part", nullable=True),
        build_order_id=_identifier(row.get("build_order"), "build order", nullable=True),
        reference=_required_text(row, "reference", "purchase line reference", 100),
        ordered=ordered,
        received=received,
        outstanding=max(Decimal(0), ordered - received),
        destination_id=_identifier(row.get("destination"), "purchase destination", nullable=True),
        target_date=_text(row.get("target_date"), "purchase target date", 32, nullable=True),
        unit_price=_price(row.get("purchase_price"), "purchase line unit price"),
        currency=_currency(row.get("purchase_price_currency"), "purchase line currency"),
        total_price=_price(row.get("total_price"), "purchase line total"),
    )


async def get_order(ops: ProtectedOperations, budget: OperationBudget, pk: int) -> PurchaseOrder:
    result = parse_order(
        _object(
            await ops.get_json(
                Endpoint.PURCHASE_ORDER_DETAIL,
                budget=budget,
                object_id=pk,
            ),
            "purchase order",
        )
    )
    if result.order_id != pk:
        raise UnexpectedResponseError("InvenTree returned a different purchase order")
    return result


async def get_line(ops: ProtectedOperations, budget: OperationBudget, pk: int) -> PurchaseLine:
    result = parse_line(
        _object(
            await ops.get_json(
                Endpoint.PURCHASE_LINE_DETAIL,
                budget=budget,
                object_id=pk,
            ),
            "purchase line",
        )
    )
    if result.line_id != pk:
        raise UnexpectedResponseError("InvenTree returned a different purchase line")
    return result


async def list_orders(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    search: str | None,
    supplier_id: int | None,
    status_code: int | None,
    part_id: int | None,
    limit: int,
    offset: int,
) -> PurchaseOrders:
    params: dict[str, QueryValue] = {}
    for key, val in (
        ("search", search),
        ("supplier", supplier_id),
        ("status", status_code),
        ("part", part_id),
    ):
        if val is not None:
            params[key] = val
    page = await ops.get_paginated(
        Endpoint.PURCHASE_ORDER_LIST,
        params,
        budget=budget,
        ordering="reference",
        requested_limit=limit,
        start_offset=offset,
    )
    results = [parse_order(row) for row in page.items]
    if any(
        (supplier_id is not None and order.supplier_id != supplier_id)
        or (
            status_code is not None
            and (order.status_custom_key or order.status_code) != status_code
        )
        for order in results
    ):
        raise UnexpectedResponseError("InvenTree returned purchase orders outside the query")
    return PurchaseOrders(orders=results, retrieval=Retrieval.from_paged(page, offset))


async def list_lines(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    order_id: int,
    part_id: int | None,
    limit: int,
    offset: int,
) -> PurchaseLines:
    params: dict[str, QueryValue] = {"order": order_id}
    if part_id is not None:
        params["base_part"] = part_id
    try:
        page = await ops.get_paginated(
            Endpoint.PURCHASE_LINE_LIST,
            params,
            budget=budget,
            ordering=None,
            requested_limit=limit,
            start_offset=offset,
        )
    except InvalidInputError as error:
        # The native order filter rejects an unknown order (HTTP 400): report it as missing.
        if error.status_code != 400:
            raise
        await get_order(ops, budget, order_id)
        raise
    lines = [parse_line(row) for row in page.items]
    if any(
        line.order_id != order_id or (part_id is not None and line.part_id != part_id)
        for line in lines
    ):
        raise UnexpectedResponseError("InvenTree returned purchase lines outside the query")
    return PurchaseLines(lines=lines, retrieval=Retrieval.from_paged(page, offset))


async def list_history(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    order_id: int,
    limit: int,
    offset: int,
) -> PurchaseHistory:
    page = await ops.get_paginated(
        Endpoint.PURCHASE_HISTORY,
        {"model_type": "order.purchaseorder", "model_id": order_id, "include_children": False},
        budget=budget,
        ordering=None,
        requested_limit=limit,
        start_offset=offset,
    )
    if not page.items:
        # The audit log returns no rows for an unknown order: distinguish it from no history.
        await get_order(ops, budget, order_id)
    entries = []
    for row in page.items:
        if (
            row.get("model_type") != "order.purchaseorder"
            or _history_id(row.get("object_pk")) != order_id
        ):
            raise UnexpectedResponseError("InvenTree returned history outside the purchase order")
        entries.append(
            PurchaseHistoryEntry(
                entry_id=_required_id(row, "pk", "purchase history identifier"),
                action=_required_text(row, "action_label", "purchase history action", 100),
                timestamp=_required_text(row, "timestamp", "purchase history timestamp", 64),
                event=_text(row.get("event_label"), "purchase history event", 200, nullable=True),
                notes=_text(row.get("notes"), "purchase history notes", 500, nullable=True),
            )
        )
    return PurchaseHistory(entries=entries, retrieval=Retrieval.from_paged(page, offset))
