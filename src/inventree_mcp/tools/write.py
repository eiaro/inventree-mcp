"""Write tools. Registered only when write mode is enabled (any transport).

The ``plan_*`` tools validate and store a plan (they change nothing). Plans and pending
verifications belong to the calling client: remote clients are isolated by their
authenticated principal.
``apply_write_plan`` applies exactly that plan once, after client-side confirmation where
the client supports it (MCP elicitation); otherwise approval rests on the client's own
tool-call approval, and the result says so. A digest is a binding, not proof of consent.
"""

from __future__ import annotations

from typing import Annotated, Any, Final

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import principal_components
from mcp.server.elicitation import AcceptedElicitation, ElicitationResult
from mcp.server.mcpserver import Context, Elicit, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools.base import Tool
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from inventree_mcp.errors import InvalidInputError
from inventree_mcp.server import AppContext
from inventree_mcp.tools.common import run_operation, strict_tool
from inventree_mcp.write import parts, service, structure
from inventree_mcp.write.audit import audit
from inventree_mcp.write.models import (
    ApplyResult,
    Approval,
    ParameterChangeInput,
    ParameterValueInput,
    PartFields,
    PartUpdateInput,
    StepOutcome,
    WritePlanResult,
)
from inventree_mcp.write.plans import PlanError, PlanStore
from inventree_mcp.write.structure_models import (
    StructureApplyResult,
    StructureChange,
    StructurePlanResult,
    StructureVerifyResult,
)

__all__ = ["write_tools"]

PartId = Annotated[int, Field(gt=0, le=2_147_483_647, description="InvenTree part id.")]
Values = Annotated[
    list[ParameterValueInput],
    Field(min_length=1, max_length=10, description="1-10 values, each template at most once."),
]
Changes = Annotated[
    list[ParameterChangeInput],
    Field(min_length=1, max_length=8, description="1-8 changes on at most 4 parts."),
]
Updates = Annotated[
    list[PartUpdateInput],
    Field(min_length=1, max_length=8, description="1-8 parts, each at most once."),
]
PlanId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{16}$", description="From the plan tool.")]
Digest = Annotated[
    str, Field(pattern=r"^sha256:[0-9a-f]{64}$", description="From the plan tool, unchanged.")
]

PLAN_DESCRIPTION: Final = (
    "Plan creating parameter values on an existing part (WRITE workflow, step 1 of 2). "
    "Validates every value against InvenTree (part active and not locked; template enabled "
    "and applicable to parts; parameter not yet set; choices, checkbox and selection-list "
    "values) and returns a plan with a summary, a plan_id and a digest. It changes NOTHING. "
    "Show the summary to the user and obtain their approval before calling apply_write_plan. "
    "Plans expire after 10 minutes and can be applied once. Updating existing values is "
    "not supported."
)
CHANGES_DESCRIPTION: Final = (
    "Plan setting and removing part parameter values, across one or more parts (WRITE "
    "workflow, step 1 of 2). Each change is 'set' (creates the value if missing, otherwise "
    "updates it; values equal to the current one are skipped) or 'remove' (deletes the "
    "existing value: destructive). Validates parts (active, not locked), templates and "
    "values like plan_part_parameter_values and records current values so apply refuses "
    "to overwrite a value that changed meanwhile. It changes NOTHING. Show the summary, "
    "including every REMOVE, to the user and obtain approval before apply_write_plan."
)
CREATE_PART_DESCRIPTION: Final = (
    "Plan creating a part (WRITE workflow, step 1 of 2). 'name' is required; other fields "
    "are optional: description, ipn, revision, keywords, units, category_id and the flags "
    "active, assembly, component, purchaseable, salable, trackable, testable, virtual, "
    "is_template, and variant_of (parent template ID). The result lists duplicate_candidates "
    "found by name and IPN: show them "
    "to the user. InvenTree enforces uniqueness and all other constraints when the plan is "
    "applied. It changes NOTHING. Obtain user approval before apply_write_plan."
)
UPDATE_PARTS_DESCRIPTION: Final = (
    "Plan changing existing parts (WRITE workflow, step 1 of 2): names, descriptions, "
    "IPNs, revisions, keywords, units, category (category_id moves the part), flags, and "
    "active (activate or deactivate). Only fields that differ are sent, and apply refuses "
    "a part that changed after planning. Omitted fields stay unchanged. It changes "
    "NOTHING. Obtain user approval before apply_write_plan."
)
APPLY_DESCRIPTION: Final = (
    "Apply a previously created write plan exactly once (WRITE workflow, step 2 of 2). "
    "Works for part, parameter-value, structure and stock plans. Only call this after the user "
    "approved the plan's summary; structure deletions also require confirm_deletions=true. "
    "The server asks the user for confirmation itself when the client supports it. "
    "Steps run in order and stop at "
    "the first one that did not succeed. Part, value, sourcing and stock changes are read back. "
    "A step with status created, updated or deleted stays applied if verification fails. "
    "A step with status 'unknown' may or may not have been applied: check with "
    "the relevant read tool or InvenTree, never retry blindly."
)


