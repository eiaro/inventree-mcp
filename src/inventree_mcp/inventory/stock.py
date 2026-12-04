"""Bounded stock discovery and stock-scoped audit history (InvenTree API 570)."""

from __future__ import annotations

import re
from decimal import Decimal

from pydantic import BaseModel, Field

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import MAX_OBJECT_ID, Endpoint, JsonValue, QueryValue
from inventree_mcp.errors import InvalidInputError, UnexpectedResponseError
from inventree_mcp.inventory.decimals import DECIMAL_PATTERN, DecimalString, parse_decimal
from inventree_mcp.inventory.models import Retrieval
from inventree_mcp.inventory.part_models import StockItem, StockLocation
from inventree_mcp.inventory.upstream import _identifier, _object, _required_id, _required_text
from inventree_mcp.inventory.upstream_parts import (
    STOCK_STATUS,
    UpstreamLocation,
    UpstreamStockItem,
    parse_location,
    parse_stock_item,
)
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.pagination import PaginationLimits


class StockItemDetail(StockItem):
    available: DecimalString | None = Field(
        description="Quantity minus allocations, floored at zero, irrespective of stock status."
    )
    status_custom_key: int | None = None
    packaging: str
    purchase_order_id: int | None = None


class StockListResult(BaseModel):
    items: list[StockItemDetail]
    retrieval: Retrieval


class StockHistoryRecord(BaseModel):
    tracking_id: int
    stock_item_id: int
    timestamp: str
    action: str
    event_type: int | None
    event_label: str | None
    notes: str | None
    quantity_before: DecimalString | None
    quantity_after: DecimalString | None
    added: DecimalString | None
    removed: DecimalString | None
    location_before_id: int | None
    location_after_id: int | None
    references: dict[str, int]


class StockHistoryResult(BaseModel):
    records: list[StockHistoryRecord]
    retrieval: Retrieval


def stock_item(item: UpstreamStockItem) -> StockItem:
    return StockItem(
        stock_item_id=item.stock_item_id,
        part_id=item.part_id,
        quantity=item.quantity,
        allocated=item.allocated,
        in_stock=item.in_stock,
        status=STOCK_STATUS[item.status_code],  # type: ignore[arg-type]
        status_code=item.status_code,
        location_id=item.location_id,
        location_path=None
        if item.location_path is None
        else tuple(entry.name for entry in item.location_path),
        serial=item.serial,
        batch=item.batch,
        expiry_date=item.expiry_date,
        expired=item.expired,
        owner_id=item.owner_id,
    )


def stock_location(location: UpstreamLocation) -> StockLocation:
    return StockLocation(
        location_id=location.location_id,
        name=location.name,
        description=location.description,
        parent_id=location.parent_id,
        location_path=tuple(entry.name for entry in location.path),
        location_path_ids=tuple(entry.category_id for entry in location.path),
        hierarchy_level=location.level,
        structural=location.structural,
        external=location.external,
        stock_item_count_including_sublocations=location.stock_item_count_including_sublocations,
        sublocation_count_all_levels=location.sublocation_count_all_levels,
    )


def item_detail(row: dict[str, JsonValue], item: UpstreamStockItem) -> StockItemDetail:
    detail = stock_item(item)
    return StockItemDetail(
        **{name: getattr(detail, name) for name in StockItem.model_fields},
        available=None
        if item.allocated is None
        else max(Decimal(0), item.quantity - item.allocated),
        status_custom_key=_identifier(row.get("status_custom_key"), "custom status", nullable=True),
        purchase_order_id=_identifier(row.get("purchase_order"), "purchase order", nullable=True),
        packaging=_required_text(row, "packaging", "packaging", 50) if row.get("packaging") else "",
    )


async def get_stock_location(
    ops: ProtectedOperations, budget: OperationBudget, location_id: int
) -> StockLocation:
    payload = await ops.get_json(
        Endpoint.LOCATION_DETAIL, {"path_detail": True}, budget=budget, object_id=location_id
    )
    location = parse_location(payload)
    if location.location_id != location_id:
        raise UnexpectedResponseError("InvenTree returned a different stock location")
    return stock_location(location)


async def stock_payload(
    ops: ProtectedOperations, budget: OperationBudget, stock_item_id: int
) -> dict[str, JsonValue]:
    row = _object(
        await ops.get_json(
            Endpoint.STOCK_DETAIL,
            {"path_detail": True},
            budget=budget,
            object_id=stock_item_id,
        ),
        "stock item detail",
    )
    if _required_id(row, "pk", "stock item identifier") != stock_item_id:
        raise UnexpectedResponseError("InvenTree returned a different stock item")
    return row


async def get_stock_item(
    ops: ProtectedOperations, budget: OperationBudget, stock_item_id: int
) -> StockItemDetail:
    row = await stock_payload(ops, budget, stock_item_id)
    return item_detail(row, parse_stock_item(row))


