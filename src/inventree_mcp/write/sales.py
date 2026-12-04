"""Plan and verify native sales-order changes."""

import json
from collections import defaultdict
from decimal import Decimal
from typing import TypeIs

from pydantic import BaseModel

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint, JsonValue, QueryValue
from inventree_mcp.errors import (
    InvalidInputError,
    InvenTreeMCPError,
    NotFoundError,
    UnexpectedResponseError,
)
from inventree_mcp.inventory import sales
from inventree_mcp.inventory.decimals import format_decimal
from inventree_mcp.inventory.part_service import fetch_part
from inventree_mcp.inventory.purchasing import supported_currencies
from inventree_mcp.inventory.stock import get_stock_item
from inventree_mcp.inventory.upstream import _object, _required_id
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.write.pricing import require_verifiable_price
from inventree_mcp.write.sales_models import (
    SalesAllocate,
    SalesChange,
    SalesCompleteBody,
    SalesEmptyBody,
    SalesLineCreate,
    SalesLinePatch,
    SalesLineUpdate,
    SalesOrderCreate,
    SalesShipmentCreate,
)
from inventree_mcp.write.structure_models import Scalar, StructureChange, StructureOutcome

PENDING, ISSUED, SHIPPED, HELD, COMPLETE, CANCELLED = 10, 15, 20, 25, 30, 40
OPEN = (PENDING, ISSUED, HELD)
TRANSITIONS = {
    "sales_order_issue": ((PENDING, HELD), (ISSUED,)),
    "sales_order_hold": ((PENDING, ISSUED), (HELD,)),
    "sales_order_cancel": ((*OPEN, SHIPPED), (CANCELLED,)),
    "sales_order_complete": ((*OPEN, SHIPPED), (SHIPPED, COMPLETE)),
}
DETAILS: dict[str, tuple[Endpoint, type[sales.SalesOrder | sales.SalesRecord]]] = {
    "sales_order": (Endpoint.SALES_ORDER_DETAIL, sales.SalesOrder),
    "sales_line": (Endpoint.SALES_LINE_DETAIL, sales.SalesLine),
    "sales_shipment": (Endpoint.SALES_SHIPMENT_DETAIL, sales.SalesShipment),
    "sales_allocation": (Endpoint.SALES_ALLOCATION_DETAIL, sales.SalesAllocation),
}
DEPENDENCIES = {
    "lines": Endpoint.SALES_LINE_LIST,
    "shipments": Endpoint.SALES_SHIPMENT_LIST,
    "allocations": Endpoint.SALES_ALLOCATION_LIST,
    "extra_lines": Endpoint.SALES_EXTRA_LINE_LIST,
}


def is_sales(change: StructureChange) -> TypeIs[SalesChange]:
    return change.action.startswith("sales_")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise InvalidInputError(message)


def body(change: SalesChange, before: dict[str, Scalar] | None = None) -> BaseModel:
    if isinstance(change, SalesLineUpdate):
        fields = change.changes.model_dump(exclude_unset=True)
        if before is not None and "sale_price" in fields and "sale_price_currency" not in fields:
            currency = before["sale_price_currency"]
            if not isinstance(currency, str):
                raise InvalidInputError("specify a currency when changing an unpriced sales line")
            fields["sale_price_currency"] = currency
        return SalesLinePatch.model_validate(fields)
    request = getattr(change, "fields", None) or getattr(change, "changes", None)
    if isinstance(request, BaseModel):
        return request
    if change.action == "sales_order_complete":
        return SalesCompleteBody(accept_incomplete=False)
    return SalesEmptyBody()


def quantity(value: Decimal) -> str:
    return format_decimal(value.normalize())


async def rows(
    ops: ProtectedOperations,
    budget: OperationBudget,
    endpoint: Endpoint,
    filters: dict[str, QueryValue],
) -> list[dict[str, JsonValue]]:
    found = await ops.get_paginated(endpoint, filters, budget=budget, ordering=None)
    if not found.complete:
        raise InvalidInputError("sales dependencies could not be checked completely")
    for row in found.items:
        if any(
            type(row.get(key)) is not int or row[key] != value for key, value in filters.items()
        ):
            raise UnexpectedResponseError("InvenTree returned records outside the sales filter")
    return list(found.items)


def dependency_ids(records: list[dict[str, JsonValue]]) -> str:
    return json.dumps(sorted(_required_id(row, "pk", "sales dependency") for row in records))


def with_created_records(
    before: dict[str, Scalar],
    lines: list[int],
    shipments: list[int],
) -> dict[str, Scalar]:
    expected = dict(before)
    for ids_field, count_field, created in (
        ("line_ids", "line_items", lines),
        ("shipment_ids", "shipments_count", shipments),
    ):
        if created:
            prior = json.loads(str(before[ids_field]))
            ids = sorted([*prior, *created])
            expected[ids_field] = json.dumps(ids)
            expected[count_field] = len(ids)
    return expected