class Confirm(BaseModel):
    confirm: bool = Field(description="Apply exactly these changes to InvenTree?")


def _write(ctx: Context[AppContext, Any]) -> tuple[AppContext, PlanStore]:
    app = ctx.request_context.lifespan_context
    if app.plans is None:  # explicit check, never assert
        raise ToolError("[configuration] write mode is not enabled")
    # Remote callers are isolated by authenticated principal; local stdio has no token.
    token = get_access_token()
    principal = principal_components(token) if token is not None else None
    try:
        return app, app.plans.for_client(principal)
    except PlanError as exc:
        raise ToolError(f"[invalid_input] {exc}") from None


async def plan_part_parameter_values(
    ctx: Context[AppContext, Any], part_id: PartId, values: Values
) -> WritePlanResult:
    app, plans = _write(ctx)
    return await run_operation(
        app,
        "plan_part_parameter_values",
        lambda budget: service.plan_part_parameter_values(
            app.operations, budget, plans, part_id=part_id, values=values
        ),
    )


async def plan_parameter_changes(
    ctx: Context[AppContext, Any], changes: Changes
) -> WritePlanResult:
    app, plans = _write(ctx)
    return await run_operation(
        app,
        "plan_parameter_changes",
        lambda budget: service.plan_parameter_changes(
            app.operations, budget, plans, changes=changes
        ),
    )


async def plan_create_part(ctx: Context[AppContext, Any], part: PartFields) -> WritePlanResult:
    app, plans = _write(ctx)
    return await run_operation(
        app,
        "plan_create_part",
        lambda budget: parts.plan_create_part(app.operations, budget, plans, part=part),
    )


async def plan_update_parts(ctx: Context[AppContext, Any], updates: Updates) -> WritePlanResult:
    app, plans = _write(ctx)
    return await run_operation(
        app,
        "plan_update_parts",
        lambda budget: parts.plan_update_parts(app.operations, budget, plans, updates=updates),
    )


class NoConfirmationDialog(BaseModel):
    """The client offers no confirmation dialog (no form elicitation capability)."""


def _supports_confirmation(ctx: Context[AppContext, Any]) -> bool:
    capabilities = ctx.client_capabilities
    elicitation = capabilities.elicitation if capabilities is not None else None
    return elicitation is not None and (elicitation.form is not None or elicitation.url is None)


async def ask_confirmation(
    ctx: Context[AppContext, Any], plan_id: PlanId, digest: Digest
) -> Elicit[Confirm] | NoConfirmationDialog:
    """Resolver: ask the user through the client (both MCP protocol eras), if it can."""
    _, plans = _write(ctx)
    try:
        plan = plans.peek(plan_id, digest)
    except PlanError:
        return NoConfirmationDialog()  # the tool body reports the plan error
    if not _supports_confirmation(ctx):
        return NoConfirmationDialog()
    return Elicit(f"Apply these InvenTree changes?\n\n{plan.summary}", Confirm)


