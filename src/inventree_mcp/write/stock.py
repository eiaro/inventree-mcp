"""Plan preconditions and readback for native stock actions."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import TypeIs

from pydantic import BaseModel

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint, JsonValue
from inventree_mcp.errors import (
    InvalidInputError,
    InvenTreeMCPError,
    NotFoundError,
    UnexpectedResponseError,
)
from inventree_mcp.inventory.decimals import format_decimal
from inventree_mcp.inventory.stock import get_stock_location, stock_payload
from inventree_mcp.inventory.upstream import _identifier
from inventree_mcp.inventory.upstream_parts import UpstreamStockItem, parse_stock_item
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.pagination import PaginationLimits
from inventree_mcp.write.stock_models import (
    STOCK_ACTIONS,
    AdjustmentBody,
    AdjustmentItem,
    StatusBody,
    StockAdd,
    StockChange,
    StockChangeStatus,
    StockCount,
    StockItemCreate,
    StockItemDelete,
    StockItemUpdate,
    StockLocationCreate,
    StockLocationDelete,
    StockLocationDeleteBody,
    StockLocationUpdate,
    StockQuantityAction,
    StockRemove,
    StockState,
    StockTransfer,
    TransferBody,
    TransferItem,
)
from inventree_mcp.write.structure_models import (
    EmptyDeleteBody,
    Scalar,
    StructureChange,
    StructureOutcome,
)

MAX_STOCK_STEPS = 5

# Records that InvenTree 1.7.4 deletes with a stock item (CASCADE) but that the stock detail
# endpoint cannot count. They are reported in the plan rather than silently assumed absent.
UNVERIFIED_DELETE_DEPENDENCIES = (
    "tracking_history,test_results,return_order_lines,closed_order_allocations,attachments"
)


def is_stock(change: StructureChange) -> TypeIs[StockChange]:
    return isinstance(change, STOCK_ACTIONS)


def request_body(change: StockChange) -> BaseModel:
    if isinstance(change, StockItemCreate):
        # Make the create default explicit so later counts to zero can retain the item.
        return change.fields.model_copy(
            update={"delete_on_deplete": change.fields.delete_on_deplete}
        )
    if isinstance(change, StockLocationCreate):
        return change.fields
    if isinstance(change, (StockLocationUpdate, StockItemUpdate)):
        return change.changes
    if isinstance(change, StockLocationDelete):
        return StockLocationDeleteBody()
    if isinstance(change, StockItemDelete):
        return EmptyDeleteBody()
    if isinstance(change, StockChangeStatus):
        return StatusBody(items=[change.object_id], status=change.status, note=change.note)
    if isinstance(change, StockTransfer):
        return TransferBody(
            items=[TransferItem(pk=change.object_id, quantity=change.quantity, merge=False)],
            location=change.location,
            notes=change.notes,
        )
    return AdjustmentBody(
        items=[AdjustmentItem(pk=change.object_id, quantity=change.quantity)],
        notes=change.notes,
    )


def _decimal(value: Scalar) -> Decimal:
    if not isinstance(value, str):
        raise UnexpectedResponseError("InvenTree omitted a stock quantity")
    return Decimal(value)


def _canonical(value: Decimal) -> str:
    return format_decimal(value.normalize())


def _scalar(row: dict[str, JsonValue], name: str) -> Scalar:
    value = row.get(name)
    if name not in row or (value is not None and type(value) not in (str, int, bool)):
        raise UnexpectedResponseError("InvenTree returned an invalid stock field")
    # Explicit narrowing also keeps JSON booleans distinct from identifiers.
    return value if isinstance(value, (str, int, bool)) else None


def _item_snapshot(row: dict[str, JsonValue], item: UpstreamStockItem) -> dict[str, Scalar]:
    return {
        "part": item.part_id,
        "quantity": _canonical(item.quantity),
        "allocated": None if item.allocated is None else _canonical(item.allocated),
        "location": item.location_id,
        "status": item.status_code,
        "serial": item.serial,
        **{
            key: _scalar(row, key)
            for key in (
                "status_custom_key",
                "batch",
                "packaging",
                "expiry_date",
                "delete_on_deplete",
                "sales_order",
                "customer",
                "belongs_to",
                "consumed_by",
                "is_building",
            )
        },
    }


async def _destination(
    ops: ProtectedOperations,
    budget: OperationBudget,
    location_id: int,
    *,
    receives_stock: bool,
    moving_id: int | None = None,
) -> dict[str, Scalar]:
    target = await get_stock_location(ops, budget, location_id)
    if receives_stock and target.structural:
        raise InvalidInputError("stock cannot be assigned to a structural location")
    if moving_id is not None and moving_id in target.location_path_ids:
        raise InvalidInputError("a stock location cannot be moved below itself")
    return {
        "destination": location_id,
        "destination_path": "/".join(map(str, target.location_path_ids)),
        "destination_structural": target.structural,
        "destination_external": target.external,
    }


async def _children(
    ops: ProtectedOperations, budget: OperationBudget, parent: int, location: int
) -> dict[int, UpstreamStockItem]:
    paged = await ops.get_paginated(
        Endpoint.STOCK_LIST,
        {"parent": parent, "location": location, "cascade": False, "path_detail": True},
        budget=budget,
        ordering=None,
        limits=PaginationLimits(page_size=100, max_items=100, max_pages=1),
    )
    if not paged.complete:
        raise UnexpectedResponseError("stock split children could not be read completely")
    found = {}
    for row in paged.items:
        item = parse_stock_item(row)
        if row.get("parent") != parent or item.location_id != location:
            raise UnexpectedResponseError("InvenTree returned stock outside the split scope")
        found[item.stock_item_id] = item
    return found


def _validate_item_change(change: StockChange, state: dict[str, Scalar]) -> None:
    if isinstance(change, StockItemDelete):
        _validate_item_delete(state)
        return
    if any(
        state[key] is not None for key in ("sales_order", "customer", "belongs_to", "consumed_by")
    ):
        raise InvalidInputError(
            "stock linked to fulfillment, installation or consumption is outside scope"
        )
    if state["is_building"] is not False:
        raise InvalidInputError("stock in production is outside scope")
    if not isinstance(change, (StockQuantityAction, StockChangeStatus)):
        return
    quantity = _decimal(state["quantity"])
    allocated = _decimal(state["allocated"])
    if allocated < 0 or quantity < 0:
        raise UnexpectedResponseError("InvenTree returned invalid inventory balances")
    if isinstance(change, StockChangeStatus):
        if allocated and change.status not in (10, 50, 55, 85):
            raise InvalidInputError("allocated stock cannot move to an out-of-stock status")
        return

    amount = Decimal(change.quantity)
    if amount == 0 and not isinstance(change, StockCount):
        raise InvalidInputError("this operation requires a positive quantity")
    if state["serial"] is not None and (
        isinstance(change, (StockAdd, StockRemove))
        or (isinstance(change, StockCount) and amount != quantity)
        or (isinstance(change, StockTransfer) and amount != quantity)
    ):
        raise InvalidInputError(
            "serialized stock requires a whole-item transfer or unchanged count"
        )

    if isinstance(change, StockAdd) and quantity + amount >= Decimal("10000000000"):
        raise InvalidInputError("the resulting stock quantity exceeds the API limit")
    if isinstance(change, StockRemove) and amount > max(Decimal(0), quantity - allocated):
        raise InvalidInputError("removal exceeds unallocated stock quantity")
    if isinstance(change, StockCount) and amount < allocated:
        raise InvalidInputError("the counted quantity is below existing allocations")
    if isinstance(change, StockTransfer):
        if state["location"] == change.location:
            raise InvalidInputError("the stock item is already at the destination")
        if amount > quantity or (amount < quantity and amount > quantity - allocated):
            raise InvalidInputError("transfer exceeds the permitted stock quantity")
    if (
        (isinstance(change, StockRemove) and amount == quantity)
        or (isinstance(change, StockCount) and amount == 0)
    ) and state["delete_on_deplete"] is not False:
        raise InvalidInputError(
            "zeroing this item could delete it because delete_on_deplete is enabled"
        )


def _validate_item_delete(state: dict[str, Scalar]) -> None:
    # StockItem.delete() bypasses can_delete(): allocations would cascade, installed items
    # would cascade through belongs_to and child items would be re-parented.
    # Consumed stock (consumed_by set) is eligible: InvenTree 1.7.4 deletes it
    # natively and the build line's consumed quantity is stored, so it is unchanged.
    for key, message in (
        ("sales_order", "stock assigned to a sales order cannot be deleted"),
        ("customer", "stock assigned to a customer cannot be deleted"),
        ("belongs_to", "stock installed in another item cannot be deleted; uninstall it first"),
    ):
        if state[key] is not None:
            raise InvalidInputError(message)
    if state["is_building"] is not False:
        raise InvalidInputError("build outputs in production cannot be deleted")
    if state["serial"] is not None:
        raise InvalidInputError("serialized stock items cannot be deleted")
    allocated = _decimal(state["allocated"])
    if allocated < 0:
        raise UnexpectedResponseError("InvenTree returned invalid inventory balances")
    if allocated:
        raise InvalidInputError("stock with allocations cannot be deleted")
    for key, message in (
        ("installed_items", "stock with installed items cannot be deleted"),
        ("child_items", "stock with child items cannot be deleted"),
    ):
        count = state[key]
        if type(count) is not int or count < 0:
            raise UnexpectedResponseError("InvenTree returned an invalid stock dependency count")
        if count:
            raise InvalidInputError(message)


async def snapshot(
    ops: ProtectedOperations, budget: OperationBudget, change: StockChange
) -> dict[str, Scalar]:
    destination: dict[str, Scalar] = {}
    if isinstance(change, (StockLocationCreate, StockLocationUpdate)):
        fields = change.fields if isinstance(change, StockLocationCreate) else change.changes
        if fields.parent is not None:
            destination = await _destination(
                ops,
                budget,
                fields.parent,
                receives_stock=False,
                moving_id=change.object_id if isinstance(change, StockLocationUpdate) else None,
            )
        if isinstance(change, StockLocationCreate):
            return destination
        if not fields.model_fields_set:
            raise InvalidInputError("a stock location update must specify at least one field")
    if isinstance(change, (StockLocationUpdate, StockLocationDelete)):
        location = await get_stock_location(ops, budget, change.object_id)
        state: dict[str, Scalar] = {
            **destination,
            "name": location.name,
            "description": location.description,
            "parent": location.parent_id,
            "structural": location.structural,
            "external": location.external,
            "path": "/".join(map(str, location.location_path_ids)),
            "items": location.stock_item_count_including_sublocations,
            "sublocations": location.sublocation_count_all_levels,
        }
        if isinstance(change, StockLocationDelete) and (
            state["items"] != 0 or state["sublocations"] != 0
        ):
            raise InvalidInputError("only leaf stock locations without stock items can be deleted")
        return state

    if isinstance(change, (StockItemCreate, StockItemUpdate)):
        data = change.fields if isinstance(change, StockItemCreate) else change.changes
        if isinstance(change, StockItemUpdate) and not data.model_fields_set:
            raise InvalidInputError("a stock item update must specify at least one field")
        if data.expiry_date is not None:
            try:
                date.fromisoformat(data.expiry_date)
            except ValueError:
                raise InvalidInputError("invalid stock expiry date") from None
        if isinstance(change, StockItemCreate):
            if Decimal(change.fields.quantity) <= 0:
                raise InvalidInputError("stock creation requires a positive quantity")
            return await _destination(ops, budget, change.fields.location, receives_stock=True)

    row = await stock_payload(ops, budget, change.object_id)
    item = parse_stock_item(row)
    state = _item_snapshot(row, item)
    if isinstance(change, StockItemDelete):
        state.update(
            {
                "installed_items": _scalar(row, "installed_items"),
                "child_items": _scalar(row, "child_items"),
                "parent": _scalar(row, "parent"),
                "purchase_order": _scalar(row, "purchase_order"),
                "build": _scalar(row, "build"),
                "unverified_dependencies": UNVERIFIED_DELETE_DEPENDENCIES,
            }
        )
    _validate_item_change(change, state)
    if isinstance(change, StockTransfer):
        state.update(await _destination(ops, budget, change.location, receives_stock=True))
        if Decimal(change.quantity) < item.quantity:
            children = await _children(ops, budget, change.object_id, change.location)
            state["destination_children"] = ",".join(map(str, sorted(children)))
    return state


def _stock_state(row: dict[str, JsonValue], item: UpstreamStockItem) -> StockState:
    return StockState(
        stock_item_id=item.stock_item_id,
        quantity=format_decimal(item.quantity),
        allocated=None if item.allocated is None else format_decimal(item.allocated),
        location_id=item.location_id,
        status_code=item.status_code,
        status_custom_key=_identifier(row.get("status_custom_key"), "custom status", nullable=True),
    )


async def verify(
    ops: ProtectedOperations,
    budget: OperationBudget,
    change: StockChange,
    before: dict[str, Scalar] | None,
    result: StructureOutcome,
) -> None:
    identifier = result.object_id
    if identifier is None or before is None:
        return
    try:
        if isinstance(change, StockItemDelete):
            try:
                await stock_payload(ops, budget, identifier)
            except NotFoundError:
                result.verified = True
            else:
                result.verified = False
            return
        if isinstance(change, StockLocationDelete):
            try:
                await get_stock_location(ops, budget, identifier)
            except NotFoundError:
                result.verified = True
            else:
                result.verified = False
            return
        if isinstance(change, (StockLocationCreate, StockLocationUpdate)):
            current = await get_stock_location(ops, budget, identifier)
            fields = change.fields if isinstance(change, StockLocationCreate) else change.changes
            readback = {
                "name": current.name,
                "description": current.description,
                "parent": current.parent_id,
                "structural": current.structural,
                "external": current.external,
            }
            result.verified = all(
                readback[key] == val for key, val in fields.model_dump(exclude_unset=True).items()
            )
            return

        row = await stock_payload(ops, budget, identifier)
        item = parse_stock_item(row)
        result.stock = _stock_state(row, item)
        if isinstance(change, StockItemCreate):
            fields_to_check = change.fields.model_dump(exclude_unset=True)
            fields_to_check.pop("quantity")
            fields_to_check["delete_on_deplete"] = change.fields.delete_on_deplete
            result.verified = item.quantity == Decimal(change.fields.quantity) and all(
                row.get(key) == val for key, val in fields_to_check.items()
            )
            return
        if isinstance(change, StockItemUpdate):
            result.verified = (
                item.quantity == _decimal(before["quantity"])
                and item.location_id == before["location"]
                and all(
                    row.get(key) == val
                    for key, val in change.changes.model_dump(exclude_unset=True).items()
                )
            )
            return
        quantity = _decimal(before["quantity"])
        location = before["location"]
        if isinstance(change, StockChangeStatus):
            result.verified = (
                item.status_code == change.status
                # InvenTree 1.7.4 serializes an unset custom key as the standard status.
                and result.stock.status_custom_key in (None, change.status)
                and item.quantity == quantity
                and item.location_id == location
            )
            return
        amount = Decimal(change.quantity)
        if isinstance(change, StockTransfer) and amount < quantity:
            previous = before.get("destination_children")
            if not isinstance(previous, str):
                return
            children = await _children(ops, budget, identifier, change.location)
            new = [child for pk, child in children.items() if str(pk) not in previous.split(",")]
            if len(new) != 1:
                return
            moved_row = await stock_payload(ops, budget, new[0].stock_item_id)
            moved = parse_stock_item(moved_row)
            if moved_row.get("parent") != identifier or moved.part_id != item.part_id:
                return
            result.transferred_stock = _stock_state(moved_row, moved)
            result.verified = (
                item.quantity == quantity - amount
                and item.location_id == location
                and moved.quantity == amount
                and moved.location_id == change.location
            )
            return
        if isinstance(change, StockTransfer):
            location = change.location
        elif isinstance(change, StockAdd):
            quantity += amount
        elif isinstance(change, StockRemove):
            quantity -= amount
        else:
            quantity = amount
        result.verified = item.quantity == quantity and item.location_id == location
    except InvenTreeMCPError:
        # A confirmed HTTP mutation stays confirmed even when readback fails.
        return
