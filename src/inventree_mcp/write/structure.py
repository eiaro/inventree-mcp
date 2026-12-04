"""Plan and apply explicitly allowlisted category structure changes."""

from __future__ import annotations

from decimal import Decimal
from typing import Final

from pydantic import BaseModel

from inventree_mcp.access import CompatibilityCheck
from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import MAX_OBJECT_ID, Endpoint, InvenTreeClient, JsonValue
from inventree_mcp.errors import (
    InvalidInputError,
    InvenTreeMCPError,
    NotFoundError,
    UnexpectedResponseError,
)
from inventree_mcp.inventory.decimals import format_decimal
from inventree_mcp.inventory.upstream import parse_category
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.write import (
    bom,
    builds,
    parts,
    pricing,
    purchasing,
    sales,
    service,
    sourcing,
    stock,
)
from inventree_mcp.write.audit import audit
from inventree_mcp.write.endpoints import MutationEndpoint
from inventree_mcp.write.models import Approval
from inventree_mcp.write.plans import Plan, PlanStore
from inventree_mcp.write.structure_models import (
    AssignmentCreateBody,
    BomItemPatch,
    CategoryDeleteBody,
    CategoryPatch,
    CompanyPatch,
    EmptyDeleteBody,
    EntryCreateBody,
    EntryPatch,
    ManufacturerPartDelete,
    ManufacturerPartPatch,
    PartPriceCreate,
    PartPriceUpdate,
    PriceBreakPatch,
    Scalar,
    SelectionEntryCreate,
    SelectionListPatch,
    StructureApplyResult,
    StructureChange,
    StructureOutcome,
    StructurePlanResult,
    StructureStep,
    StructureVerifyResult,
    SupplierPartPatch,
    SupplierPriceBreakUpdate,
    TemplatePatch,
)

OPERATION: Final = "manage_category_structure"
SUCCESS: Final = frozenset({"created", "updated", "deleted"})

# Only fields relevant to these operations enter the plan. Embedded upstream objects
# and derived fields such as a category's asynchronously updated pathstring are excluded.
DETAILS: Final = {
    **pricing.DETAILS,
    "part": (Endpoint.PART_DETAIL, ("name", "IPN", "revision", "active", "locked", "variant_of")),
    "category": (
        Endpoint.CATEGORY_DETAIL,
        (*CategoryPatch.model_fields, "part_count", "subcategories"),
    ),
    "template": (Endpoint.PARAMETER_TEMPLATE_DETAIL, tuple(TemplatePatch.model_fields)),
    "assignment": (
        Endpoint.CATEGORY_PARAMETER_DETAIL,
        tuple(AssignmentCreateBody.model_fields),
    ),
    "selection_list": (Endpoint.SELECTION_LIST_DETAIL, tuple(SelectionListPatch.model_fields)),
    "company": (Endpoint.COMPANY_DETAIL, tuple(CompanyPatch.model_fields)),
    "manufacturer_part": (
        Endpoint.MANUFACTURER_PART_DETAIL,
        tuple(ManufacturerPartPatch.model_fields),
    ),
    "supplier_part": (Endpoint.SUPPLIER_PART_DETAIL, tuple(SupplierPartPatch.model_fields)),
    "supplier_price_break": (
        Endpoint.SUPPLIER_PRICE_BREAK_DETAIL,
        ("part", *PriceBreakPatch.model_fields),
    ),
    "bom_item": (Endpoint.BOM_DETAIL, (*BomItemPatch.model_fields, "part")),
    "bom_substitute": (Endpoint.BOM_SUBSTITUTE_DETAIL, ("bom_item", "part")),
}


def _body(change: StructureChange, before: dict[str, Scalar] | None = None) -> BaseModel | None:
    if sales.is_sales(change):
        return sales.body(change, before)
    if purchasing.is_purchase(change):
        return purchasing.request_body(change, before)
    if stock.is_stock(change):
        return stock.request_body(change)
    if builds.is_build(change):
        return builds.request_body(change)
    if isinstance(change, PartPriceUpdate) and before is not None:
        return pricing.update_body(change, before)
    if isinstance(change, SupplierPriceBreakUpdate) and before is not None:
        return sourcing.request_body(change, before)
    if isinstance(change, SelectionEntryCreate):
        return EntryCreateBody(list=change.list_id, **change.fields.model_dump(exclude_unset=True))
    body = getattr(change, "fields", None) or getattr(change, "changes", None)
    if isinstance(body, BaseModel):
        return body
    if change.action == "category_delete":
        return CategoryDeleteBody()
    return EmptyDeleteBody()