async def ask_write_confirmation(
    ctx: Context[AppContext, Any], plan_id: PlanId, digest: Digest, confirm_deletions: bool = False
) -> Elicit[Confirm] | NoConfirmationDialog:
    _, plans = _write(ctx)
    try:
        plan = plans.peek(plan_id, digest)
        if plan.operation == structure.OPERATION:
            steps = structure.structure_steps(plan)
            if structure.has_deletions(steps) and not confirm_deletions:
                return NoConfirmationDialog()
    except InvalidInputError:
        return NoConfirmationDialog()
    return await ask_confirmation(ctx, plan_id, digest)


async def apply_write_plan(
    ctx: Context[AppContext, Any],
    plan_id: PlanId,
    digest: Digest,
    confirmation: Annotated[ElicitationResult[Confirm], Resolve(ask_write_confirmation)],
    confirm_deletions: Annotated[
        bool,
        Field(description="Set true only if the user explicitly approved structure deletions."),
    ] = False,
) -> ApplyResult:
    app, plans = _write(ctx)
    approval = _check_approval(plans, plan_id, digest, confirmation)
    plan = plans.peek(plan_id, digest)
    if plan.operation == structure.OPERATION:
        result = await run_operation(
            app,
            "apply_write_plan",
            lambda budget: structure.apply_structure_plan(
                app.operations,
                budget,
                plans,
                app.client,
                app.compatibility,
                plan_id=plan_id,
                digest=digest,
                approval=approval,
                confirm_deletions=confirm_deletions,
            ),
        )
        return ApplyResult(
            plan_id=result.plan_id,
            digest=result.digest,
            operation=plan.operation,
            approval=result.approval,
            completed=result.completed,
            verification_pending=any(outcome.verification_pending for outcome in result.steps),
            verification_unavailable=any(
                outcome.status in structure.SUCCESS
                and outcome.verified is None
                and not outcome.verification_pending
                and outcome.action.startswith(
                    (
                        "company_",
                        "manufacturer_part_",
                        "supplier_part_",
                        "supplier_price_break_",
                        "stock_",
                        "bom_",
                        "purchase_",
                        "sales_",
                        "build_",
                        *structure.VERIFIED_DETAILS,
                    )
                )
                for outcome in result.steps
            ),
            steps=[
                StepOutcome(
                    index=outcome.index,
                    action=outcome.action,
                    object_id=outcome.object_id,
                    status=outcome.status,
                    verified=outcome.verified,
                    verification_pending=outcome.verification_pending,
                    rejected_fields=outcome.rejected_fields,
                    http_status=outcome.http_status,
                    error_details=outcome.error_details,
                    list_id=outcome.list_id,
                    purchase=outcome.purchase,
                    stock=outcome.stock,
                    transferred_stock=outcome.transferred_stock,
                    build=outcome.build,
                )
                for outcome in result.steps
            ],
        )
    return await run_operation(
        app,
        "apply_write_plan",
        lambda budget: service.apply_write_plan(
            app.operations,
            budget,
            plans,
            app.client,
            app.compatibility,
            plan_id=plan_id,
            digest=digest,
            approval=approval,
        ),
    )


def _check_approval(
    plans: PlanStore, plan_id: PlanId, digest: Digest, confirmation: ElicitationResult[Confirm]
) -> Approval:
    try:
        plan = plans.peek(plan_id, digest)
    except PlanError as exc:
        raise ToolError(f"[invalid_input] {exc}") from None
    approval: Approval | None = None
    if isinstance(confirmation, AcceptedElicitation):
        data: Any = confirmation.data
        if isinstance(data, NoConfirmationDialog):
            approval = "client_tool_approval_only"
        elif isinstance(data, Confirm) and data.confirm:
            approval = "client_confirmation"
    if approval is None:
        plans.discard(plan_id)
        audit("apply_declined", operation=plan.operation, plan_id=plan_id, digest=digest)
        raise ToolError("[not_approved] the user did not confirm; nothing was applied")
    return approval


