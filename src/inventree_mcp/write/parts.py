"""Part creation and maintenance plans.

``plan_create_part`` and ``plan_update_parts`` validate against the read side and store a
plan; nothing is changed. Updates send only the fields that differ, and record the current
values so that ``apply_write_plan`` can refuse to overwrite a part that changed after
planning (read-compare-patch). Creation reports possible duplicates found with the existing
part search; InvenTree itself enforces uniqueness and every other data constraint.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint, QueryValue
from inventree_mcp.errors import BudgetExhaustedError, InvalidInputError, InvenTreeMCPError
from inventree_mcp.inventory.bom import _window
from inventree_mcp.inventory.part_service import fetch_part, search_parts
from inventree_mcp.inventory.service import _fetch_category
from inventree_mcp.inventory.upstream_parts import UpstreamPart
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.write.audit import audit
from inventree_mcp.write.endpoints import MutationEndpoint
from inventree_mcp.write.models import (
    DuplicateCandidate,
    FieldValue,
    PartFields,
    PartUpdateInput,
    PlannedStep,
    WritePlanResult,
)
from inventree_mcp.write.plans import Plan, PlanStore

__all__ = [
    "CREATE_PART",
    "UPDATE_PART",
    "fields_to_changes",
    "part_matches",
    "part_values",
    "plan_create_part",
    "plan_update_parts",
]

CREATE_PART: Final = "create_part"
UPDATE_PART: Final = "update_parts"
CREATE_LABEL: Final = (
    f"{MutationEndpoint.PART_CREATE.value.method} {MutationEndpoint.PART_CREATE.value.path}"
)
UPDATE_LABEL: Final = (
    f"{MutationEndpoint.PART_UPDATE.value.method} {MutationEndpoint.PART_UPDATE.value.path}"
)
#: Public input name -> InvenTree field name.
_RENAMED: Final = {"ipn": "IPN", "category_id": "category"}
_FLAGS: Final = (
    "active",
    "assembly",
    "component",
    "purchaseable",
    "salable",
    "trackable",
    "testable",
    "virtual",
    "is_template",
)
DUPLICATE_LIMIT: Final = 10

_DELETE_DEPENDENCY_FILTERS: Final = {
    "bom_lines": (Endpoint.BOM_LIST, "part"),
    "where_used_bom_lines": (Endpoint.BOM_LIST, "uses"),
    "bom_substitutes": (Endpoint.BOM_SUBSTITUTE_LIST, "part"),
    "child_variants": (Endpoint.PART_LIST, "variant_of"),
    "manufacturer_parts": (Endpoint.MANUFACTURER_PART_LIST, "part"),
    "supplier_parts": (Endpoint.SUPPLIER_PART_LIST, "part"),
    "purchase_order_lines": (Endpoint.PURCHASE_LINE_LIST, "base_part"),
    "sales_order_lines": (Endpoint.SALES_LINE_LIST, "part"),
    "build_orders": (Endpoint.BUILD_LIST, "part"),
}


async def deletion_dependencies(
    ops: ProtectedOperations, budget: OperationBudget, part_id: int
) -> dict[str, int | None]:
    """Report native filtered counts from a bounded first page per dependency."""
    counts = await count_dependencies(ops, budget, _DELETE_DEPENDENCY_FILTERS, part_id)
    direct = await dependency_count(
        ops, budget, Endpoint.STOCK_LIST, {"part": part_id, "include_variants": False}
    )
    retained = None
    if counts["child_variants"] == 0:
        retained = 0
    elif direct is not None:
        family = await dependency_count(
            ops, budget, Endpoint.STOCK_LIST, {"part": part_id, "include_variants": True}
        )
        if family is not None and family >= direct:
            retained = family - direct
    return {**counts, "stock_items": direct, "retained_variant_stock_items": retained}


async def dependency_count(
    ops: ProtectedOperations,
    budget: OperationBudget,
    endpoint: Endpoint,
    filters: dict[str, QueryValue],
) -> int | None:
    try:
        _, retrieval = await _window(ops, budget, endpoint, filters, limit=1, offset=0)
    except BudgetExhaustedError:
        raise
    except InvenTreeMCPError:
        return None
    return None if retrieval.consistency_warnings else retrieval.total_reported


async def count_dependencies(
    ops: ProtectedOperations,
    budget: OperationBudget,
    filters: Mapping[str, tuple[Endpoint, str]],
    object_id: int,
) -> dict[str, int | None]:
    """InvenTree's reported count per native filter; None when the count is unavailable."""
    counts: dict[str, int | None] = {}
    for name, (endpoint, key) in filters.items():
        counts[name] = await dependency_count(ops, budget, endpoint, {key: object_id})
    return counts