async def find(
    ops: ProtectedOperations,
    budget: OperationBudget,
    change: SalesChange,
    object_id: int,
) -> sales.SalesOrder | sales.SalesRecord:
    endpoint, model = DETAILS[change.action.rsplit("_", 1)[0]]
    return await sales.detail(ops, budget, endpoint, model, object_id)


async def readable_stock(
    ops: ProtectedOperations,
    budget: OperationBudget,
    stock_id: int,
    part_id: int | None,
    requested: Decimal,
) -> dict[str, Scalar]:
    item = await get_stock_item(ops, budget, stock_id)
    require(item.in_stock, "stock item is not in stock")
    require(
        item.available is not None and requested <= item.available, "insufficient unallocated stock"
    )
    require(item.serial is None or requested == 1, "serialized stock requires quantity one")
    parent: int | None = item.part_id
    visited: set[int] = set()
    while parent is not None and parent != part_id and parent not in visited:
        visited.add(parent)
        parent = (await fetch_part(ops, budget, parent)).variant_of
    require(
        parent is not None and parent == part_id,
        "stock part must match the order line or be a variant",
    )
    return {
        "stock_available": None if item.available is None else quantity(item.available),
        "stock_quantity": quantity(item.quantity),
        "stock_part": item.part_id,
        "stock_serial": item.serial,
    }