def _fields(payload: dict[str, JsonValue], keys: tuple[str, ...]) -> dict[str, Scalar]:
    result: dict[str, Scalar] = {}
    for key in keys:
        if key not in payload:
            raise UnexpectedResponseError("InvenTree omitted a structure field")
        value = payload[key]
        if isinstance(value, Decimal) and value.is_finite():
            value = format_decimal(value)  # BOM quantities
        if value is not None and not isinstance(value, (str, int, bool)):
            raise UnexpectedResponseError("InvenTree returned an invalid structure field")
        result[key] = value
    return result


async def _snapshot(
    ops: ProtectedOperations,
    budget: OperationBudget,
    change: StructureChange,
) -> dict[str, Scalar] | None:
    if sales.is_sales(change):
        return await sales.snapshot(ops, budget, change)
    if purchasing.is_purchase(change):
        return await purchasing.snapshot(ops, budget, change)
    if stock.is_stock(change):
        return await stock.snapshot(ops, budget, change)
    if builds.is_build(change):
        return await builds.snapshot(ops, budget, change)
    object_id: int | None = getattr(change, "object_id", None)
    if object_id is None:
        return None

    if hasattr(change, "list_id"):
        response = await ops.get_json(
            Endpoint.SELECTION_LIST_DETAIL, budget=budget, object_id=change.list_id
        )
        if not isinstance(response, dict) or _identifier(response.get("pk")) != change.list_id:
            raise UnexpectedResponseError("InvenTree returned a different selection list")
        choices = response.get("choices")
        count = response.get("entry_count")
        if not isinstance(choices, list) or type(count) is not int or len(choices) != count:
            raise UnexpectedResponseError("InvenTree did not return all selection entries")
        matches = [
            entry
            for entry in choices
            if isinstance(entry, dict) and _identifier(entry.get("id")) == object_id
        ]
        if not matches:
            raise NotFoundError("the selection entry was not found in the specified list")
        if len(matches) != 1 or _identifier(matches[0].get("list")) != change.list_id:
            raise UnexpectedResponseError("InvenTree returned an invalid selection entry owner")
        return {
            **_fields(matches[0], tuple(EntryPatch.model_fields)),
            **_fields(response, ("name", "locked")),
        }

    kind = change.action.rsplit("_", 1)[0]
    endpoint, keys = DETAILS[kind]
    params = {"path_detail": True} if endpoint is Endpoint.CATEGORY_DETAIL else None
    response = await ops.get_json(endpoint, params, budget=budget, object_id=object_id)
    if not isinstance(response, dict) or _identifier(response.get("pk")) != object_id:
        raise UnexpectedResponseError("InvenTree returned a different structure object")
    if change.action.startswith(pricing.PREFIXES):
        return pricing.snapshot(response)
    snapshot = _fields(response, keys)
    if change.action == "part_delete":
        if snapshot["active"] is True:
            raise InvalidInputError("deactivate the part before planning permanent deletion")
        if snapshot["active"] is not False:
            raise UnexpectedResponseError("InvenTree returned an invalid part active flag")
        snapshot.update(await parts.deletion_dependencies(ops, budget, object_id))
    if change.action == "company_delete":
        if snapshot["active"] is True:
            raise InvalidInputError("deactivate the company before planning permanent deletion")
        if snapshot["active"] is not False:
            raise UnexpectedResponseError("InvenTree returned an invalid company active flag")
        snapshot.update(await sourcing.company_dependencies(ops, budget, object_id, snapshot))
    if kind in ("company", "manufacturer_part", "supplier_part"):
        for field in ("description", "link"):
            if snapshot.get(field) is None:
                snapshot[field] = ""
    if endpoint is Endpoint.CATEGORY_DETAIL:
        path = parse_category(response).path
        if len({entry.category_id for entry in path}) != len(path):
            raise UnexpectedResponseError("InvenTree returned a repeated category ancestor")
        snapshot["ancestor_ids"] = "/".join(str(entry.category_id) for entry in path[:-1])
    if isinstance(change, ManufacturerPartDelete):
        snapshot["supplier_parts"] = await sourcing.dependents(ops, budget, change)
    return snapshot