async def plan_structure_changes(
    ctx: Context[AppContext, Any],
    changes: Annotated[list[StructureChange], Field(min_length=1, max_length=10)],
) -> StructurePlanResult:
    app, plans = _write(ctx)
    return await run_operation(
        app,
        "plan_structure_changes",
        lambda budget: structure.plan_structure_changes(app.operations, budget, plans, changes),
    )


async def ask_structure_confirmation(
    ctx: Context[AppContext, Any], plan_id: PlanId, digest: Digest, confirm_deletions: bool = False
) -> Elicit[Confirm] | NoConfirmationDialog:
    _, plans = _write(ctx)
    try:
        steps = structure.structure_steps(plans.peek(plan_id, digest))
    except InvalidInputError:
        return NoConfirmationDialog()
    if structure.has_deletions(steps) and not confirm_deletions:
        return NoConfirmationDialog()
    return await ask_confirmation(ctx, plan_id, digest)


async def apply_structure_plan(
    ctx: Context[AppContext, Any],
    plan_id: PlanId,
    digest: Digest,
    confirmation: Annotated[ElicitationResult[Confirm], Resolve(ask_structure_confirmation)],
    confirm_deletions: Annotated[
        bool, Field(description="Set true only if the user explicitly approved the deletions.")
    ] = False,
) -> StructureApplyResult:
    app, plans = _write(ctx)
    approval = _check_approval(plans, plan_id, digest, confirmation)
    return await run_operation(
        app,
        "apply_structure_plan",
        lambda budget: structure.apply_structure_plan(
            app.operations,
            budget,
            plans,
            app.client,
            app.compatibility,
            plan_id=plan_id,
            digest=digest,
            approval=approval,
            confirm_deletions=confirm_deletions,
        ),
    )


async def verify_write_outcome(
    ctx: Context[AppContext, Any], plan_id: PlanId, digest: Digest
) -> StructureVerifyResult:
    app, plans = _write(ctx)
    return await run_operation(
        app,
        "verify_write_outcome",
        lambda budget: structure.verify_pending_outcome(
            app.operations, budget, plans, plan_id=plan_id, digest=digest
        ),
    )


