"""Purchase order validation and verification within the shared write plans."""

import re
from datetime import date
from decimal import Decimal
from typing import TypeIs

from pydantic import BaseModel

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint, MutationOutcome
from inventree_mcp.errors import (
    InvalidInputError,
    InvenTreeMCPError,
    NotFoundError,
    UnexpectedResponseError,
)
from inventree_mcp.inventory.bom import _window
from inventree_mcp.inventory.decimals import DECIMAL_PATTERN, format_decimal, parse_decimal
from inventree_mcp.inventory.purchasing import (
    PurchaseLine,
    PurchaseOrder,
    get_line,
    get_order,
    supported_currencies,
)
from inventree_mcp.inventory.stock import get_stock_location, stock_payload
from inventree_mcp.inventory.upstream import _object, _required_id
from inventree_mcp.inventory.upstream_parts import parse_stock_item
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.write.purchase_models import (
    PURCHASE_ACTIONS,
    PurchaseChange,
    PurchaseCompleteBody,
    PurchaseLineCreate,
    PurchaseLineDelete,
    PurchaseLinePatch,
    PurchaseLineUpdate,
    PurchaseLineUpdateBody,
    PurchaseOrderCreate,
    PurchaseOrderDelete,
    PurchaseOrderReceive,
    PurchaseOrderUpdate,
    PurchaseReceiptItem,
    PurchaseReceiveBody,
    PurchaseState,
    PurchaseTransitionBody,
)
from inventree_mcp.write.stock import _stock_state
from inventree_mcp.write.structure_models import Scalar, StructureChange, StructureOutcome

MAX_PURCHASE_STEPS = 4
_DELETE_DEPENDENCY_WINDOW = 25
OPEN = (10, 20, 25)
TRANSITIONS = {
    "purchase_order_issue": ((10, 25), 20),
    "purchase_order_hold": ((10, 20), 25),
    "purchase_order_cancel": (OPEN, 40),
    "purchase_order_complete": ((20,), 30),
}


def is_purchase(change: StructureChange) -> TypeIs[PurchaseChange]:
    return isinstance(change, PURCHASE_ACTIONS)


def request_body(change: PurchaseChange, before: dict[str, Scalar] | None = None) -> BaseModel:
    match change:
        case PurchaseLineCreate():
            return change.fields.model_copy(update={"merge_items": False, "auto_pricing": False})
        case PurchaseOrderCreate():
            return change.fields
        case PurchaseLineUpdate() if before is not None:
            order, part = before.get("order"), before.get("part")
            if type(order) is not int or type(part) is not int:
                raise UnexpectedResponseError("InvenTree omitted purchase line identifiers")
            # API 570 requires both relationships during partial serializer validation.
            return PurchaseLineUpdateBody(
                order=order, part=part, **change.changes.model_dump(exclude_unset=True)
            )
        case PurchaseOrderUpdate() | PurchaseLineUpdate():
            return change.changes
        case PurchaseOrderReceive():
            return PurchaseReceiveBody(
                items=[PurchaseReceiptItem(line_item=change.line_id, quantity=change.quantity)],
                location=change.location,
                batch_code=change.batch_code,
            )
        case _:
            if change.action == "purchase_order_complete":
                return PurchaseCompleteBody(accept_incomplete=False)
            return PurchaseTransitionBody()


def _order_fields(order: PurchaseOrder) -> dict[str, Scalar]:
    return {
        "supplier": order.supplier_id,
        "supplier_reference": order.supplier_reference,
        "description": order.description,
        "destination": order.destination_id,
        "target_date": order.target_date,
        "status": order.status_code,
        "status_custom_key": order.status_custom_key,
        "order_reference": order.reference,
    }


