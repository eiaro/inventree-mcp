"""Build order discovery, required components, allocations and stock. Read-only.

Sources: the InvenTree API v570 schema and the 1.7.4 source (``build/api.py``,
``build/serializers.py``, ``build/models.py``): ``/api/build/`` and ``/api/build/{id}/``,
``/api/build/line/`` (the components a build requires, with InvenTree's allocated, consumed
and stock figures), ``/api/build/item/`` (allocations) and ``/api/stock/`` filtered by
``build`` (outputs) or ``consumed_by`` (consumed stock).

InvenTree's own figures are authoritative. The only derived values are ``unallocated`` (what
a line still needs: required less allocated less consumed) and ``shortfall`` (what remains
after InvenTree's available stock), labelled as such. Build lists have no unique ordering
key upstream, so a window is complete only if it covers every match.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint, JsonValue, QueryValue
from inventree_mcp.errors import UnexpectedResponseError
from inventree_mcp.inventory.bom import _window
from inventree_mcp.inventory.decimals import DecimalString, parse_decimal
from inventree_mcp.inventory.models import Retrieval
from inventree_mcp.inventory.upstream import (
    _flag,
    _identifier,
    _object,
    _optional_text,
    _required_id,
    _required_text,
    _text,
)
from inventree_mcp.inventory.upstream_parts import parse_stock_item
from inventree_mcp.operations import ProtectedOperations

__all__ = [
    "BuildAllocation",
    "BuildAllocationsResult",
    "BuildLine",
    "BuildLinesResult",
    "BuildOrder",
    "BuildOrderListResult",
    "BuildStockResult",
    "all_incomplete_outputs",
    "all_lines",
    "build_payload",
    "get_build_lines",
    "get_build_order",
    "list_build_allocations",
    "list_build_orders",
    "list_build_stock",
    "parse_build",
    "parse_line",
]

_CONFIG = ConfigDict(frozen=True, extra="forbid")
LINE_WINDOW: Final = 250
STATUS_NAMES: Final = {
    10: "pending",
    20: "production",
    25: "on_hold",
    30: "cancelled",
    40: "complete",
}
ACTIVE_STATUSES: Final = (10, 20, 25)

Kind = Literal["mandatory", "optional", "consumable"]
Assessment = Literal[
    "shortages_found", "no_shortages_in_available_stock", "insufficient_information"
]

CAVEATS: Final = (
    "Figures are InvenTree's own. 'unallocated' is the required quantity less the allocated and "
    "consumed quantities; 'shortfall' is what remains of it after InvenTree's available stock.",
    "Available stock is the component's own stock only; variant, substitute and external stock "
    "and open purchase orders are shown separately and never counted.",
    "No automatic substitution or purchasing is performed. This is not a statement that the "
    "build can be completed.",
    "Tracked (serialized) components and optional or consumable lines are outside the "
    "assessment, which covers mandatory untracked lines.",
    "Empty build lines provide insufficient information to assess material shortages.",
)


# ------------------------------------------------------------------------------ models


class BuildOrder(BaseModel):
    model_config = _CONFIG

    build_id: int
    reference: str
    title: str
    part_id: int = Field(description="The assembly being built.")
    part_name: str
    part_ipn: str | None
    quantity: DecimalString = Field(description="Ordered quantity.")
    completed: DecimalString = Field(description="Completed (produced) quantity.")
    status_code: int = Field(
        description="10 pending, 20 production, 25 on hold, 30 cancelled, 40 complete."
    )
    status: str
    status_custom_key: int | None
    overdue: bool
    creation_date: str | None
    start_date: str | None
    target_date: str | None
    completion_date: str | None
    batch: str | None
    destination_id: int | None
    parent_id: int | None
    sales_order_id: int | None
    take_from_id: int | None
    project_code_id: int | None
    responsible_id: int | None
    issued_by_id: int | None
    priority: int
    external: bool
    link: str


class BuildOrderListResult(BaseModel):
    model_config = _CONFIG

    items: tuple[BuildOrder, ...]
    retrieval: Retrieval


class BuildAllocation(BaseModel):
    model_config = _CONFIG

    allocation_id: int
    build_id: int
    build_line_id: int | None
    stock_item_id: int
    part_id: int | None
    quantity: DecimalString
    location_id: int | None
    install_into_id: int | None = Field(description="Tracked allocations only.")
    bom_reference: str


class BuildLine(BaseModel):
    model_config = _CONFIG

    line_id: int
    build_id: int
    bom_item_id: int
    part_id: int = Field(description="The component.")
    part_name: str | None
    part_ipn: str | None
    reference: str
    kind: Kind
    trackable: bool
    allow_variants: bool
    inherited: bool
    quantity: DecimalString = Field(description="Required for the whole build order.")
    allocated: DecimalString
    consumed: DecimalString
    unallocated: DecimalString = Field(
        description="Derived: required - allocated - consumed, min 0."
    )
    available_stock: DecimalString
    shortfall: DecimalString = Field(description="Derived: unallocated - available_stock, min 0.")
    available_variant_stock: DecimalString
    available_substitute_stock: DecimalString
    external_stock: DecimalString
    on_order: DecimalString
    in_production: DecimalString
    allocations: tuple[BuildAllocation, ...] | None = Field(
        description="Only when requested (include_allocations)."
    )


class Requirements(BaseModel):
    model_config = _CONFIG

    lines: int
    mandatory_lines: int
    optional_lines: int
    consumable_lines: int
    mandatory_lines_unallocated: int = Field(description="Mandatory lines with unallocated > 0.")
    mandatory_lines_short: int = Field(description="Mandatory lines with shortfall > 0.")
    assessment: Assessment
    caveats: tuple[str, ...]


class BuildLinesResult(BaseModel):
    model_config = _CONFIG

    build: BuildOrder
    lines: tuple[BuildLine, ...]
    requirements: Requirements
    retrieval: Retrieval


class BuildAllocationsResult(BaseModel):
    model_config = _CONFIG

    build_id: int
    allocations: tuple[BuildAllocation, ...]
    retrieval: Retrieval


class BuildStockItem(BaseModel):
    model_config = _CONFIG

    stock_item_id: int
    part_id: int
    quantity: DecimalString
    location_id: int | None
    status_code: int
    batch: str | None
    serial: str | None
    in_stock: bool
    is_building: bool = Field(description="True: an output still in production.")


class BuildStockResult(BaseModel):
    model_config = _CONFIG

    build_id: int
    kind: Literal["outputs", "consumed"]
    items: tuple[BuildStockItem, ...]
    retrieval: Retrieval


# ----------------------------------------------------------------------------- parsing


def _number(obj: dict[str, JsonValue], key: str, what: str) -> Decimal:
    value = parse_decimal(obj.get(key), what, nullable=False)
    if value is None:  # pragma: no cover - nullable=False never returns None
        raise UnexpectedResponseError(f"InvenTree returned an unexpected {what}")
    return value


def _date(obj: dict[str, JsonValue], key: str, what: str) -> str | None:
    return _text(obj.get(key), what, 10, nullable=True)


def parse_build(payload: JsonValue) -> BuildOrder:
    obj = _object(payload, "build order")
    detail = obj.get("part_detail")
    ipn = None
    if isinstance(detail, dict):
        ipn = _text(detail.get("IPN"), "build part IPN", 100, nullable=True) or None
    priority = obj.get("priority")
    if type(priority) is not int or priority < 0:
        raise UnexpectedResponseError("InvenTree returned an unexpected build priority")
    status = obj.get("status")
    if type(status) is not int or status not in STATUS_NAMES:
        raise UnexpectedResponseError("InvenTree returned an unexpected build status")
    return BuildOrder(
        build_id=_required_id(obj, "pk", "build identifier"),
        reference=_required_text(obj, "reference", "build reference", 64),
        title=_optional_text(obj, "title", "build title", 100),
        part_id=_required_id(obj, "part", "build part"),
        part_name=_required_text(obj, "part_name", "build part name", 100),
        part_ipn=ipn,
        quantity=_number(obj, "quantity", "build quantity"),
        completed=_number(obj, "completed", "build completed quantity"),
        status_code=status,
        status=STATUS_NAMES[status],
        status_custom_key=_identifier(obj.get("status_custom_key"), "custom status", nullable=True),
        overdue=_flag(obj.get("overdue"), "build overdue flag"),
        creation_date=_date(obj, "creation_date", "build creation date"),
        start_date=_date(obj, "start_date", "build start date"),
        target_date=_date(obj, "target_date", "build target date"),
        completion_date=_date(obj, "completion_date", "build completion date"),
        batch=_text(obj.get("batch"), "build batch", 100, nullable=True),
        destination_id=_identifier(obj.get("destination"), "build destination", nullable=True),
        parent_id=_identifier(obj.get("parent"), "build parent", nullable=True),
        sales_order_id=_identifier(obj.get("sales_order"), "build sales order", nullable=True),
        take_from_id=_identifier(obj.get("take_from"), "build source location", nullable=True),
        project_code_id=_identifier(obj.get("project_code"), "build project code", nullable=True),
        responsible_id=_identifier(obj.get("responsible"), "build responsible", nullable=True),
        issued_by_id=_identifier(obj.get("issued_by"), "build issuer", nullable=True),
        priority=priority,
        external=_flag(obj.get("external"), "build external flag"),
        link=_text(obj.get("link"), "build link", 500, nullable=True) or "",
    )


def parse_allocation(payload: JsonValue) -> BuildAllocation:
    obj = _object(payload, "build allocation")
    detail = obj.get("part_detail")
    part_id = None
    if isinstance(detail, dict):
        part_id = _identifier(detail.get("pk"), "allocation part", nullable=True)
    return BuildAllocation(
        allocation_id=_required_id(obj, "pk", "allocation identifier"),
        build_id=_required_id(obj, "build", "allocation build"),
        build_line_id=_identifier(obj.get("build_line"), "allocation line", nullable=True),
        stock_item_id=_required_id(obj, "stock_item", "allocation stock item"),
        part_id=part_id,
        quantity=_number(obj, "quantity", "allocation quantity"),
        location_id=_identifier(obj.get("location"), "allocation location", nullable=True),
        install_into_id=_identifier(obj.get("install_into"), "allocation output", nullable=True),
        bom_reference=_text(obj.get("bom_reference"), "allocation reference", 5000, nullable=True)
        or "",
    )


def parse_line(payload: JsonValue) -> BuildLine:
    obj = _object(payload, "build line")
    optional = _flag(obj.get("optional"), "build line optional flag")
    consumable = _flag(obj.get("consumable"), "build line consumable flag")
    detail = obj.get("part_detail")
    name = ipn = None
    if isinstance(detail, dict):
        name = _text(detail.get("name"), "build line part name", 100, nullable=True)
        ipn = _text(detail.get("IPN"), "build line part IPN", 100, nullable=True) or None
    required = _number(obj, "quantity", "build line quantity")
    allocated = _number(obj, "allocated", "build line allocated quantity")
    consumed = _number(obj, "consumed", "build line consumed quantity")
    available = _number(obj, "available_stock", "build line available stock")
    unallocated = max(Decimal(0), required - allocated - consumed)
    raw = obj.get("allocations")
    if raw is not None and not isinstance(raw, list):
        raise UnexpectedResponseError("InvenTree returned unexpected build line allocations")
    return BuildLine(
        line_id=_required_id(obj, "pk", "build line identifier"),
        build_id=_required_id(obj, "build", "build line build"),
        bom_item_id=_required_id(obj, "bom_item", "build line BOM item"),
        part_id=_required_id(obj, "part", "build line part"),
        part_name=name,
        part_ipn=ipn,
        reference=_text(obj.get("reference"), "build line reference", 5000, nullable=True) or "",
        kind="consumable" if consumable else ("optional" if optional else "mandatory"),
        trackable=_flag(obj.get("trackable"), "build line trackable flag"),
        allow_variants=_flag(obj.get("allow_variants"), "build line variants flag"),
        inherited=_flag(obj.get("inherited"), "build line inherited flag"),
        quantity=required,
        allocated=allocated,
        consumed=consumed,
        unallocated=unallocated,
        available_stock=available,
        shortfall=max(Decimal(0), unallocated - available),
        available_variant_stock=_number(obj, "available_variant_stock", "build line variant stock"),
        available_substitute_stock=_number(
            obj, "available_substitute_stock", "build line substitute stock"
        ),
        external_stock=_number(obj, "external_stock", "build line external stock"),
        on_order=_number(obj, "on_order", "build line on-order quantity"),
        in_production=_number(obj, "in_production", "build line in-production quantity"),
        allocations=None if raw is None else tuple(parse_allocation(a) for a in raw),
    )


def summarize(lines: tuple[BuildLine, ...], *, complete: bool) -> Requirements:
    mandatory = [line for line in lines if line.kind == "mandatory"]
    short = [line for line in mandatory if not line.trackable and line.shortfall > 0]
    unallocated = [line for line in mandatory if not line.trackable and line.unallocated > 0]
    if not complete or not lines:
        assessment: Assessment = "insufficient_information"
    elif short:
        assessment = "shortages_found"
    else:
        assessment = "no_shortages_in_available_stock"
    return Requirements(
        lines=len(lines),
        mandatory_lines=len(mandatory),
        optional_lines=sum(line.kind == "optional" for line in lines),
        consumable_lines=sum(line.kind == "consumable" for line in lines),
        mandatory_lines_unallocated=len(unallocated),
        mandatory_lines_short=len(short),
        assessment=assessment,
        caveats=CAVEATS,
    )


# ------------------------------------------------------------------------------ reading


async def build_payload(
    ops: ProtectedOperations, budget: OperationBudget, build_id: int
) -> dict[str, JsonValue]:
    row = _object(
        await ops.get_json(
            Endpoint.BUILD_DETAIL, {"part_detail": True}, budget=budget, object_id=build_id
        ),
        "build order",
    )
    if _required_id(row, "pk", "build identifier") != build_id:
        raise UnexpectedResponseError("InvenTree returned a different build order")
    return row


async def get_build_order(
    ops: ProtectedOperations, budget: OperationBudget, *, build_id: int
) -> BuildOrder:
    return parse_build(await build_payload(ops, budget, build_id))


async def list_build_orders(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    search: str | None,
    part_id: int | None,
    status: int | None,
    outstanding: bool | None,
    overdue: bool | None,
    limit: int,
    offset: int,
) -> BuildOrderListResult:
    params: dict[str, QueryValue] = {"part_detail": True}
    if search is not None:
        params["search"] = search
    if part_id is not None:
        params["part"] = part_id
    if status is not None:
        params["status"] = status
    if outstanding is not None:
        params["outstanding"] = outstanding
    if overdue is not None:
        params["overdue"] = overdue
    rows, retrieval = await _window(
        ops, budget, Endpoint.BUILD_LIST, params, limit=limit, offset=offset
    )
    items = tuple(parse_build(row) for row in rows)
    if part_id is not None and any(item.part_id != part_id for item in items):
        raise UnexpectedResponseError("InvenTree ignored the part filter")
    return BuildOrderListResult(items=items, retrieval=retrieval)


async def _lines(
    ops: ProtectedOperations,
    budget: OperationBudget,
    build_id: int,
    *,
    include_allocations: bool,
    limit: int,
    offset: int,
) -> tuple[tuple[BuildLine, ...], Retrieval]:
    params: dict[str, QueryValue] = {"build": build_id, "part_detail": True}
    if include_allocations:
        params["allocations"] = True
    rows, retrieval = await _window(
        ops, budget, Endpoint.BUILD_LINE_LIST, params, limit=limit, offset=offset
    )
    lines = tuple(parse_line(row) for row in rows)
    if any(line.build_id != build_id for line in lines):
        raise UnexpectedResponseError("InvenTree ignored the build filter")
    return lines, retrieval


async def all_lines(
    ops: ProtectedOperations, budget: OperationBudget, build_id: int
) -> tuple[BuildLine, ...]:
    """Every line of the build, or a refusal (used by write validation)."""
    lines, retrieval = await _lines(
        ops, budget, build_id, include_allocations=False, limit=LINE_WINDOW, offset=0
    )
    if not retrieval.complete:
        raise UnexpectedResponseError("the build order lines could not be read completely")
    return lines


async def get_build_lines(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    build_id: int,
    include_allocations: bool,
    limit: int,
    offset: int,
) -> BuildLinesResult:
    build = await get_build_order(ops, budget, build_id=build_id)
    lines, retrieval = await _lines(
        ops, budget, build_id, include_allocations=include_allocations, limit=limit, offset=offset
    )
    return BuildLinesResult(
        build=build,
        lines=lines,
        requirements=summarize(lines, complete=retrieval.complete),
        retrieval=retrieval,
    )


async def list_build_allocations(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    build_id: int,
    build_line_id: int | None,
    limit: int,
    offset: int,
) -> BuildAllocationsResult:
    await build_payload(ops, budget, build_id)  # unknown build -> not found
    params: dict[str, QueryValue] = {"build": build_id, "part_detail": True}
    if build_line_id is not None:
        params["build_line"] = build_line_id
    rows, retrieval = await _window(
        ops, budget, Endpoint.BUILD_ITEM_LIST, params, limit=limit, offset=offset
    )
    items = tuple(parse_allocation(row) for row in rows)
    if any(item.build_id != build_id for item in items):
        raise UnexpectedResponseError("InvenTree ignored the build filter")
    return BuildAllocationsResult(build_id=build_id, allocations=items, retrieval=retrieval)


async def list_build_stock(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    build_id: int,
    kind: Literal["outputs", "consumed"],
    limit: int,
    offset: int,
) -> BuildStockResult:
    await build_payload(ops, budget, build_id)
    return await _build_stock(ops, budget, build_id, kind, limit, offset)


async def all_incomplete_outputs(
    ops: ProtectedOperations, budget: OperationBudget, build_id: int
) -> tuple[BuildStockItem, ...]:
    result = await _build_stock(ops, budget, build_id, "outputs", LINE_WINDOW, 0)
    if not result.retrieval.complete:
        raise UnexpectedResponseError("the build outputs could not be read completely")
    return tuple(item for item in result.items if item.is_building)


async def _build_stock(
    ops: ProtectedOperations,
    budget: OperationBudget,
    build_id: int,
    kind: Literal["outputs", "consumed"],
    limit: int,
    offset: int,
) -> BuildStockResult:
    key = "build" if kind == "outputs" else "consumed_by"
    rows, retrieval = await _window(
        ops,
        budget,
        Endpoint.STOCK_LIST,
        {key: build_id, "path_detail": True},
        limit=limit,
        offset=offset,
    )
    found = []
    for row in rows:
        item = parse_stock_item(row)
        if _object(row, "stock item").get(key) != build_id:
            raise UnexpectedResponseError("InvenTree ignored the build filter")
        found.append(
            BuildStockItem(
                stock_item_id=item.stock_item_id,
                part_id=item.part_id,
                quantity=item.quantity,
                location_id=item.location_id,
                status_code=item.status_code,
                batch=item.batch,
                serial=item.serial,
                in_stock=item.in_stock,
                is_building=_flag(_object(row, "stock item").get("is_building"), "building flag"),
            )
        )
    return BuildStockResult(build_id=build_id, kind=kind, items=tuple(found), retrieval=retrieval)