def _identifier(value: JsonValue) -> int | None:
    return value if type(value) is int and 1 <= value <= MAX_OBJECT_ID else None


#: Steps read back from their detail endpoint (``DETAILS``) after the mutation.
VERIFIED_DETAILS: Final = (
    "category_",
    "template_",
    "assignment_",
    "part_delete",
    *pricing.PREFIXES,
)


def verifies_detail(change: StructureChange) -> bool:
    return change.action.startswith(VERIFIED_DETAILS)


async def _verify_detail(
    ops: ProtectedOperations,
    budget: OperationBudget,
    change: StructureChange,
    object_id: int | None,
    status: str,
    before: dict[str, Scalar] | None,
) -> bool | None:
    """Read the object back once. True if it holds what was sent (or is gone
    after a delete), False if not, None if the read-back was inconclusive."""
    if object_id is None:
        return None
    endpoint, _ = DETAILS[change.action.rsplit("_", 1)[0]]
    try:
        response = await ops.get_json(endpoint, budget=budget, object_id=object_id)
    except NotFoundError:
        return status == "deleted"  # deletion is verified only by confirmed absence
    except InvenTreeMCPError:
        return None
    if not isinstance(response, dict) or _identifier(response.get("pk")) != object_id:
        return None
    if status == "deleted":
        return False
    if change.action.startswith(pricing.PREFIXES):
        sent_price = _body(change, before)
        if sent_price is None:
            return None
        return pricing.matches(
            response, {**(before or {}), **sent_price.model_dump(exclude_unset=True)}
        )
    sent = getattr(change, "fields", None) or getattr(change, "changes", None)
    if not isinstance(sent, BaseModel):
        return None
    expected = sent.model_dump(exclude_unset=True)
    if any(key not in response for key in expected):
        return None
    return all(response[key] == value for key, value in expected.items())


def _endpoint(change: StructureChange) -> MutationEndpoint:
    return MutationEndpoint[change.action.upper()]


def has_deletions(steps: tuple[StructureStep, ...]) -> bool:
    return any(
        _endpoint(step.change).value.method == "DELETE"
        or step.change.action == "sales_order_cancel"
        or builds.destructive(step.change)
        for step in steps
    )


def structure_steps(plan: Plan) -> tuple[StructureStep, ...]:
    steps = tuple(step for step in plan.steps if isinstance(step, StructureStep))
    if plan.operation != OPERATION or len(steps) != len(plan.steps):
        raise InvalidInputError("use apply_write_plan for a part or parameter value plan")
    return steps


