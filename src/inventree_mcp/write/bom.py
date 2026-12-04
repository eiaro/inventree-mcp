"""Validation and read-back for BOM item and substitute changes.

These change types belong to the structure plan framework (``write.structure``): the same
plan/apply tools, snapshots (read-compare), deletion confirmation, audit and partial-result
reporting. This module adds plan-time validation and read-back verification.

Validated before planning (InvenTree enforces its own rules as well):

* the parent must be a part InvenTree marks as an assembly and must not be locked; the
  component must be marked as a component. Part flags are never changed here;
* a part may not contain itself, and a change may not create a cycle: the component must not
  (transitively) use the parent. This is checked with InvenTree's where-used filter, which
  also follows variant and substitute relations, so it errs on the side of refusing. If the
  chain is too deep or too large to check, the change is refused;
* a component appears once per BOM; a substitute once per BOM item, and it is neither the
  BOM item's component nor its assembly;
* quantities: quantity > 0, attrition 0-100 percent, rounding multiple > 0.

BOM validation (``validated``) and part flags are never written.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Final

from pydantic import BaseModel

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint
from inventree_mcp.errors import (
    InvalidInputError,
    InvenTreeMCPError,
    NotFoundError,
    UnexpectedResponseError,
)
from inventree_mcp.inventory.bom import (
    _window,
    check_bom_owners,
    get_bom_item,
    parse_bom_item,
    parse_substitute,
)
from inventree_mcp.inventory.part_service import fetch_part
from inventree_mcp.inventory.upstream import _object, _required_id
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.write.sourcing import _matches
from inventree_mcp.write.structure_models import (
    BomBuildDependencies,
    BomItemCreate,
    BomItemDelete,
    BomItemUpdate,
    BomSubstituteCreate,
    BomSubstituteUpdate,
    Scalar,
    StructureChange,
)

__all__ = ["MAX_BOM_STEPS", "Checks", "is_bom", "validate", "verify"]

PREFIXES: Final = ("bom_item_", "bom_substitute_")
MAX_BOM_STEPS: Final = 8  # keeps plan and apply (snapshot, request, read-back) in budget
MAX_CHAIN_LOOKUPS: Final = 12  # where-used requests allowed for one cycle check
_DECIMALS: Final = ("quantity", "setup_quantity", "attrition", "rounding_multiple")


def is_bom(change: StructureChange) -> bool:
    return change.action.startswith(PREFIXES)


async def build_dependencies(
    ops: ProtectedOperations, budget: OperationBudget, bom_item_id: int
) -> BomBuildDependencies:
    """Read direct BuildLine links using InvenTree's native active-order classification."""
    groups: list[tuple[int, ...]] = []
    complete = True
    for active in (True, False):
        try:
            rows, retrieval = await _window(
                ops,
                budget,
                Endpoint.BUILD_LINE_LIST,
                {"bom_item": bom_item_id, "order_outstanding": active},
                limit=25,
                offset=0,
            )
            build_ids = set()
            for payload in rows:
                row = _object(payload, "build line")
                if _required_id(row, "bom_item", "build line BOM item") != bom_item_id:
                    raise UnexpectedResponseError("InvenTree ignored the BOM item filter")
                build_ids.add(_required_id(row, "build", "build line build order"))
        except InvenTreeMCPError:
            groups.append(())
            complete = False
        else:
            groups.append(tuple(sorted(build_ids)))
            complete = complete and retrieval.complete

    active_ids, historical_ids = groups
    overlap = set(active_ids).intersection(historical_ids)
    return BomBuildDependencies(
        active_build_ids=tuple(pk for pk in active_ids if pk not in overlap),
        historical_build_ids=tuple(pk for pk in historical_ids if pk not in overlap),
        complete=complete and not overlap,
    )


def _decimal(value: Scalar) -> Decimal:
    try:
        return Decimal(str(value))
    except InvalidOperation:
        raise InvalidInputError("a BOM quantity is not a number") from None


def _int(value: Scalar) -> int:
    if type(value) is not int:
        raise UnexpectedResponseError("InvenTree returned an unexpected BOM association")
    return value