def write_tools() -> list[Tool]:
    return [
        strict_tool(
            plan_structure_changes,
            name="plan_structure_changes",
            title="Plan structure, sourcing, stock, BOM and build order changes",
            description=(
                "Plan 1-10 ordered changes to categories, parameter templates, category "
                "assignments, selection lists or list entries, and (at most 6) to manufacturer "
                "or supplier companies (create, update; never delete), manufacturer parts "
                "(MPN) and supplier parts (SKU) (create, update, delete). Associations "
                "(part, company role, manufacturer part of the same part) and identifiers "
                "(one MPN per manufacturer, one SKU per supplier, unique company names) are "
                "validated; changes are read back. Planning makes no changes. "
                "internal_price_create/update/delete and sale_price_create/update/delete "
                "(part ID on create, price break ID on update/delete, decimal quantity and unit "
                "price, enabled price_currency). Read with list_part_prices and get_part_pricing. "
                "Supplier price breaks (counted with the sourcing changes): "
                "supplier_price_break_create (fields: part = supplier part id, quantity "
                "threshold >= 1, verifiable nonnegative price as a decimal string, "
                "price_currency), supplier_price_break_update (quantity, price, "
                "price_currency) and supplier_price_break_delete; currencies must be enabled in "
                "InvenTree and each supplier part has one price break per quantity. "
                "Stock actions cover locations, item metadata, add, remove, count, transfer "
                "and status. At most five stock steps per plan. "
                "Purchasing actions cover headers, lines, transitions and receipts (up to four). "
                "Sales actions manage orders, lines, shipments, allocations and order transitions. "
                "Use sales_order_allocate with one line_item and stock_item, a decimal quantity "
                "and a shipment. Use verify_write_outcome for pending shipment completion. "
                "Use purchase_order_delete with object_id to preview permanent deletion of "
                "an order and its dependencies. Explicit deletion approval is required. "
                "Use part_delete with object_id to plan permanent deletion of an inactive part. "
                "Review its dependency counts and obtain explicit deletion approval. "
                "Use company_delete with object_id (at most two per plan) to permanently "
                "delete an inactive company the same way. "
                "Also (at most 8) BOM items (parent assembly, "
                "component, quantity, reference, note, optional, consumable, ...) and BOM "
                "substitutes: create, update, delete; assemblies, components, duplicates and "
                "cycles are validated, part flags and BOM validation are never changed. "
                "Also (at most 2, each on a different build order) native build order "
                "actions: build_create, build_update, build_issue, build_hold, build_cancel "
                "(irreversible), build_finish (InvenTree's native completion), build_allocate "
                "(up to 8 stock items), build_unallocate (one line), build_output_create and "
                "build_output_complete (whole quantities, untracked builds). "
                "Use build_order_delete with object_id to preview permanent deletion of a "
                "cancelled build and its dependencies. Explicit deletion approval is required. "
                "Status transitions, quantities and allocations are validated and read back; slow "
                "completions may stay unverified until InvenTree finishes. "
                "Show the summary and obtain approval before calling apply_structure_plan "
                "or apply_write_plan. "
                "For a category move set changes.parent to the new parent id or null for root. "
                "Use the assignment's own id to change its default or remove it."
            ),
        ),
        strict_tool(
            apply_structure_plan,
            name="apply_structure_plan",
            title="Apply structure, sourcing and stock changes",
            description=(
                "Apply a digest-bound structure plan once after user approval. For plans with "
                "deletions the approval must explicitly cover them and confirm_deletions must "
                "be true. One approval covers the batch. Steps stop on the first failure. "
                "Inspect individual results and check InvenTree before retrying an unknown outcome."
            ),
            annotations=ToolAnnotations(
                read_only_hint=False,
                destructive_hint=True,
                idempotent_hint=False,
                open_world_hint=False,
            ),
        ),
        strict_tool(
            plan_part_parameter_values,
            name="plan_part_parameter_values",
            title="Plan part parameter values (write, step 1)",
            description=PLAN_DESCRIPTION,
        ),
        strict_tool(
            plan_parameter_changes,
            name="plan_parameter_changes",
            title="Plan parameter value changes (write, step 1)",
            description=CHANGES_DESCRIPTION,
        ),
        strict_tool(
            plan_create_part,
            name="plan_create_part",
            title="Plan creating a part (write, step 1)",
            description=CREATE_PART_DESCRIPTION,
        ),
        strict_tool(
            plan_update_parts,
            name="plan_update_parts",
            title="Plan changing parts (write, step 1)",
            description=UPDATE_PARTS_DESCRIPTION,
        ),
        strict_tool(
            apply_write_plan,
            name="apply_write_plan",
            title="Apply a write plan (write, step 2)",
            description=APPLY_DESCRIPTION,
            annotations=ToolAnnotations(
                title="Apply a write plan (write, step 2)",
                read_only_hint=False,
                destructive_hint=True,
                idempotent_hint=False,
                open_world_hint=False,
            ),
        ),
        strict_tool(
            verify_write_outcome,
            name="verify_write_outcome",
            title="Re-check pending write outcomes (read-only)",
            description=(
                "Read back the steps of an applied plan that reported verification_pending "
                "(build cancellation, completion or output completion still running in "
                "InvenTree's background worker), or a created part that reported ipn_pending "
                "(its IPN may be generated in the background; the step reports ipn). "
                "Read-only: nothing is sent again. Each call reads once; call again later if "
                "a step is still pending. A step that is no longer pending reports verified "
                "true, or false when the action did not take effect. Pending results are kept "
                "for one hour after apply; without automatic IPN generation an ipn_pending part "
                "stays pending until then."
            ),
            annotations=ToolAnnotations(
                title="Re-check pending write outcomes (read-only)",
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            ),
        ),
    ]
