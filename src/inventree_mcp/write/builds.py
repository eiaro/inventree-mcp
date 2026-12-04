"""Plan preconditions and read-back for native build order actions.

These actions belong to the structure plan framework (``write.structure``): the same
plan/apply tools, snapshots (read-compare), approval, audit and partial-result reporting.
Every action is InvenTree's own endpoint; this module only refuses what is clearly invalid
before planning and reads the result back afterwards. InvenTree's native validation and
calculations remain authoritative and still apply.

Status transitions (InvenTree 1.7.4 ``build/models.py``):

* issue: pending or on hold -> production;
* hold: pending or production -> on hold;
* cancel: pending, production or on hold -> cancelled (irreversible);
* finish: production -> complete.

Completion, cancellation and output completion may run in InvenTree's background worker, so
their read-back can still show the old state: that is reported as unverified (never retried).

Planning validates native variant eligibility and refuses substitutes, tracked components
and outputs, over-allocation, and a second action on the same build in one plan.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Final, Literal, TypeIs

from pydantic import BaseModel

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint
from inventree_mcp.errors import (
    InvalidInputError,
    InvenTreeMCPError,
    NotFoundError,
    UnexpectedResponseError,
)
from inventree_mcp.inventory.bom import _window
from inventree_mcp.inventory.builds import (
    ACTIVE_STATUSES,
    LINE_WINDOW,
    STATUS_NAMES,
    BuildOrder,
    all_incomplete_outputs,
    all_lines,
    build_payload,
    parse_build,
)
from inventree_mcp.inventory.decimals import format_decimal
from inventree_mcp.inventory.part_service import fetch_part, variant_ancestors
from inventree_mcp.inventory.stock import get_stock_location, stock_payload
from inventree_mcp.inventory.upstream import _identifier, _object, _required_id
from inventree_mcp.inventory.upstream_parts import parse_stock_item
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.write.build_models import (
    BUILD_ACTIONS,
    BuildAllocate,
    BuildAllocateBody,
    BuildCancel,
    BuildCancelBody,
    BuildChange,
    BuildCreate,
    BuildFinish,
    BuildFinishBody,
    BuildHold,
    BuildIssue,
    BuildOrderDelete,
    BuildOutputComplete,
    BuildOutputCompleteBody,
    BuildOutputCreate,
    BuildOutputCreateBody,
    BuildState,
    BuildUnallocate,
    BuildUnallocateBody,
    BuildUpdate,
    OutputQuantityItem,
)
from inventree_mcp.write.sourcing import _matches
from inventree_mcp.write.structure_models import (
    BomBuildDependencies,
    Scalar,
    StructureChange,
    StructureOutcome,
)

__all__ = ["MAX_BUILD_STEPS", "destructive", "is_build", "request_body", "snapshot", "verify"]

MAX_BUILD_STEPS: Final = 2  # keeps plan and apply (snapshots, request, read-back) in budget
_DELETE_DEPENDENCY_WINDOW: Final = 25
PENDING, PRODUCTION, ON_HOLD, CANCELLED, COMPLETE = 10, 20, 25, 30, 40
_TRANSITIONS: Final = {
    "build_issue": ((PENDING, ON_HOLD), PRODUCTION),
    "build_hold": ((PENDING, PRODUCTION), ON_HOLD),
    "build_cancel": (ACTIVE_STATUSES, CANCELLED),
    "build_finish": ((PRODUCTION,), COMPLETE),
}
_ALLOCATION_STATUSES: Final = (PENDING, PRODUCTION)
# Stock linked elsewhere is not a free component (fulfilment, installation, consumption).
_LINKS: Final = ("sales_order", "customer", "belongs_to", "consumed_by")


def is_build(change: StructureChange) -> TypeIs[BuildChange]:
    return isinstance(change, BUILD_ACTIONS)


async def location_dependencies(
    ops: ProtectedOperations, budget: OperationBudget, location_id: int
) -> BomBuildDependencies:
    """Scan a bounded window of builds across all statuses for destination references."""
    try:
        rows, retrieval = await _window(
            ops, budget, Endpoint.BUILD_LIST, {}, limit=LINE_WINDOW, offset=0
        )
    except InvenTreeMCPError:
        return BomBuildDependencies(active_build_ids=(), historical_build_ids=(), complete=False)

    complete = retrieval.complete
    active: set[int] = set()
    historical: set[int] = set()
    for payload in rows:
        try:
            row = _object(payload, "build order")
            if "destination" not in row:
                raise UnexpectedResponseError("InvenTree omitted the build destination")
            if _identifier(row["destination"], "build destination", nullable=True) != location_id:
                continue
            pk = _required_id(row, "pk", "build identifier")
            status = _required_id(row, "status", "build status")
            if status not in STATUS_NAMES:
                raise UnexpectedResponseError("InvenTree returned an unknown build status")
        except InvenTreeMCPError:
            complete = False
            continue
        (active if status in ACTIVE_STATUSES else historical).add(pk)

    overlap = active & historical
    return BomBuildDependencies(
        active_build_ids=tuple(sorted(active - overlap)),
        historical_build_ids=tuple(sorted(historical - overlap)),
        complete=complete and not overlap,
    )


def destructive(change: StructureChange) -> bool:
    """Cancellation that also removes allocations or outputs needs explicit confirmation."""
    return isinstance(change, BuildCancel) and (
        change.remove_allocated_stock or change.remove_incomplete_outputs
    )


def request_body(change: BuildChange) -> BaseModel | None:
    if isinstance(change, BuildCreate):
        return change.fields
    if isinstance(change, BuildUpdate):
        return change.changes
    if isinstance(change, (BuildIssue, BuildHold, BuildOrderDelete)):
        return None
    if isinstance(change, BuildCancel):
        return BuildCancelBody(
            remove_allocated_stock=change.remove_allocated_stock,
            remove_incomplete_outputs=change.remove_incomplete_outputs,
        )
    if isinstance(change, BuildFinish):
        return BuildFinishBody(
            accept_overallocated=change.accept_overallocated,
            accept_unallocated=change.accept_unallocated,
            accept_incomplete=change.accept_incomplete,
        )
    if isinstance(change, BuildAllocate):
        return BuildAllocateBody(items=change.allocations)
    if isinstance(change, BuildUnallocate):
        return BuildUnallocateBody(build_line=change.build_line)
    if isinstance(change, BuildOutputCreate):
        sent = {key: getattr(change, key) for key in change.model_fields_set if key != "action"}
        sent.pop("object_id", None)
        return BuildOutputCreateBody(**sent)
    return BuildOutputCompleteBody(
        outputs=[OutputQuantityItem(output=change.output, quantity=change.quantity)],
        location=change.location,
        status_custom_key=change.status,
        accept_incomplete_allocation=change.accept_incomplete_allocation,
        notes=change.notes,
    )


# --------------------------------------------------------------------------- snapshots


def _text(value: Decimal) -> str:
    return format_decimal(value.normalize())


def _state(build: BuildOrder) -> dict[str, Scalar]:
    return {
        "part": build.part_id,
        "status": build.status_code,
        "quantity": _text(build.quantity),
        "completed": _text(build.completed),
    }


async def _delete_snapshot(
    ops: ProtectedOperations, budget: OperationBudget, build: BuildOrder
) -> dict[str, Scalar]:
    if build.status_code != CANCELLED:
        raise InvalidInputError("the build order must be cancelled before permanent deletion")
    state: dict[str, Scalar] = {**_state(build), "reference": build.reference}
    for group, endpoint, link in (
        ("build_lines", Endpoint.BUILD_LINE_LIST, "build"),
        ("allocations", Endpoint.BUILD_ITEM_LIST, "build"),
        ("outputs", Endpoint.STOCK_LIST, "build"),
        ("consumed_stock", Endpoint.STOCK_LIST, "consumed_by"),
        ("child_builds", Endpoint.BUILD_LIST, "parent"),
    ):
        state[f"{group}_ids"] = None
        state[f"{group}_reported_count"] = None
        state[f"{group}_complete"] = False
        try:
            rows, retrieval = await _window(
                ops,
                budget,
                endpoint,
                {link: build.build_id},
                limit=_DELETE_DEPENDENCY_WINDOW,
                offset=0,
            )
            ids = []
            for payload in rows:
                row = _object(payload, "build dependency")
                if _required_id(row, link, "build dependency link") != build.build_id:
                    raise UnexpectedResponseError("InvenTree ignored the build dependency filter")
                ids.append(_required_id(row, "pk", "build dependency identifier"))
        except InvenTreeMCPError:
            continue
        state[f"{group}_ids"] = ",".join(str(pk) for pk in sorted(ids))
        if not retrieval.consistency_warnings:
            state[f"{group}_reported_count"] = retrieval.total_reported
        state[f"{group}_complete"] = retrieval.complete
    return state


def _dates(start: str | None, target: str | None) -> None:
    parsed = []
    for value in (start, target):
        try:
            parsed.append(None if value is None else date.fromisoformat(value))
        except ValueError:
            raise InvalidInputError("invalid build date") from None
    if parsed[0] is not None and parsed[1] is not None and parsed[0] > parsed[1]:
        raise InvalidInputError("the target date must not be before the start date")


async def _location(
    ops: ProtectedOperations, budget: OperationBudget, location_id: int | None, *, stock: bool
) -> None:
    if location_id is None:
        return
    target = await get_stock_location(ops, budget, location_id)
    if stock and target.structural:
        raise InvalidInputError("stock cannot be assigned to a structural location")


def _require_status(build: BuildOrder, allowed: tuple[int, ...], what: str) -> None:
    if build.status_code not in allowed:
        raise InvalidInputError(f"{what} is not possible in build order status {build.status_code}")


def _checked_quantity(value: str) -> Decimal:
    number = Decimal(value)
    if number <= 0:
        raise InvalidInputError("a quantity must be positive")
    return number


async def _create(
    ops: ProtectedOperations, budget: OperationBudget, change: BuildCreate
) -> dict[str, Scalar]:
    fields = change.fields
    _dates(fields.start_date, fields.target_date)
    part = await fetch_part(ops, budget, fields.part)
    if not part.flags["assembly"]:
        raise InvalidInputError(f"part {fields.part} is not marked as an assembly")
    await _location(ops, budget, fields.destination, stock=True)
    rows = await _matches(ops, budget, Endpoint.BUILD_LIST, {"reference": fields.reference})
    wanted = fields.reference.lower()
    for row in rows:
        reference = _object(row, "build order").get("reference")
        if isinstance(reference, str) and reference.lower() == wanted:
            raise InvalidInputError("a build order with this reference already exists")
    return {"part": fields.part, "assembly": True, "reference_free": True}


async def _update(
    ops: ProtectedOperations, budget: OperationBudget, change: BuildUpdate, build: BuildOrder
) -> dict[str, Scalar]:
    changes = change.changes
    if not changes.model_fields_set:
        raise InvalidInputError("a build order update must specify at least one field")
    _require_status(build, ACTIVE_STATUSES, "updating")
    start = changes.start_date if "start_date" in changes.model_fields_set else build.start_date
    target = changes.target_date if "target_date" in changes.model_fields_set else build.target_date
    _dates(start, target)
    if "quantity" in changes.model_fields_set and Decimal(changes.quantity) < build.completed:
        raise InvalidInputError("the quantity cannot be below the quantity already completed")
    await _location(ops, budget, changes.destination, stock=True)
    return {
        **_state(build),
        "title": build.title,
        "batch": build.batch,
        "destination": build.destination_id,
        "start_date": build.start_date,
        "target_date": build.target_date,
        "link": build.link,
        "priority": build.priority,
    }


async def _allocate(
    ops: ProtectedOperations, budget: OperationBudget, change: BuildAllocate, build: BuildOrder
) -> dict[str, Scalar]:
    _require_status(build, _ALLOCATION_STATUSES, "allocation")
    lines = {line.line_id: line for line in await all_lines(ops, budget, change.object_id)}
    state = _state(build)
    seen: set[tuple[int, int]] = set()
    per_line: dict[int, Decimal] = {}
    per_stock: dict[int, Decimal] = {}
    available: dict[int, Decimal] = {}
    for item in change.allocations:
        line = lines.get(item.build_line)
        if line is None:
            raise InvalidInputError(f"{item.build_line} is not a line of this build order")
        if line.trackable:
            raise InvalidInputError("allocating tracked components is outside scope")
        if (item.build_line, item.stock_item) in seen:
            raise InvalidInputError("a stock item may be allocated once per line")
        seen.add((item.build_line, item.stock_item))
        amount = _checked_quantity(item.quantity)
        row = await stock_payload(ops, budget, item.stock_item)
        stock = parse_stock_item(row)
        if not stock.in_stock or row.get("is_building") is not False:
            raise InvalidInputError(f"stock item {item.stock_item} is not in stock")
        if any(row.get(key) is not None for key in _LINKS):
            raise InvalidInputError(f"stock item {item.stock_item} is linked to another record")
        if stock.part_id != line.part_id:
            if not line.allow_variants:
                raise InvalidInputError("the build line does not allow variant stock")
            part = await fetch_part(ops, budget, stock.part_id)
            ancestors = await variant_ancestors(ops, budget, part)
            if line.part_id not in ancestors or part.flags["trackable"] != line.trackable:
                raise InvalidInputError(
                    "select stock from an eligible variant of the build component"
                )
            state[f"variant_{item.stock_item}"] = "/".join(
                str(pk) for pk in (part.part_id, *ancestors)
            )
        if stock.allocated is None:
            raise UnexpectedResponseError("InvenTree omitted the stock item's allocated quantity")
        available[item.stock_item] = max(Decimal(0), stock.quantity - stock.allocated)
        per_stock[item.stock_item] = per_stock.get(item.stock_item, Decimal(0)) + amount
        per_line[item.build_line] = per_line.get(item.build_line, Decimal(0)) + amount
        state[f"stock_{item.stock_item}"] = f"{_text(stock.quantity)}/{_text(stock.allocated)}"
    for stock_id, total in per_stock.items():
        if total > available[stock_id]:
            raise InvalidInputError(f"stock item {stock_id} has too little unallocated stock")
    for line_id, total in per_line.items():
        line = lines[line_id]
        if total > line.unallocated:
            raise InvalidInputError(f"line {line_id} would be allocated beyond its requirement")
        state[f"line_{line_id}"] = f"{_text(line.allocated)}/{_text(line.consumed)}"
    return state


async def _unallocate(
    ops: ProtectedOperations, budget: OperationBudget, change: BuildUnallocate, build: BuildOrder
) -> dict[str, Scalar]:
    _require_status(build, ACTIVE_STATUSES, "deallocation")
    lines = {line.line_id: line for line in await all_lines(ops, budget, change.object_id)}
    line = lines.get(change.build_line)
    if line is None:
        raise InvalidInputError(f"{change.build_line} is not a line of this build order")
    if line.trackable:
        raise InvalidInputError("deallocating tracked components is outside scope")
    if line.allocated <= 0:
        raise InvalidInputError("nothing is allocated to this line")
    return {**_state(build), f"line_{line.line_id}": _text(line.allocated)}


async def _output_create(
    ops: ProtectedOperations, budget: OperationBudget, change: BuildOutputCreate, build: BuildOrder
) -> dict[str, Scalar]:
    _require_status(build, (PRODUCTION,), "creating an output")
    outputs = await all_incomplete_outputs(ops, budget, change.object_id)
    pending = sum((output.quantity for output in outputs), Decimal(0))
    remaining = max(Decimal(0), build.quantity - build.completed - pending)
    if _checked_quantity(change.quantity) > remaining:
        raise InvalidInputError(
            f"output quantity exceeds the remaining capacity of {_text(remaining)} "
            "after accounting for completed and in-production outputs"
        )
    part = await fetch_part(ops, budget, build.part_id)
    lines = await all_lines(ops, budget, change.object_id)
    if part.flags["trackable"] or any(line.trackable for line in lines):
        raise InvalidInputError("serialized (tracked) build outputs are outside scope")
    await _location(ops, budget, change.location, stock=True)
    return {**_state(build), "incomplete_output_quantity": _text(pending)}


async def _output_complete(
    ops: ProtectedOperations,
    budget: OperationBudget,
    change: BuildOutputComplete,
    build: BuildOrder,
) -> dict[str, Scalar]:
    _require_status(build, (PRODUCTION,), "completing an output")
    row = await stock_payload(ops, budget, change.output)
    output = parse_stock_item(row)
    if row.get("is_building") is not True or row.get("build") != change.object_id:
        raise InvalidInputError("the stock item is not an output in production of this build")
    if output.serial is not None:
        raise InvalidInputError("serialized (tracked) build outputs are outside scope")
    amount = _checked_quantity(change.quantity)
    if amount > output.quantity:
        raise InvalidInputError("the quantity exceeds the build output")
    remaining = max(Decimal(0), build.quantity - build.completed)
    if amount > remaining:
        raise InvalidInputError(
            f"completion quantity exceeds the remaining build quantity of {_text(remaining)}"
        )
    await _location(ops, budget, change.location, stock=True)
    return {
        **_state(build),
        "output_quantity": _text(output.quantity),
        "output_location": output.location_id,
    }


async def snapshot(
    ops: ProtectedOperations, budget: OperationBudget, change: BuildChange
) -> dict[str, Scalar]:
    if isinstance(change, BuildCreate):
        return await _create(ops, budget, change)
    build = parse_build(await build_payload(ops, budget, change.object_id))
    if isinstance(change, BuildOrderDelete):
        return await _delete_snapshot(ops, budget, build)
    if isinstance(change, BuildUpdate):
        return await _update(ops, budget, change, build)
    if isinstance(change, BuildAllocate):
        return await _allocate(ops, budget, change, build)
    if isinstance(change, BuildUnallocate):
        return await _unallocate(ops, budget, change, build)
    if isinstance(change, BuildOutputCreate):
        return await _output_create(ops, budget, change, build)
    if isinstance(change, BuildOutputComplete):
        return await _output_complete(ops, budget, change, build)
    allowed, _ = _TRANSITIONS[change.action]
    _require_status(build, allowed, change.action.removeprefix("build_"))
    state = _state(build)
    if not isinstance(change, BuildFinish):
        return state
    if not change.accept_incomplete and build.completed < build.quantity:
        raise InvalidInputError(
            "the ordered quantity has not been produced; accept_incomplete is required"
        )
    if not change.accept_unallocated:
        # Native finish checks all untracked, non-consumable build lines.
        for line in await all_lines(ops, budget, change.object_id):
            if line.trackable or line.kind == "consumable":
                continue
            if line.unallocated > 0:
                raise InvalidInputError(
                    f"build line {line.line_id} needs {_text(line.unallocated)} more allocated; "
                    "allocate the missing stock before finishing or set accept_unallocated"
                )
            state[f"line_{line.line_id}"] = (
                f"{_text(line.quantity)}/{_text(line.allocated)}/{_text(line.consumed)}"
            )
    return state


# ------------------------------------------------------------------------------ read-back


def _same(sent: object, stored: object) -> bool:
    if isinstance(sent, int) and not isinstance(sent, bool):
        # Decimal fields serialize as strings in a model dump.
        try:
            return Decimal(sent) == Decimal(str(stored))
        except InvalidOperation:
            return False
    return (sent or None) == (stored or None) if isinstance(sent, str) else sent == stored


# InvenTree 1.7.4 runs cancellation, completion and output completion as DEFERRABLE background
# tasks: the HTTP response arrives before the build changes. A pending read-back is re-read a
# bounded number of times within the operation deadline, never by repeating the mutation.
RUNNING: Final = "running"
RECHECKS: Final = 2
RECHECK_DELAY_SECONDS = 1.0


def _task_finished(change: BuildChange, created: Mapping[str, object] | None) -> bool:
    """True if a TaskDetail response (output completion) says the task already ended."""
    return (
        isinstance(change, BuildOutputComplete)
        and created is not None
        and "task_id" in created
        and created.get("complete") is True
    )


async def _verify_state(
    ops: ProtectedOperations,
    budget: OperationBudget,
    change: BuildChange,
    before: dict[str, Scalar],
    build: BuildOrder,
    created: Mapping[str, object] | None,
    state: BuildState,
) -> bool | Literal["running"] | None:
    if isinstance(change, BuildCreate):
        stored = build.model_dump()
        names = {
            "part": "part_id",
            "reference": "reference",
            "quantity": "quantity",
            "title": "title",
            "batch": "batch",
            "destination": "destination_id",
            "start_date": "start_date",
            "target_date": "target_date",
            "link": "link",
            "priority": "priority",
        }
        return all(
            _same(value, stored[names[key]])
            for key, value in change.fields.model_dump(exclude_unset=True).items()
        )
    if isinstance(change, BuildUpdate):
        stored = build.model_dump()
        names = {
            "quantity": "quantity",
            "title": "title",
            "batch": "batch",
            "destination": "destination_id",
            "start_date": "start_date",
            "target_date": "target_date",
            "link": "link",
            "priority": "priority",
        }
        return all(
            _same(value, stored[names[key]])
            for key, value in change.changes.model_dump(exclude_unset=True).items()
        )
    if change.action in _TRANSITIONS:
        _, expected = _TRANSITIONS[change.action]
        if build.status_code == expected:
            if isinstance(change, BuildFinish):
                # Native completion consumes the allocations: none may remain.
                remaining = await all_lines(ops, budget, change.object_id)
                return all(line.allocated == 0 for line in remaining)
            return True
        # Completion and cancellation may still be running in InvenTree's worker.
        pending = change.action in ("build_cancel", "build_finish")
        return RUNNING if pending and build.status_code == before["status"] else False
    if isinstance(change, (BuildAllocate, BuildUnallocate)):
        lines = {line.line_id: line for line in await all_lines(ops, budget, change.object_id)}
        if isinstance(change, BuildUnallocate):
            line = lines.get(change.build_line)
            return line is not None and line.allocated == 0
        added: dict[int, Decimal] = {}
        for item in change.allocations:
            added[item.build_line] = added.get(item.build_line, Decimal(0)) + Decimal(item.quantity)
        for line_id, amount in added.items():
            previous = before[f"line_{line_id}"]
            line = lines.get(line_id)
            if line is None or not isinstance(previous, str):
                return False
            if line.allocated != Decimal(previous.split("/")[0]) + amount:
                return False
        return True
    if isinstance(change, BuildOutputCreate):
        raw = None if created is None else created.get("pk")
        if type(raw) is not int:
            return None
        row = await stock_payload(ops, budget, raw)
        output = parse_stock_item(row)
        state.output_id = raw
        return (
            row.get("is_building") is True
            and row.get("build") == change.object_id
            and output.quantity == Decimal(change.quantity)
            and (change.location is None or output.location_id == change.location)
            and ("batch_code" not in change.model_fields_set or output.batch == change.batch_code)
        )
    if isinstance(change, BuildOutputComplete):
        previous_done = before["completed"]
        if not isinstance(previous_done, str):
            return None
        if build.completed == Decimal(previous_done):
            return RUNNING  # still running in the background, or not applied: never retried
        if build.completed != Decimal(previous_done) + Decimal(change.quantity):
            return False
        row = await stock_payload(ops, budget, change.output)
        output = parse_stock_item(row)
        previous_quantity = Decimal(str(before["output_quantity"]))
        if Decimal(change.quantity) == previous_quantity:
            return row.get("is_building") is False and output.location_id == change.location
        return row.get("is_building") is True and output.quantity == (
            previous_quantity - Decimal(change.quantity)
        )
    return None


async def verify(
    ops: ProtectedOperations,
    budget: OperationBudget,
    change: BuildChange,
    before: dict[str, Scalar] | None,
    result: StructureOutcome,
    created: Mapping[str, object] | None,
    *,
    rechecks: int = RECHECKS,
) -> None:
    """Set ``result.build``, ``result.verified`` and ``result.verification_pending`` from the
    build as InvenTree now reports it. A confirmed HTTP mutation stays confirmed even when the
    read-back fails. A background task still running leaves ``verification_pending`` set."""
    if result.object_id is None or before is None:
        return
    finished = _task_finished(change, created)
    try:
        if isinstance(change, BuildOrderDelete):
            try:
                await build_payload(ops, budget, result.object_id)
            except NotFoundError:
                result.verified = True
            else:
                result.verified = False
            return
        for attempt in range(rechecks + 1):
            if attempt:
                await budget.sleep(RECHECK_DELAY_SECONDS)
            build = parse_build(await build_payload(ops, budget, result.object_id))
            state = BuildState(
                build_id=build.build_id,
                status_code=build.status_code,
                quantity=_text(build.quantity),
                completed=_text(build.completed),
            )
            result.build = state
            checked = await _verify_state(ops, budget, change, before, build, created, state)
            if isinstance(checked, str) and not finished:
                result.verified, result.verification_pending = None, True
                continue
            # A finished task without the expected change is a genuine failure.
            result.verified = False if isinstance(checked, str) else checked
            result.verification_pending = False
            return
    except InvenTreeMCPError:
        return