async def snapshot(
    ops: ProtectedOperations,
    budget: OperationBudget,
    change: SalesChange,
) -> dict[str, Scalar]:
    if isinstance(change, SalesOrderCreate):
        await sales.require_customer(ops, budget, change.fields.customer)
        if "order_currency" in change.fields.model_fields_set:
            require(
                change.fields.order_currency in await supported_currencies(ops, budget),
                "order currency is not enabled in InvenTree",
            )
        return {"customer": change.fields.customer}

    record = None
    if isinstance(change, (SalesLineCreate, SalesShipmentCreate)):
        order_id = change.fields.order
    elif isinstance(change, SalesAllocate):
        order_id = change.object_id
    else:
        record = await find(ops, budget, change, change.object_id)
        order_id = record.pk if isinstance(record, sales.SalesOrder) else record.order
    order = (
        record
        if isinstance(record, sales.SalesOrder)
        else await sales.get_order(ops, budget, order_id)
    )
    state: dict[str, Scalar] = {
        "order": order.pk,
        "order_status": order.status,
        "order_customer": order.customer,
        "line_items": order.line_items,
        "completed_lines": order.completed_lines,
        "shipments_count": order.shipments_count,
        "completed_shipments_count": order.completed_shipments_count,
    }

    if change.action in TRANSITIONS:
        require(
            order.status in TRANSITIONS[change.action][0], "invalid sales order status transition"
        )
    elif change.action == "sales_order_delete":
        require(
            order.status in (PENDING, CANCELLED), "only pending or cancelled orders can be deleted"
        )
        for kind, endpoint in DEPENDENCIES.items():
            linked = await rows(ops, budget, endpoint, {"order": order.pk})
            state[f"delete_{kind}"] = dependency_ids(linked)
        shipped_stock = await rows(ops, budget, Endpoint.STOCK_LIST, {"sales_order": order.pk})
        state["unlink_shipped_stock"] = dependency_ids(shipped_stock)
        state["deletion"] = (
            "Permanently delete the sales order and its lines, extra lines, shipments and "
            "allocations. Linked stock remains assigned to the customer and loses its "
            "sales-order link. Deletion does not reverse shipments or return stock to inventory."
        )
    elif change.action == "sales_shipment_update":
        require(order.status in (*OPEN, SHIPPED, COMPLETE), "shipment metadata is not editable")
    elif change.action in ("sales_line_delete", "sales_shipment_delete"):
        require(order.status in (*OPEN, CANCELLED), "sales order still has shipment history")
    else:
        require(order.status in OPEN, "sales order is not editable")

    if isinstance(change, (SalesLineCreate, SalesShipmentCreate)):
        for ids_field, endpoint, count in (
            ("line_ids", Endpoint.SALES_LINE_LIST, order.line_items),
            ("shipment_ids", Endpoint.SALES_SHIPMENT_LIST, order.shipments_count),
        ):
            records = await rows(ops, budget, endpoint, {"order": order.pk})
            if len(records) != count:
                raise UnexpectedResponseError("InvenTree returned inconsistent sales record counts")
            state[ids_field] = dependency_ids(records)

    if change.action == "sales_order_complete":
        require(
            order.shipments_count == order.completed_shipments_count, "outstanding shipments remain"
        )
        if order.line_items != order.completed_lines:
            for row in await rows(ops, budget, Endpoint.SALES_LINE_LIST, {"order": order.pk}):
                line = sales.parse_record(sales.SalesLine, row)
                if line.shipped < line.quantity:
                    require(
                        line.part is not None
                        and (await fetch_part(ops, budget, line.part)).flags["virtual"],
                        "outstanding sales line quantities remain",
                    )
        allocation_rows = await rows(
            ops, budget, Endpoint.SALES_ALLOCATION_LIST, {"order": order.pk}
        )
        require(
            all(row.get("shipment") is not None for row in allocation_rows),
            "unassigned sales allocations remain",
        )
    if change.action == "sales_order_cancel":
        allocations = await rows(ops, budget, Endpoint.SALES_ALLOCATION_LIST, {"order": order.pk})
        state["cancelled_allocations"] = len(allocations)
        state["allocation_ids"] = json.dumps(
            sorted(_required_id(row, "pk", "allocation") for row in allocations)
        )

    if isinstance(record, sales.SalesOrder):
        state.update(record.model_dump(mode="json"))

    if isinstance(change, (SalesLineCreate, SalesLineUpdate)):
        before: dict[str, Scalar] | None = None
        fields: SalesLinePatch
        if isinstance(change, SalesLineCreate):
            part = await fetch_part(ops, budget, change.fields.part)
            require(part.flags["salable"], "part must be salable")
            fields = change.fields
        elif isinstance(record, sales.SalesLine):
            before = record.model_dump(mode="json")
            fields = change.changes
        else:
            raise UnexpectedResponseError("sales line state is unavailable")
        sent = body(change, before).model_dump(exclude_unset=True)
        if "quantity" in sent:
            amount = Decimal(fields.quantity)
            require(amount > 0, "sales quantity must be positive")
            if isinstance(record, sales.SalesLine):
                require(
                    amount >= max(record.allocated, record.shipped),
                    "sales quantity must cover existing allocations and shipments",
                )
        if "sale_price" in sent and fields.sale_price is not None:
            require_verifiable_price(fields.sale_price)
        if "sale_price_currency" in sent:
            require(
                sent["sale_price_currency"] in await supported_currencies(ops, budget),
                "sale price currency is not enabled in InvenTree",
            )

    if isinstance(record, sales.SalesLine):
        state.update(record.model_dump(mode="json"))
        if change.action == "sales_line_delete":
            require(
                not record.allocated and not record.shipped,
                "allocated or shipped sales lines cannot be deleted",
            )

    if isinstance(change, SalesAllocate):
        shipment = await sales.detail(
            ops, budget, Endpoint.SALES_SHIPMENT_DETAIL, sales.SalesShipment, change.fields.shipment
        )
        entry = change.fields.items[0]
        line = await sales.detail(
            ops, budget, Endpoint.SALES_LINE_DETAIL, sales.SalesLine, entry.line_item
        )
        require(
            shipment.order == order.pk and line.order == order.pk,
            "line and shipment must belong to the sales order",
        )
        require(shipment.shipment_date is None, "shipment has already shipped")
        amount = Decimal(entry.quantity)
        require(
            0 < amount <= line.quantity - max(line.allocated, line.shipped),
            "allocation exceeds the unallocated sales line quantity",
        )
        state.update(await readable_stock(ops, budget, entry.stock_item, line.part, amount))
        state["shipment_allocations"] = shipment.allocated_items
        state["line_allocated"] = quantity(line.allocated)
        state["matching_quantity"] = quantity(await matching_allocation(ops, budget, change))

    if isinstance(record, sales.SalesAllocation):
        if record.shipment is not None:
            shipment = await sales.detail(
                ops, budget, Endpoint.SALES_SHIPMENT_DETAIL, sales.SalesShipment, record.shipment
            )
            require(shipment.shipment_date is None, "shipped stock cannot be unallocated")
        state.update(record.model_dump(mode="json"))
        state["deletion"] = "Remove the reservation from the stock item and sales line."

    if isinstance(record, sales.SalesShipment):
        if change.action != "sales_shipment_update":
            require(record.shipment_date is None, "shipment has already shipped")
        state.update(record.model_dump(mode="json"))
        if change.action == "sales_shipment_delete":
            require(not record.allocated_items, "unallocate shipment stock before deleting")
            state["deletion"] = "Permanent deletion of an unshipped, empty shipment."
        if change.action == "sales_shipment_ship":
            if record.checked_by is None:
                setting = _object(
                    await ops.get_json(Endpoint.SALES_SHIPMENT_CHECK_SETTING, budget=budget),
                    "shipment check setting",
                )
                if setting.get("key") != "SALESORDER_SHIPMENT_REQUIRES_CHECK":
                    raise UnexpectedResponseError("InvenTree returned the wrong shipment setting")
                value = setting.get("value")
                if not (
                    type(value) is bool
                    or (isinstance(value, str) and value.lower() in {"true", "false"})
                ):
                    raise UnexpectedResponseError("InvenTree returned an invalid shipment setting")
                require(
                    value is False or (isinstance(value, str) and value.lower() == "false"),
                    "shipment requires a native check before shipping",
                )
            state.update(await shipment_deliveries(ops, budget, record))
    return state


