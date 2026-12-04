"""Bounded native sales order reads."""

from typing import Literal

from pydantic import BaseModel

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint, JsonValue, QueryValue
from inventree_mcp.errors import InvalidInputError, SourcingRefusal, UnexpectedResponseError
from inventree_mcp.inventory.companies import get_company
from inventree_mcp.inventory.decimals import DecimalString
from inventree_mcp.inventory.models import Retrieval
from inventree_mcp.inventory.purchasing import PurchaseHistoryEntry, _price
from inventree_mcp.inventory.stock import _history_id
from inventree_mcp.inventory.upstream import (
    _identifier,
    _object,
    _required_id,
    _required_text,
    _text,
)
from inventree_mcp.operations import ProtectedOperations

RecordKind = Literal["lines", "allocations", "shipments", "history"]
RECORD_ENDPOINTS = {
    "lines": Endpoint.SALES_LINE_LIST,
    "allocations": Endpoint.SALES_ALLOCATION_LIST,
    "shipments": Endpoint.SALES_SHIPMENT_LIST,
    "history": Endpoint.SALES_HISTORY,
}
AUDIT_MODEL = "order.salesorder"


class SalesOrder(BaseModel):
    pk: int
    reference: str
    description: str
    customer: int | None
    customer_reference: str | None
    status: int
    status_custom_key: int | None
    target_date: str | None
    shipment_date: str | None
    order_currency: str | None
    total_price: DecimalString | None
    line_items: int
    completed_lines: int
    shipments_count: int
    completed_shipments_count: int


class SalesLine(BaseModel):
    pk: int
    order: int
    part: int | None
    reference: str | None
    target_date: str | None
    quantity: DecimalString
    shipped: DecimalString
    allocated: DecimalString
    available_stock: DecimalString | None
    available_variant_stock: DecimalString | None
    sale_price: DecimalString | None
    sale_price_currency: str | None
    total_price: DecimalString | None


class SalesShipment(BaseModel):
    pk: int
    order: int
    reference: str
    tracking_number: str | None
    shipment_date: str | None
    delivery_date: str | None
    checked_by: int | None
    allocated_items: int


class SalesAllocation(BaseModel):
    pk: int
    order: int
    line: int
    item: int
    shipment: int | None
    quantity: DecimalString


class SalesOrders(BaseModel):
    orders: list[SalesOrder]
    retrieval: Retrieval


class SalesRecords(BaseModel):
    records: list[SalesLine | SalesShipment | SalesAllocation | PurchaseHistoryEntry]
    retrieval: Retrieval


type SalesRecord = SalesLine | SalesShipment | SalesAllocation
LIST_MODELS: dict[Endpoint, type[SalesRecord]] = {
    Endpoint.SALES_LINE_LIST: SalesLine,
    Endpoint.SALES_SHIPMENT_LIST: SalesShipment,
    Endpoint.SALES_ALLOCATION_LIST: SalesAllocation,
}
QUANTITY_FIELDS = {
    "total_price",
    "quantity",
    "shipped",
    "allocated",
    "sale_price",
    "available_stock",
    "available_variant_stock",
}
IDENTIFIERS = {"pk", "customer", "part", "order", "line", "item", "shipment", "checked_by"}
COUNTS = {
    "line_items",
    "completed_lines",
    "shipments_count",
    "completed_shipments_count",
    "allocated_items",
    "status",
}


def parse_record[T: BaseModel](model: type[T], payload: JsonValue) -> T:
    row = _object(payload, "sales record")
    fields: dict[str, object] = {}
    for name in model.model_fields:
        raw = row.get(name)
        if name in IDENTIFIERS or name == "status_custom_key":
            fields[name] = _identifier(
                raw,
                "sales identifier",
                nullable=name
                in {"customer", "part", "shipment", "checked_by", "status_custom_key"},
            )
        elif name in QUANTITY_FIELDS:
            fields[name] = _price(raw, "sales quantity or amount")
        elif name in COUNTS:
            if type(raw) is not int or raw < 0:
                raise UnexpectedResponseError("InvenTree returned an invalid sales count or status")
            fields[name] = raw
        else:
            fields[name] = _text(raw, "sales record text", 250, nullable=True)
    try:
        return model.model_validate(fields, strict=True)
    except ValueError:
        raise UnexpectedResponseError("InvenTree returned an incomplete sales record") from None