async def list_stock_items(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    search: str | None,
    part_id: int | None,
    category_id: int | None,
    purchase_order_id: int | None = None,
    location_id: int | None,
    include_descendants: bool,
    status_code: int | None,
    in_stock: bool | None,
    limit: int,
    offset: int,
) -> StockListResult:
    if include_descendants and location_id is None:
        raise InvalidInputError("include_descendants requires a stock location")
    params: dict[str, QueryValue] = {"path_detail": True}
    if location_id is not None:
        # Unknown location with cascade=true would otherwise cause InvenTree to ignore the filter.
        if include_descendants:
            await get_stock_location(ops, budget, location_id)
        params.update(location=location_id, cascade=include_descendants)
    if part_id is not None:
        params.update(part=part_id, include_variants=False)
    for key, value in (
        ("search", search),
        ("category", category_id),
        ("purchase_order", purchase_order_id),
        ("status", status_code),
        ("in_stock", in_stock),
    ):
        if value is not None:
            params[key] = value
    paged = await ops.get_paginated(
        Endpoint.STOCK_LIST,
        params,
        budget=budget,
        ordering=None,
        requested_limit=limit,
        start_offset=offset,
        limits=PaginationLimits(page_size=limit, max_pages=1, max_items=limit),
    )
    results = []
    for row in paged.items:
        item = parse_stock_item(row)
        status = row.get("status_custom_key")
        if (
            (part_id is not None and item.part_id != part_id)
            or (purchase_order_id is not None and row.get("purchase_order") != purchase_order_id)
            or (in_stock is not None and item.in_stock != in_stock)
            or (
                status_code is not None
                and status_code != (item.status_code if status is None else status)
            )
            or (
                location_id is not None
                and (
                    location_id not in {entry.category_id for entry in item.location_path or ()}
                    if include_descendants
                    else item.location_id != location_id
                )
            )
        ):
            raise UnexpectedResponseError("InvenTree returned stock outside the requested filters")
        results.append(item_detail(row, item))
    return StockListResult(items=results, retrieval=Retrieval.from_paged(paged, offset))


def _history_id(value: JsonValue) -> int | None:
    if isinstance(value, dict):
        value = value.get("pk")
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,9}", value):
        value = int(value)
    return value if type(value) is int and 0 < value <= MAX_OBJECT_ID else None


def _history_quantity(value: JsonValue) -> Decimal | None:
    if isinstance(value, str):
        if len(value) > 40 or not re.fullmatch(DECIMAL_PATTERN, value):
            return None
        value = Decimal(value)
    if value is None or isinstance(value, Decimal) or type(value) is int:
        return parse_decimal(value, "stock history quantity")
    return None


def _change_pair(value: JsonValue) -> tuple[JsonValue, JsonValue]:
    if isinstance(value, list) and len(value) == 2:
        return value[0], value[1]
    return None, None


def _history_record(row: dict[str, JsonValue], stock_item_id: int) -> StockHistoryRecord:
    if (
        row.get("model_type") != "stock.stockitem"
        or _history_id(row.get("object_pk")) != stock_item_id
    ):
        raise UnexpectedResponseError("InvenTree returned history outside the stock item scope")
    raw_changes = row.get("changes")
    changes = raw_changes if isinstance(raw_changes, dict) else {}
    raw_deltas = row.get("deltas")
    deltas = raw_deltas if isinstance(raw_deltas, dict) else {}
    old_qty, new_qty = _change_pair(changes.get("quantity"))
    old_location, new_location = _change_pair(changes.get("location"))
    event = row.get("event_type")
    label = row.get("event_label")
    notes = row.get("notes")
    return StockHistoryRecord(
        tracking_id=_required_id(row, "pk", "stock tracking identifier"),
        stock_item_id=stock_item_id,
        timestamp=_required_text(row, "timestamp", "stock history timestamp", 64),
        action=_required_text(row, "action_label", "stock history action", 100),
        event_type=event if type(event) is int else None,
        event_label=label[:200] if isinstance(label, str) else None,
        notes=notes[:500] if isinstance(notes, str) else None,
        quantity_before=_history_quantity(old_qty),
        quantity_after=_history_quantity(deltas.get("quantity", new_qty)),
        added=_history_quantity(deltas.get("added")),
        removed=_history_quantity(deltas.get("removed")),
        location_before_id=_history_id(deltas.get("old_location", old_location)),
        location_after_id=_history_id(deltas.get("location", new_location)),
        references={
            key: identifier
            for key in (
                "stockitem",
                "part",
                "build",
                "purchaseorder",
                "salesorder",
                "returnorder",
                "transferorder",
                "customer",
            )
            if (identifier := _history_id(deltas.get(key))) is not None
        },
    )


async def list_stock_history(
    ops: ProtectedOperations,
    budget: OperationBudget,
    stock_item_id: int,
    *,
    event_type: int | None,
    limit: int,
    offset: int,
) -> StockHistoryResult:
    params: dict[str, QueryValue] = {
        "model_type": "stock.stockitem",
        "model_id": stock_item_id,
        "include_children": False,
    }
    if event_type is not None:
        params["event_type"] = event_type
    paged = await ops.get_paginated(
        Endpoint.STOCK_HISTORY,
        params,
        budget=budget,
        ordering=None,
        requested_limit=limit,
        start_offset=offset,
        limits=PaginationLimits(page_size=limit, max_pages=1, max_items=limit),
    )
    records = [_history_record(row, stock_item_id) for row in paged.items]
    if event_type is not None and any(record.event_type != event_type for record in records):
        raise UnexpectedResponseError("InvenTree ignored the stock history event filter")
    return StockHistoryResult(records=records, retrieval=Retrieval.from_paged(paged, offset))