async def matching_allocation(
    ops: ProtectedOperations,
    budget: OperationBudget,
    change: SalesAllocate,
) -> Decimal:
    entry = change.fields.items[0]
    allocations = await rows(
        ops,
        budget,
        Endpoint.SALES_ALLOCATION_LIST,
        {"shipment": change.fields.shipment, "line": entry.line_item},
    )
    matches = [sales.parse_record(sales.SalesAllocation, row) for row in allocations]
    if any(match.order != change.object_id for match in matches):
        raise UnexpectedResponseError("InvenTree returned allocations outside the sales order")
    return sum((match.quantity for match in matches if match.item == entry.stock_item), Decimal(0))


async def shipment_deliveries(
    ops: ProtectedOperations,
    budget: OperationBudget,
    shipment: sales.SalesShipment,
) -> dict[str, Scalar]:
    allocations = await rows(
        ops,
        budget,
        Endpoint.SALES_ALLOCATION_LIST,
        {"shipment": shipment.pk},
    )
    require(bool(allocations), "shipment must have allocated stock")
    totals: dict[int, Decimal] = defaultdict(Decimal)
    manifest = []
    for row in allocations:
        allocation = sales.parse_record(sales.SalesAllocation, row)
        if allocation.order != shipment.order or allocation.quantity <= 0:
            raise UnexpectedResponseError("InvenTree returned invalid shipment allocations")
        totals[allocation.line] += allocation.quantity
        manifest.append(
            (allocation.pk, allocation.line, allocation.item, quantity(allocation.quantity))
        )
    expected = {}
    for line_id, amount in totals.items():
        line = await sales.detail(ops, budget, Endpoint.SALES_LINE_DETAIL, sales.SalesLine, line_id)
        require(
            line.order == shipment.order and line.shipped + amount <= line.quantity,
            "shipment allocations exceed outstanding sales line quantities",
        )
        expected[line_id] = quantity(line.shipped + amount)
    return {
        "expected_deliveries": json.dumps(expected, sort_keys=True),
        "shipment_allocations": json.dumps(sorted(manifest)),
    }


def fields_match(record: BaseModel, sent: dict[str, object]) -> bool:
    return all(
        getattr(record, key) == Decimal(value)
        if key in ("sale_price", "quantity") and isinstance(value, str)
        else getattr(record, key) == value
        for key, value in sent.items()
    )


async def verify(
    ops: ProtectedOperations,
    budget: OperationBudget,
    change: SalesChange,
    before: dict[str, Scalar] | None,
    result: StructureOutcome,
    response: dict[str, JsonValue] | None = None,
) -> None:
    if result.object_id is None or before is None:
        return
    try:
        if isinstance(change, SalesAllocate):
            amount = Decimal(change.fields.items[0].quantity)
            result.verified = await matching_allocation(ops, budget, change) == (
                Decimal(str(before["matching_quantity"])) + amount
            )
            return
        record = await find(ops, budget, change, result.object_id)
        if result.status == "deleted":
            result.verified = False
        elif isinstance(record, sales.SalesOrder) and change.action in TRANSITIONS:
            target = TRANSITIONS[change.action][1]
            result.verified = record.status in target and record.status != before["order_status"]
            if result.verified and change.action == "sales_order_cancel":
                result.verified = not await rows(
                    ops, budget, Endpoint.SALES_ALLOCATION_LIST, {"order": record.pk}
                )
        elif isinstance(record, sales.SalesShipment) and change.action == "sales_shipment_ship":
            if record.shipment_date is None:
                if response is not None and response.get("complete") is True:
                    result.verified = False
                else:
                    result.verification_pending = True
                return
            deliveries = json.loads(str(before["expected_deliveries"]))
            for line_id, expected in deliveries.items():
                line = await sales.detail(
                    ops, budget, Endpoint.SALES_LINE_DETAIL, sales.SalesLine, int(line_id)
                )
                if line.order != record.order or line.shipped != Decimal(expected):
                    result.verified = False
                    return
            result.verified = True
        else:
            result.verified = fields_match(
                record, body(change, before).model_dump(exclude_unset=True)
            )
            if result.verified and isinstance(record, (sales.SalesLine, sales.SalesShipment)):
                result.verified = record.order == before["order"]
    except NotFoundError:
        result.verified = result.status == "deleted"
    except InvenTreeMCPError:
        result.verified = None
        result.verification_pending = change.action == "sales_shipment_ship"