async def detail[T: BaseModel](
    ops: ProtectedOperations,
    budget: OperationBudget,
    endpoint: Endpoint,
    model: type[T],
    object_id: int,
) -> T:
    row = _object(await ops.get_json(endpoint, budget=budget, object_id=object_id), "sales detail")
    if _required_id(row, "pk", "sales record identifier") != object_id:
        raise UnexpectedResponseError("InvenTree returned a different sales record")
    return parse_record(model, row)


async def get_order(ops: ProtectedOperations, budget: OperationBudget, order_id: int) -> SalesOrder:
    return await detail(ops, budget, Endpoint.SALES_ORDER_DETAIL, SalesOrder, order_id)


async def require_customer(
    ops: ProtectedOperations, budget: OperationBudget, company_id: int
) -> None:
    company = await get_company(ops, budget, company_id=company_id)
    if not company.is_customer:
        raise InvalidInputError(SourcingRefusal.CUSTOMER_ROLE.value)


async def list_orders(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    search: str | None,
    customer_id: int | None,
    status: int | None,
    limit: int,
    offset: int,
) -> SalesOrders:
    params: dict[str, QueryValue] = {}
    if search is not None:
        params["search"] = search
    if customer_id is not None:
        await require_customer(ops, budget, customer_id)
        params["customer"] = customer_id
    if status is not None:
        params["status"] = status
    page = await ops.get_paginated(
        Endpoint.SALES_ORDER_LIST,
        params,
        budget=budget,
        ordering=None,
        requested_limit=limit,
        start_offset=offset,
    )
    orders = [parse_record(SalesOrder, row) for row in page.items]
    if customer_id is not None and any(order.customer != customer_id for order in orders):
        raise UnexpectedResponseError("InvenTree ignored the sales customer filter")
    return SalesOrders(orders=orders, retrieval=Retrieval.from_paged(page, offset))


async def list_records(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    order_id: int,
    kind: RecordKind,
    limit: int,
    offset: int,
) -> SalesRecords:
    await get_order(ops, budget, order_id)
    endpoint = RECORD_ENDPOINTS[kind]
    params: dict[str, QueryValue] = (
        {"model_type": AUDIT_MODEL, "model_id": order_id, "include_children": False}
        if kind == "history"
        else {"order": order_id}
    )
    page = await ops.get_paginated(
        endpoint,
        params,
        budget=budget,
        ordering=None,
        requested_limit=limit,
        start_offset=offset,
    )
    records: list[SalesLine | SalesShipment | SalesAllocation | PurchaseHistoryEntry] = []
    for row in page.items:
        if kind == "history":
            if (
                row.get("model_type") != AUDIT_MODEL
                or _history_id(row.get("object_pk")) != order_id
            ):
                raise UnexpectedResponseError("InvenTree returned unrelated sales history")
            records.append(
                PurchaseHistoryEntry(
                    entry_id=_required_id(row, "pk", "sales history identifier"),
                    action=_required_text(row, "action_label", "sales history action", 100),
                    timestamp=_required_text(row, "timestamp", "sales history timestamp", 64),
                    event=_text(row.get("event_label"), "sales history event", 200, nullable=True),
                    notes=_text(row.get("notes"), "sales history notes", 500, nullable=True),
                )
            )
        else:
            record = parse_record(LIST_MODELS[endpoint], row)
            if record.order != order_id:
                raise UnexpectedResponseError("InvenTree returned records outside the sales order")
            records.append(record)
    return SalesRecords(records=records, retrieval=Retrieval.from_paged(page, offset))