class Checks:
    """Association, duplicate and cycle checks with a per-plan cache."""

    def __init__(self, ops: ProtectedOperations, budget: OperationBudget) -> None:
        self.ops = ops
        self.budget = budget
        self.ok_assemblies: set[int] = set()
        self.ok_components: set[int] = set()
        self.boms: dict[int, dict[int, int]] = {}
        self.ancestors: dict[int, set[int]] = {}
        self.direct_parents: dict[int, set[int]] = {}
        self.planned_parents: dict[int, set[int]] = {}
        self.lookups = 0

    async def assembly(self, part_id: int) -> None:
        if part_id not in self.ok_assemblies:
            part = await fetch_part(self.ops, self.budget, part_id)
            if not part.flags["assembly"]:
                raise InvalidInputError(f"part {part_id} is not marked as an assembly")
            if part.flags["locked"]:
                raise InvalidInputError(f"part {part_id} is locked")
            self.ok_assemblies.add(part_id)

    async def component(self, part_id: int) -> None:
        if part_id not in self.ok_components:
            part = await fetch_part(self.ops, self.budget, part_id)
            if not part.flags["component"]:
                raise InvalidInputError(f"part {part_id} is not marked as a component")
            self.ok_components.add(part_id)

    async def contents(self, assembly_id: int) -> dict[int, int]:
        """component id -> BOM item id for the assembly's BOM (a complete read, or refused)."""
        if assembly_id not in self.boms:
            records = await _matches(
                self.ops, self.budget, Endpoint.BOM_LIST, {"part": assembly_id}
            )
            items = tuple(parse_bom_item(payload) for payload in records)
            await check_bom_owners(self.ops, self.budget, assembly_id, items)
            self.boms[assembly_id] = {item.component_id: item.bom_item_id for item in items}
        return self.boms[assembly_id]

    async def used_in(self, part_id: int) -> set[int]:
        """Every assembly that (transitively) uses the part, by InvenTree's where-used filter."""
        if part_id not in self.ancestors:
            seen: set[int] = set()
            frontier = {part_id}
            while frontier:
                nxt: set[int] = set()
                for node in frontier:
                    if node not in self.direct_parents:
                        self.lookups += 1
                        if self.lookups > MAX_CHAIN_LOOKUPS:
                            raise InvalidInputError(
                                "the BOM chain is too large to check for cycles"
                            )
                        self.direct_parents[node] = {
                            _required_id(_object(payload, "BOM item"), "part", "BOM item")
                            for payload in await _matches(
                                self.ops, self.budget, Endpoint.BOM_LIST, {"uses": node}
                            )
                        }
                    for assembly in self.direct_parents[node] | self.planned_parents.get(
                        node, set()
                    ):
                        if assembly not in seen:
                            seen.add(assembly)
                            nxt.add(assembly)
                frontier = nxt
            self.ancestors[part_id] = seen
        return self.ancestors[part_id]

    async def no_cycle(self, assembly_id: int, component_id: int) -> None:
        if component_id == assembly_id or component_id in await self.used_in(assembly_id):
            raise InvalidInputError("this would make an assembly contain itself")
        self.planned_parents.setdefault(component_id, set()).add(assembly_id)
        self.ancestors.clear()

    async def unique_component(
        self, assembly_id: int, component_id: int, exclude: int | None
    ) -> None:
        existing = (await self.contents(assembly_id)).get(component_id)
        if existing is not None and existing != exclude:
            raise InvalidInputError("the component is already in this BOM")

    async def unique_substitute(self, bom_item_id: int, part_id: int, exclude: int | None) -> None:
        for payload in await _matches(
            self.ops, self.budget, Endpoint.BOM_SUBSTITUTE_LIST, {"bom_item": bom_item_id}
        ):
            other = parse_substitute(payload)
            if (
                other.bom_item_id == bom_item_id
                and other.part_id == part_id
                and other.substitute_id != exclude
            ):
                raise InvalidInputError("the substitute is already set for this BOM item")

    async def substitute(self, bom_item_id: int, part_id: int, exclude: int | None) -> None:
        item = await get_bom_item(
            self.ops, self.budget, bom_item_id=bom_item_id, include_substitutes=False
        )
        if part_id in (item.component_id, item.assembly_id):
            raise InvalidInputError("a substitute cannot be the component or the assembly")
        await self.assembly(item.assembly_id)
        await self.component(part_id)
        await self.unique_substitute(bom_item_id, part_id, exclude)
        await self.no_cycle(item.assembly_id, part_id)