async def _order_delete_dependencies(
    ops: ProtectedOperations, budget: OperationBudget, order_id: int
) -> dict[str, Scalar]:
    """Collect bounded dependency previews without turning failed lookups into empty ones."""
    result: dict[str, Scalar] = {}
    for group, endpoint, order_field in (
        ("lines", Endpoint.PURCHASE_LINE_LIST, "order"),
        ("extra_lines", Endpoint.PURCHASE_EXTRA_LINE_LIST, "order"),
        ("stock", Endpoint.STOCK_LIST, "purchase_order"),
    ):
        result[f"{group}_ids"] = None
        result[f"{group}_complete"] = False
        if group == "lines":
            result["received_by_line"] = None
        try:
            rows, retrieval = await _window(
                ops,
                budget,
                endpoint,
                {order_field: order_id},
                limit=_DELETE_DEPENDENCY_WINDOW,
                offset=0,
            )
            matched: dict[int, Decimal] = {}
            for payload in rows:
                row = _object(payload, "purchase order dependency")
                if _required_id(row, order_field, "purchase order link") != order_id:
                    raise UnexpectedResponseError("InvenTree ignored the purchase order filter")
                pk = _required_id(row, "pk", "purchase order dependency identifier")
                received = Decimal(0)
                if group == "lines":
                    amount = parse_decimal(row.get("received"), "received quantity")
                    if amount is None or amount < 0:
                        raise UnexpectedResponseError(
                            "InvenTree returned an invalid receipt quantity"
                        )
                    received = amount
                matched[pk] = received
        except InvenTreeMCPError:
            continue
        result[f"{group}_ids"] = ",".join(str(pk) for pk in sorted(matched))
        result[f"{group}_complete"] = retrieval.complete
        if group == "lines":
            result["received_by_line"] = ",".join(
                f"{pk}:{format_decimal(amount.normalize())}"
                for pk, amount in sorted(matched.items())
                if amount > 0
            )
    return result


def _line_order_preconditions(order: PurchaseOrder) -> dict[str, Scalar]:
    return {
        "order_supplier": order.supplier_id,
        "order_status": order.status_code,
        "order_status_custom_key": order.status_custom_key,
        "order_destination": order.destination_id,
    }


def _line_fields(line: PurchaseLine) -> dict[str, Scalar]:
    return {
        "order": line.order_id,
        "part": line.supplier_part_id,
        "internal_part": line.part_id,
        "build_order": line.build_order_id,
        "quantity": format_decimal(line.ordered),
        "received": format_decimal(line.received),
        "reference": line.reference,
        "destination": line.destination_id,
        "target_date": line.target_date,
        "purchase_price": None if line.unit_price is None else format_decimal(line.unit_price),
        "purchase_price_currency": line.currency,
    }


async def _supplier_part(
    ops: ProtectedOperations,
    budget: OperationBudget,
    supplier_part_id: int,
    order: PurchaseOrder,
) -> tuple[int, Decimal | None]:
    row = _object(
        await ops.get_json(
            Endpoint.SUPPLIER_PART_DETAIL,
            budget=budget,
            object_id=supplier_part_id,
        ),
        "purchase supplier part",
    )
    if _required_id(row, "pk", "supplier part") != supplier_part_id:
        raise UnexpectedResponseError("InvenTree returned a different supplier part")
    if _required_id(row, "supplier", "supplier part supplier") != order.supplier_id:
        raise InvalidInputError("the supplier part does not belong to the purchase order supplier")
    pack = row.get("pack_quantity_native")
    if isinstance(pack, str):
        if len(pack) > 32 or re.fullmatch(DECIMAL_PATTERN, pack) is None:
            raise UnexpectedResponseError("InvenTree returned an invalid supplier pack size")
        pack = Decimal(pack)
    return _required_id(row, "part", "supplier part internal part"), parse_decimal(
        pack, "supplier pack size"
    )


async def _check_location(
    ops: ProtectedOperations,
    budget: OperationBudget,
    location: int | None,
) -> dict[str, Scalar]:
    if location is None:
        return {}
    current = await get_stock_location(ops, budget, location)
    if current.structural:
        raise InvalidInputError("purchase stock cannot be received into a structural location")
    return {
        "receiving_location": location,
        "receiving_path": "/".join(map(str, current.location_path_ids)),
        "receiving_external": current.external,
    }


async def _check_currency(
    ops: ProtectedOperations, budget: OperationBudget, fields: PurchaseLinePatch
) -> None:
    # InvenTree 1.7.4 builds Money(price, currency) before validating the currency choice, so
    # an unknown code fails with HTTP 500 instead of a validation error: refuse it here.
    if "purchase_price_currency" not in fields.model_fields_set:
        return
    if fields.purchase_price_currency not in await supported_currencies(ops, budget):
        raise InvalidInputError("the currency is not one of InvenTree's supported currency codes")


def _validate_date(value: str | None) -> None:
    if value is not None:
        try:
            date.fromisoformat(value)
        except ValueError:
            raise InvalidInputError("invalid purchasing target date") from None