async def plan_structure_changes(
    ops: ProtectedOperations,
    budget: OperationBudget,
    store: PlanStore,
    changes: list[StructureChange],
) -> StructurePlanResult:
    targets: set[tuple[str, int | None, int]] = set()
    for change in changes:
        if hasattr(change, "object_id"):
            spec = _endpoint(change).value
            path = spec.path
            if stock.is_stock(change) and not change.action.startswith("stock_location_"):
                path = "/api/stock/{id}/"
            identifier = change.object_id
            if purchasing.is_purchase(change):
                if change.action == "purchase_order_receive":
                    path, identifier = "/api/order/po-line/{id}/", change.line_id
                elif change.action.startswith("purchase_order_"):
                    path = "/api/order/po/{id}/"
            if builds.is_build(change):
                path = "/api/build/{id}/"  # one action per build order in a plan
            target = (path, getattr(change, "list_id", None), identifier)
            if target in targets:
                raise InvalidInputError("each existing object may appear only once in a plan")
            targets.add(target)
    if sum(sourcing.is_sourcing(change) for change in changes) > sourcing.MAX_SOURCING_STEPS:
        raise InvalidInputError(
            f"a plan may contain at most {sourcing.MAX_SOURCING_STEPS} company or sourcing changes"
        )
    if sum(change.action == "company_delete" for change in changes) > sourcing.MAX_COMPANY_DELETES:
        raise InvalidInputError(
            f"a plan may contain at most {sourcing.MAX_COMPANY_DELETES} company deletions"
        )
    if sum(stock.is_stock(change) for change in changes) > stock.MAX_STOCK_STEPS:
        raise InvalidInputError(f"a plan may contain at most {stock.MAX_STOCK_STEPS} stock changes")
    if sum(bom.is_bom(change) for change in changes) > bom.MAX_BOM_STEPS:
        raise InvalidInputError(f"a plan may contain at most {bom.MAX_BOM_STEPS} BOM changes")
    if sum(purchasing.is_purchase(change) for change in changes) > purchasing.MAX_PURCHASE_STEPS:
        raise InvalidInputError("a plan may contain at most four purchasing changes")
    if sum(builds.is_build(change) for change in changes) > builds.MAX_BUILD_STEPS:
        raise InvalidInputError(
            f"a plan may contain at most {builds.MAX_BUILD_STEPS} build order changes"
        )
    checks = sourcing.Checks(ops, budget)
    bom_checks = bom.Checks(ops, budget)
    built = []
    for index, change in enumerate(changes):
        before = await _snapshot(ops, budget, change)
        if isinstance(change, (PartPriceCreate, PartPriceUpdate)):
            await pricing.validate(ops, budget, change, before)
        if sourcing.is_sourcing(change):
            await sourcing.validate(ops, budget, change, before, checks)
        if bom.is_bom(change):
            await bom.validate(change, before, bom_checks)
        dependencies = None
        if change.action == "bom_item_delete":
            dependencies = await bom.build_dependencies(ops, budget, change.object_id)
        elif change.action == "stock_location_delete":
            dependencies = await builds.location_dependencies(ops, budget, change.object_id)
        built.append(
            StructureStep(
                index=index, change=change, before=before, build_dependencies=dependencies
            )
        )
    steps = tuple(built)
    plan = store.create(OPERATION, steps)
    audit(
        "plan_created",
        operation=OPERATION,
        plan_id=plan.plan_id,
        digest=plan.digest,
        steps=len(steps),
    )
    return StructurePlanResult(
        plan_id=plan.plan_id,
        digest=plan.digest,
        operation=OPERATION,
        expires_in_seconds=int(store.ttl_seconds),
        summary=plan.summary,
        steps=list(steps),
        requires_delete_approval=has_deletions(steps),
    )


async def _apply_step(
    ops: ProtectedOperations,
    budget: OperationBudget,
    client: InvenTreeClient,
    compatibility: CompatibilityCheck,
    step: StructureStep,
    expected: dict[str, Scalar] | None,
) -> StructureOutcome:
    change = step.change
    endpoint = _endpoint(change)
    object_id: int | None = getattr(change, "object_id", None)
    list_id: int | None = getattr(change, "list_id", None)
    try:
        before = await _snapshot(ops, budget, change)
        if before != expected:
            return StructureOutcome(
                index=step.index,
                action=change.action,
                status="conflict",
                object_id=object_id,
                list_id=list_id,
            )
        if isinstance(change, (PartPriceCreate, PartPriceUpdate)):
            await pricing.validate(ops, budget, change, before)
        await compatibility.require_verified(budget=budget)
    except (NotFoundError, InvalidInputError):
        return StructureOutcome(
            index=step.index,
            action=change.action,
            status="conflict",
            object_id=object_id,
            list_id=list_id,
        )
    except InvenTreeMCPError:
        return StructureOutcome(
            index=step.index,
            action=change.action,
            status="not_sent",
            object_id=object_id,
            list_id=list_id,
        )

    try:
        outcome = await client.mutate(
            endpoint,
            _body(change, before),
            budget=budget,
            object_id=object_id if "{id}" in endpoint.value.path else None,
            list_id=list_id,
        )
    except InvenTreeMCPError:
        return StructureOutcome(
            index=step.index,
            action=change.action,
            status="not_sent",
            object_id=object_id,
            list_id=list_id,
        )
    if (
        outcome.status == "created"
        and outcome.body is not None
        and change.action != "build_output_create"  # its object is the build, not the output
    ):
        key = "id" if change.action == "selection_entry_create" else "pk"
        object_id = _identifier(outcome.body.get(key))
    verified = None
    if outcome.status in SUCCESS and sourcing.is_sourcing(change):
        verified = await sourcing.verify(ops, budget, change, object_id, outcome.status)
    elif outcome.status in SUCCESS and bom.is_bom(change):
        verified = await bom.verify(ops, budget, change, object_id, outcome.status)
    elif outcome.status in SUCCESS and verifies_detail(change):
        verified = await _verify_detail(ops, budget, change, object_id, outcome.status, before)
    result = StructureOutcome(
        index=step.index,
        action=change.action,
        status=outcome.status,
        list_id=list_id,
        object_id=object_id,
        rejected_fields=list(outcome.rejected_fields),
        http_status=outcome.http_status,
        error_details=list(outcome.error_details),
        verified=verified,
    )
    if sales.is_sales(change) and outcome.status in SUCCESS:
        await sales.verify(ops, budget, change, before, result, outcome.body)
    if stock.is_stock(change) and outcome.status in SUCCESS:
        await stock.verify(ops, budget, change, before, result)
    if purchasing.is_purchase(change) and outcome.status in SUCCESS and before is not None:
        await purchasing.verify(ops, budget, change, before, outcome, result)
    if builds.is_build(change) and outcome.status in SUCCESS:
        await builds.verify(ops, budget, change, before, result, outcome.body)
    return result