def fields_to_changes(fields: PartFields) -> dict[str, FieldValue]:
    """The fields the caller set, by InvenTree name. Category and parent template may be null."""
    changes: dict[str, FieldValue] = {}
    for key in sorted(fields.model_fields_set):
        value = getattr(fields, key)
        if value is None and key not in {"category_id", "variant_of"}:
            raise InvalidInputError(f"{key} cannot be null; use an empty string to clear text")
        changes[_RENAMED.get(key, key)] = value
    return changes


def part_values(part: UpstreamPart) -> dict[str, FieldValue]:
    """The writable fields of a part as InvenTree reports them (empty text is ``""``)."""
    values: dict[str, FieldValue] = {
        "name": part.name,
        "description": part.description,
        "IPN": part.ipn or "",
        "revision": part.revision or "",
        "keywords": part.keywords or "",
        "units": part.units or "",
        "category": part.category_id,
        "variant_of": part.variant_of,
    }
    values.update({flag: part.flags[flag] for flag in _FLAGS})
    return values


def part_matches(part: UpstreamPart, expected: dict[str, FieldValue]) -> bool:
    current = part_values(part)
    return all(current.get(key) == value for key, value in expected.items())


async def variant_context(
    ops: ProtectedOperations,
    budget: OperationBudget,
    changes: dict[str, FieldValue],
    *,
    part_id: int | None,
    preceding: Mapping[int, dict[str, FieldValue]] | None = None,
) -> tuple[tuple[int, int | None, bool], ...] | None:
    if "variant_of" not in changes and "is_template" not in changes:
        return None
    if part_id is not None and changes.get("is_template") is False:
        _, retrieval = await _window(
            ops,
            budget,
            Endpoint.PART_LIST,
            {"variant_of": part_id},
            limit=1,
            offset=0,
        )
        if retrieval.total_reported != 0 or not retrieval.complete:
            raise InvalidInputError("detach child variants before removing the template flag")
    parent_id = changes.get("variant_of")
    seen = {part_id}
    chain: list[tuple[int, int | None, bool]] = []
    while type(parent_id) is int:
        if parent_id in seen:
            raise InvalidInputError("a variant relationship cannot create a cycle")
        seen.add(parent_id)
        parent = await fetch_part(ops, budget, parent_id)
        earlier = (preceding or {}).get(parent_id, {})
        template = earlier.get("is_template", parent.flags["is_template"])
        if template is not True:
            raise InvalidInputError("select a parent part marked is_template=true")
        ancestor = earlier.get("variant_of", parent.variant_of)
        next_id = ancestor if type(ancestor) is int else None
        chain.append((parent_id, next_id, template))
        parent_id = next_id
    return tuple(chain)


async def _check_category(
    ops: ProtectedOperations, budget: OperationBudget, changes: dict[str, FieldValue]
) -> None:
    category = changes.get("category")
    if isinstance(category, int) and not isinstance(category, bool):
        await _fetch_category(ops, budget, category)  # unknown category -> not found