async def snapshot(
    ops: ProtectedOperations,
    budget: OperationBudget,
    change: PurchaseChange,
) -> dict[str, Scalar]:
    if isinstance(change, PurchaseOrderCreate):
        fields = change.fields
        _validate_date(fields.target_date)
        supplier = _object(
            await ops.get_json(
                Endpoint.COMPANY_DETAIL,
                budget=budget,
                object_id=fields.supplier,
            ),
            "purchase supplier",
        )
        if _required_id(supplier, "pk", "purchase supplier") != fields.supplier:
            raise UnexpectedResponseError("InvenTree returned a different supplier")
        if supplier.get("is_supplier") is not True:
            raise InvalidInputError("the selected company is not a supplier")
        return {
            "supplier": fields.supplier,
            **await _check_location(ops, budget, fields.destination),
        }

    if isinstance(change, PurchaseLineCreate):
        fields_line = change.fields
        _validate_date(fields_line.target_date)
        if Decimal(fields_line.quantity) <= 0:
            raise InvalidInputError("ordered quantity must be positive")
        order = await get_order(ops, budget, fields_line.order)
        if order.status_code not in OPEN:
            raise InvalidInputError("purchase lines can only be added to open orders")
        part, _ = await _supplier_part(ops, budget, fields_line.part, order)
        await _check_currency(ops, budget, fields_line)
        return {
            **_line_order_preconditions(order),
            "internal_part": part,
            **await _check_location(ops, budget, fields_line.destination),
        }

    if isinstance(change, (PurchaseLineUpdate, PurchaseLineDelete, PurchaseOrderReceive)):
        line_id = change.line_id if isinstance(change, PurchaseOrderReceive) else change.object_id
        line = await get_line(ops, budget, line_id)
        if isinstance(change, PurchaseOrderReceive) and line.order_id != change.object_id:
            raise InvalidInputError("the receipt line does not belong to the purchase order")
        order = await get_order(ops, budget, line.order_id)
        if order.status_code not in OPEN or line.supplier_part_id is None:
            raise InvalidInputError("purchase line requires an open order and a supplier part")
        part, pack = await _supplier_part(ops, budget, line.supplier_part_id, order)
        if line.part_id != part:
            raise UnexpectedResponseError("InvenTree returned inconsistent purchase line part data")
        state = {
            **_line_order_preconditions(order),
            **_line_fields(line),
        }
        if isinstance(change, PurchaseLineDelete) and line.received:
            raise InvalidInputError("a purchase line with receipts cannot be deleted")
        if isinstance(change, PurchaseLineUpdate):
            if not change.changes.model_fields_set:
                raise InvalidInputError("a purchase line update must specify fields")
            _validate_date(change.changes.target_date)
            if "quantity" in change.changes.model_fields_set:
                quantity = Decimal(change.changes.quantity)
                if quantity <= 0 or quantity < line.received:
                    raise InvalidInputError("ordered quantity must be positive and cover receipts")
            await _check_currency(ops, budget, change.changes)
            state.update(await _check_location(ops, budget, change.changes.destination))
        if isinstance(change, PurchaseOrderReceive):
            if order.status_code != 20:
                raise InvalidInputError(
                    "stock can only be received against a placed purchase order"
                )
            quantity = Decimal(change.quantity)
            if quantity <= 0 or quantity > line.outstanding:
                raise InvalidInputError(
                    "receipt quantity must be positive and within the outstanding balance"
                )
            if line.build_order_id is not None:
                raise InvalidInputError("build-linked purchase lines are outside receipt scope")
            if pack is None or pack <= 0:
                raise UnexpectedResponseError("InvenTree did not supply a valid supplier pack size")
            base_quantity = round(quantity * pack, 10)
            if (
                base_quantity <= 0
                or base_quantity >= Decimal("10000000000")
                or base_quantity != round(base_quantity, 5)
            ):
                raise InvalidInputError(
                    "receipt stock quantity cannot be represented at stock precision"
                )
            state["expected_stock_quantity"] = format_decimal(base_quantity.normalize())
            state.update(await _check_location(ops, budget, change.location))
        return state

    order = await get_order(ops, budget, change.object_id)
    result = _order_fields(order)
    if isinstance(change, PurchaseOrderDelete):
        return {**result, **await _order_delete_dependencies(ops, budget, order.order_id)}
    if isinstance(change, PurchaseOrderUpdate):
        if order.status_code not in OPEN or not change.changes.model_fields_set:
            raise InvalidInputError("a purchase order update requires an open order and changes")
        _validate_date(change.changes.target_date)
        return {**result, **await _check_location(ops, budget, change.changes.destination)}
    if order.status_code not in TRANSITIONS[change.action][0]:
        raise InvalidInputError("the order status does not permit this transition")
    if change.action == "purchase_order_complete":
        pending = await ops.get_paginated(
            Endpoint.PURCHASE_LINE_LIST,
            {"order": order.order_id, "received": False},
            budget=budget,
            ordering=None,
            requested_limit=1,
        )
        if not pending.complete or pending.items:
            raise InvalidInputError("all purchase order lines must be received before completion")
    return result