async def apply_structure_plan(
    ops: ProtectedOperations,
    budget: OperationBudget,
    store: PlanStore,
    client: InvenTreeClient,
    compatibility: CompatibilityCheck,
    *,
    plan_id: str,
    digest: str,
    approval: Approval,
    confirm_deletions: bool,
) -> StructureApplyResult:
    steps = structure_steps(store.peek(plan_id, digest))
    if has_deletions(steps) and confirm_deletions is not True:
        raise InvalidInputError(
            "this plan deletes InvenTree objects; after the user explicitly approves the "
            "deletions, apply again with confirm_deletions=true"
        )
    store.consume(plan_id, digest)
    audit("apply_started", operation=OPERATION, plan_id=plan_id, digest=digest, approval=approval)
    outcomes = []
    stopped = False
    deleted_by_ancestor: dict[str, int] = {}
    deleted_categories: set[str] = set()
    supplier_part_delta: dict[int, int] = {}
    created_shipments: dict[int, list[int]] = {}
    created_lines: dict[int, list[int]] = {}
    for step in steps:
        change = step.change
        spec = _endpoint(change).value
        if stopped:
            outcomes.append(
                StructureOutcome(
                    index=step.index,
                    action=change.action,
                    list_id=getattr(change, "list_id", None),
                    status="not_attempted",
                    object_id=getattr(change, "object_id", None),
                )
            )
            continue
        expected = step.before
        if change.action in ("sales_line_create", "sales_shipment_create") and expected is not None:
            order = change.fields.order
            expected = sales.with_created_records(
                expected, created_lines.get(order, []), created_shipments.get(order, [])
            )
        if change.action == "manufacturer_part_delete" and expected is not None:
            count = expected.get("supplier_parts")
            delta = supplier_part_delta.get(change.object_id, 0)
            if type(count) is int and delta:
                expected = {**expected, "supplier_parts": count + delta}
        if change.action in ("category_update", "category_delete") and expected is not None:
            removed = deleted_by_ancestor.get(str(change.object_id), 0)
            count = expected.get("subcategories")
            if removed and type(count) is int:
                expected = {**expected, "subcategories": count - removed}
            path = expected["ancestor_ids"]
            if isinstance(path, str) and path:
                ancestors = path.split("/")
                remaining = [
                    ancestor for ancestor in ancestors if ancestor not in deleted_categories
                ]
                if remaining != ancestors:
                    expected = {
                        **expected,
                        "ancestor_ids": "/".join(remaining),
                        "parent": int(remaining[-1]) if remaining else None,
                    }
        result = await _apply_step(ops, budget, client, compatibility, step, expected)
        if result.status in SUCCESS and result.verified is True:
            if change.action == "sales_shipment_create" and result.object_id is not None:
                created_shipments.setdefault(change.fields.order, []).append(result.object_id)
            if change.action == "sales_line_create" and result.object_id is not None:
                created_lines.setdefault(change.fields.order, []).append(result.object_id)
            if change.action in ("supplier_part_update", "supplier_part_delete"):
                old = step.before.get("manufacturer_part") if step.before else None
                if type(old) is int:
                    supplier_part_delta[old] = supplier_part_delta.get(old, 0) - 1
            new: Scalar
            if change.action == "supplier_part_create":
                new = change.fields.manufacturer_part
            elif change.action == "supplier_part_update":
                if "manufacturer_part" in change.changes.model_fields_set:
                    new = change.changes.manufacturer_part
                else:
                    new = step.before.get("manufacturer_part") if step.before else None
            else:
                new = None
            if type(new) is int:
                supplier_part_delta[new] = supplier_part_delta.get(new, 0) + 1
        # With both cascade flags false, an empty subtree loses just the deleted node.
        # Child categories move to its parent. Predict only these verified effects.
        if (
            change.action == "category_delete"
            and result.status == "deleted"
            and expected is not None
            and expected["part_count"] == 0
        ):
            deleted_categories.add(str(change.object_id))
            checked_path = expected["ancestor_ids"]
            if isinstance(checked_path, str) and checked_path:
                for ancestor in checked_path.split("/"):
                    deleted_by_ancestor[ancestor] = deleted_by_ancestor.get(ancestor, 0) + 1
        outcomes.append(result)
        stopped = result.status not in SUCCESS or (
            (
                stock.is_stock(change)
                or purchasing.is_purchase(change)
                or sales.is_sales(change)
                or builds.is_build(change)
                or change.action.startswith(pricing.PREFIXES)
                or change.action in ("part_delete", "company_delete")
            )
            and result.verified is not True
        )
        audit(
            "step",
            operation=OPERATION,
            plan_id=plan_id,
            step=step.index,
            endpoint=f"{spec.method} {spec.path}",
            object_id=result.object_id,
            list_id=getattr(change, "list_id", None),
            fields=sorted(
                body.model_dump(exclude_unset=spec.method != "DELETE")
                if (body := _body(change)) is not None
                else ()
            ),
            outcome=result.status,
            http_status=result.http_status,
        )
    # Company and sourcing steps must also have been read back and matched.
    incomplete = stopped or any(
        (
            sourcing.is_sourcing(step.change)
            or bom.is_bom(step.change)
            or builds.is_build(step.change)
            or verifies_detail(step.change)
        )
        and outcome.verified is not True
        for step, outcome in zip(steps, outcomes, strict=True)
    )
    pending = tuple(
        (step, outcome)
        for step, outcome in zip(steps, outcomes, strict=True)
        if outcome.verification_pending
    )
    if pending:
        store.remember_pending(plan_id, digest, pending)
    audit(
        "apply_finished",
        operation=OPERATION,
        plan_id=plan_id,
        outcome="pending" if pending else "incomplete" if incomplete else "completed",
    )
    return StructureApplyResult(
        plan_id=plan_id, digest=digest, approval=approval, completed=not incomplete, steps=outcomes
    )