async def _duplicates(
    ops: ProtectedOperations, budget: OperationBudget, *, name: str, ipn: str | None
) -> list[DuplicateCandidate]:
    found: dict[int, DuplicateCandidate] = {}
    searches = [("name", {"search": name, "ipn": None})]
    if ipn:
        searches.insert(0, ("ipn", {"search": None, "ipn": ipn}))
    for match, query in searches:
        result = await search_parts(
            ops,
            budget,
            search=query["search"],
            ipn=query["ipn"],
            category_id=None,
            include_subcategories=False,
            active=None,
            parameter_filters=(),
            limit=DUPLICATE_LIMIT,
            offset=0,
        )
        for part in result.parts:
            found.setdefault(
                part.part_id,
                DuplicateCandidate(
                    part_id=part.part_id,
                    name=part.name,
                    ipn=part.ipn,
                    revision=part.revision,
                    active=part.flags.active,
                    match="ipn" if match == "ipn" else "name",
                ),
            )
    return list(found.values())[:DUPLICATE_LIMIT]


def _result(
    store: PlanStore,
    plan: Plan,
    *,
    notes: list[str],
    duplicates: list[DuplicateCandidate],
) -> WritePlanResult:
    steps = [step for step in plan.steps if isinstance(step, PlannedStep)]
    if len(steps) != len(plan.steps):
        raise InvalidInputError("the part plan contains an invalid step")
    audit(
        "plan_created",
        operation=plan.operation,
        plan_id=plan.plan_id,
        digest=plan.digest,
        steps=len(plan.steps),
    )
    summary = plan.summary
    if duplicates:
        summary += f"\n{len(duplicates)} possible duplicate(s) exist; review them first."
    return WritePlanResult(
        plan_id=plan.plan_id,
        digest=plan.digest,
        operation=plan.operation,
        expires_in_seconds=int(store.ttl_seconds),
        summary=summary,
        steps=steps,
        notes=notes,
        duplicate_candidates=duplicates,
    )


async def plan_create_part(
    ops: ProtectedOperations, budget: OperationBudget, store: PlanStore, *, part: PartFields
) -> WritePlanResult:
    changes = fields_to_changes(part)
    name = changes.get("name")
    if not isinstance(name, str):
        raise InvalidInputError("a new part needs a name")
    await _check_category(ops, budget, changes)
    context = await variant_context(ops, budget, changes, part_id=None)
    ipn = changes.get("IPN")
    duplicates = await _duplicates(
        ops, budget, name=name, ipn=ipn if isinstance(ipn, str) else None
    )
    step = PlannedStep(
        index=0,
        action="create_part",
        endpoint=CREATE_LABEL,
        changes=changes,
        precondition="none",
        variant_context=context,
    )
    plan = store.create(CREATE_PART, (step,))
    return _result(store, plan, notes=[], duplicates=duplicates)


async def plan_update_parts(
    ops: ProtectedOperations,
    budget: OperationBudget,
    store: PlanStore,
    *,
    updates: list[PartUpdateInput],
) -> WritePlanResult:
    ids = [u.part_id for u in updates]
    if len(set(ids)) != len(ids):
        raise InvalidInputError("each part may appear only once in a plan")
    steps: list[PlannedStep] = []
    notes: list[str] = []
    preceding: dict[int, dict[str, FieldValue]] = {}
    for update in updates:
        wanted = fields_to_changes(update.fields)
        if not wanted:
            raise InvalidInputError(f"part {update.part_id}: no fields to change were given")
        await _check_category(ops, budget, wanted)
        current = part_values(await fetch_part(ops, budget, update.part_id))
        changes = {k: v for k, v in wanted.items() if current[k] != v}
        if not changes:
            notes.append(f"part {update.part_id}: already has these values; skipped")
            continue
        context = await variant_context(
            ops, budget, changes, part_id=update.part_id, preceding=preceding
        )
        preceding[update.part_id] = changes
        steps.append(
            PlannedStep(
                index=len(steps),
                action="update_part",
                endpoint=UPDATE_LABEL,
                part_id=update.part_id,
                changes=changes,
                previous={k: current[k] for k in changes},
                precondition="unchanged",
                variant_context=context,
            )
        )
    if not steps:
        raise InvalidInputError("nothing to change: every part already has these values")
    plan = store.create(UPDATE_PART, tuple(steps))
    return _result(store, plan, notes=notes, duplicates=[])