def _purchase_state(order: PurchaseOrder, line: PurchaseLine | None = None) -> PurchaseState:
    state = PurchaseState(
        order_id=order.order_id,
        status_code=order.status_code,
        order_total=None if order.total_price is None else format_decimal(order.total_price),
        order_currency=order.order_currency,
    )
    if line is not None:
        state.unit_price = None if line.unit_price is None else format_decimal(line.unit_price)
        state.currency = line.currency
        state.line_total = None if line.total_price is None else format_decimal(line.total_price)
        state.line_id = line.line_id
        state.ordered = format_decimal(line.ordered)
        state.received = format_decimal(line.received)
        state.outstanding = format_decimal(line.outstanding)
        state.reference = line.reference
        state.target_date = line.target_date
        state.destination_id = line.destination_id
    return state


async def verify(
    ops: ProtectedOperations,
    budget: OperationBudget,
    change: PurchaseChange,
    before: dict[str, Scalar],
    outcome: MutationOutcome,
    result: StructureOutcome,
) -> None:
    pk = result.object_id
    if pk is None:
        return
    try:
        if isinstance(change, (PurchaseOrderDelete, PurchaseLineDelete)):
            try:
                if isinstance(change, PurchaseOrderDelete):
                    await get_order(ops, budget, pk)
                else:
                    await get_line(ops, budget, pk)
            except NotFoundError:
                result.verified = True
            else:
                result.verified = False
            return
        if isinstance(change, (PurchaseLineCreate, PurchaseLineUpdate, PurchaseOrderReceive)):
            line_id = change.line_id if isinstance(change, PurchaseOrderReceive) else pk
            line = await get_line(ops, budget, line_id)
            order = await get_order(ops, budget, line.order_id)
            result.purchase = _purchase_state(order, line)
            if isinstance(change, PurchaseOrderReceive):
                previous = before.get("received")
                expected = before.get("expected_stock_quantity")
                if (
                    not isinstance(previous, str)
                    or not isinstance(expected, str)
                    or outcome.received_stock_ids is None
                ):
                    return
                for stock_id in outcome.received_stock_ids:
                    row = await stock_payload(ops, budget, stock_id)
                    stock = parse_stock_item(row)
                    if (
                        row.get("purchase_order") != pk
                        or stock.part_id != line.part_id
                        or row.get("supplier_part") != line.supplier_part_id
                        or stock.location_id != change.location
                    ):
                        result.verified = False
                        return
                    result.purchase.received_stock.append(_stock_state(row, stock))
                actual = sum(
                    (Decimal(row.quantity) for row in result.purchase.received_stock), Decimal(0)
                )
                result.verified = (
                    actual == Decimal(expected)
                    and bool(outcome.received_stock_ids)
                    and order.order_id == pk
                    and line.received == Decimal(previous) + Decimal(change.quantity)
                )
                return
            fields = change.fields if isinstance(change, PurchaseLineCreate) else change.changes
            check = fields.model_dump(exclude_unset=True, exclude={"merge_items", "auto_pricing"})
            if isinstance(change, PurchaseLineUpdate):
                check.update(order=before["order"], part=before["part"])
                # A price-only update must keep the line's existing currency.
                if "purchase_price" in check and "purchase_price_currency" not in check:
                    previous_currency = before.get("purchase_price_currency")
                    if previous_currency is not None:
                        check["purchase_price_currency"] = previous_currency
            quantity = check.pop("quantity", None)
            price_ok = True
            if "purchase_price" in check:
                # Compare numerically: InvenTree pads prices to six decimal places.
                price = check.pop("purchase_price")
                price_ok = (
                    line.unit_price is None
                    if price is None
                    else line.unit_price is not None and line.unit_price == Decimal(price)
                )
            result.verified = (
                price_ok
                and (quantity is None or line.ordered == Decimal(quantity))
                and all(_line_fields(line).get(key) == val for key, val in check.items())
            )
            return

        order = await get_order(ops, budget, pk)
        result.purchase = _purchase_state(order)
        if isinstance(change, (PurchaseOrderCreate, PurchaseOrderUpdate)):
            order_fields = (
                change.fields if isinstance(change, PurchaseOrderCreate) else change.changes
            )
            result.verified = all(
                _order_fields(order).get(key) == value
                for key, value in order_fields.model_dump(exclude_unset=True).items()
            )
        else:
            result.verified = order.status_code == TRANSITIONS[change.action][1]
    except InvenTreeMCPError:
        # Keep the acknowledged mutation outcome when readback is unavailable.
        return