def _quantities(values: dict[str, Scalar]) -> None:
    for key in _DECIMALS:
        value = values.get(key)
        if value is None:
            continue
        number = _decimal(value)
        if (
            (key == "quantity" and number <= 0)
            or (key in ("setup_quantity", "attrition") and number < 0)
            or (key == "attrition" and number > 100)
            or (key == "rounding_multiple" and number <= 0)
        ):
            raise InvalidInputError(f"BOM {key} is out of range")


async def validate(
    change: StructureChange, before: dict[str, Scalar] | None, checks: Checks
) -> None:
    """Refuse a change whose associations, quantities or structure are invalid."""
    match change:
        case BomItemCreate():
            new = change.fields
            if new.part == new.sub_part:
                raise InvalidInputError("an assembly cannot contain itself")
            _quantities(new.model_dump(exclude_unset=True))
            await checks.assembly(new.part)
            await checks.component(new.sub_part)
            await checks.unique_component(new.part, new.sub_part, None)
            await checks.no_cycle(new.part, new.sub_part)
        case BomItemUpdate():
            changes = change.changes.model_dump(exclude_unset=True)
            current = before or {}
            assembly_id = _int(current["part"])
            _quantities(changes)
            await checks.assembly(assembly_id)
            if "sub_part" in changes:
                component_id = _int(changes["sub_part"])
                if component_id == assembly_id:
                    raise InvalidInputError("an assembly cannot contain itself")
                await checks.component(component_id)
                await checks.unique_component(assembly_id, component_id, change.object_id)
                await checks.no_cycle(assembly_id, component_id)
        case BomItemDelete():
            await checks.assembly(_int((before or {})["part"]))
        case BomSubstituteCreate():
            await checks.substitute(change.fields.bom_item, change.fields.part, None)
        case BomSubstituteUpdate():
            current = before or {}
            await checks.substitute(
                _int(current["bom_item"]), change.changes.part, change.object_id
            )
        case _:
            return


_ITEM_ATTRS: Final = {
    "part": "assembly_id",
    "sub_part": "component_id",
    "quantity": "quantity",
    "piece_count": "piece_count",
    "reference": "reference",
    "note": "note",
    "optional": "optional",
    "consumable": "consumable",
    "allow_variants": "allow_variants",
    "inherited": "inherited",
    "setup_quantity": "setup_quantity",
    "attrition": "attrition",
    "rounding_multiple": "rounding_multiple",
}


def _same(key: str, sent: object, stored: object) -> bool:
    if key in _DECIMALS:
        if sent is None or stored is None:
            return (sent in (None, "0")) and (stored is None or Decimal(str(stored)) == 0)
        return Decimal(str(sent)) == Decimal(str(stored))
    return sent == stored


async def verify(
    ops: ProtectedOperations,
    budget: OperationBudget,
    change: StructureChange,
    object_id: int | None,
    status: str,
) -> bool | None:
    """Read the object back. True if it matches what was sent (or is gone after a delete);
    None if the read-back was unavailable."""
    if object_id is None:
        return None
    is_item = change.action.startswith("bom_item_")
    try:
        found: BaseModel
        if is_item:
            found = await get_bom_item(
                ops, budget, bom_item_id=object_id, include_substitutes=False
            )
        else:
            found = parse_substitute(
                await ops.get_json(
                    Endpoint.BOM_SUBSTITUTE_DETAIL, budget=budget, object_id=object_id
                )
            )
    except NotFoundError:
        return status == "deleted"
    except InvenTreeMCPError:
        return None
    if status == "deleted":
        return False
    sent = getattr(change, "fields", None) or getattr(change, "changes", None)
    if not isinstance(sent, BaseModel):
        return None
    values = found.model_dump()
    attrs = _ITEM_ATTRS if is_item else {"part": "part_id", "bom_item": "bom_item_id"}
    return all(
        _same(key, value, values[attrs[key]])
        for key, value in sent.model_dump(exclude_unset=True).items()
    )