async def verify_pending_outcome(
    ops: ProtectedOperations,
    budget: OperationBudget,
    store: PlanStore,
    *,
    plan_id: str,
    digest: str,
) -> StructureVerifyResult:
    """Read pending steps back once. Read-only: no mutation is ever repeated."""
    entry = store.pending(plan_id, digest)
    outcomes = []
    for step, previous in entry.steps:
        result = previous.model_copy(update={"verified": None, "verification_pending": False})
        if sales.is_sales(step.change):
            await sales.verify(ops, budget, step.change, step.before, result)
        elif builds.is_build(step.change):
            await builds.verify(ops, budget, step.change, step.before, result, None, rechecks=0)
        else:
            raise UnexpectedResponseError("write step does not support pending verification")
        outcomes.append(result)
    for index, part_id in entry.parts:  # created parts awaiting a generated IPN
        outcomes.append(await service.verify_part_ipn(ops, budget, index, part_id))
    if all(o.verified is not None and not o.verification_pending for o in outcomes):
        store.resolve_pending(plan_id)  # final: verified or a genuine mismatch
    all_verified = all(o.verified is True and not o.verification_pending for o in outcomes)
    audit(
        "outcome_verified",
        operation=OPERATION,
        plan_id=plan_id,
        outcome="verified"
        if all_verified
        else "pending"
        if any(outcome.verification_pending for outcome in outcomes)
        else "unverified",
    )
    return StructureVerifyResult(
        plan_id=plan_id, digest=digest, all_verified=all_verified, steps=outcomes
    )
