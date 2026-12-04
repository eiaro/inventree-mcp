"""Write operations on parts and part parameter values.

The ``plan_*`` functions validate against the read side and store a plan. Nothing is changed.

``apply_write_plan`` consumes a plan (single use, digest-bound), checks API compatibility,
re-reads the current state (read-compare: every step's precondition must still hold), then
sends each step once, in order, and stops at the first step that did not succeed. Changes
are read back and compared. The read-compare-write window is **not atomic**: a concurrent
change between the re-read and the request is caught only by InvenTree's own constraints
(reported as ``rejected``).

Steps: create, update or delete a parameter value, create a part, update a part
(see ``write.parts``).
"""

from __future__ import annotations

from typing import Final

from pydantic import BaseModel

from inventree_mcp.access import CompatibilityCheck
from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import MAX_OBJECT_ID, Endpoint, InvenTreeClient, MutationOutcome
from inventree_mcp.errors import (
    InvalidInputError,
    InvenTreeMCPError,
    NotFoundError,
    UnexpectedResponseError,
)
from inventree_mcp.inventory.part_service import (
    PARAMETER_LIMITS,
    PARAMETER_ORDERING,
    fetch_part,
    get_selection_list,
)
from inventree_mcp.inventory.upstream import UpstreamTemplate, parse_template
from inventree_mcp.inventory.upstream_parts import UpstreamPart, parse_parameter
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.write.audit import audit
from inventree_mcp.write.endpoints import (
    MutationEndpoint,
    ParameterCreateBody,
    ParameterUpdateBody,
    PartCreateBody,
    PartUpdateBody,
)
from inventree_mcp.write.models import (
    ApplyResult,
    Approval,
    OutcomeLabel,
    ParameterChangeInput,
    ParameterValueInput,
    PlannedStep,
    StepOutcome,
    WritePlanResult,
)
from inventree_mcp.write.parts import part_matches, variant_context
from inventree_mcp.write.plans import PlanStore
from inventree_mcp.write.structure_models import StructureOutcome

__all__ = [
    "OPERATION",
    "PARAMETER_CHANGES",
    "apply_write_plan",
    "plan_parameter_changes",
    "plan_part_parameter_values",
]

OPERATION: Final = "create_part_parameter_values"
PARAMETER_CHANGES: Final = "change_part_parameter_values"
CHECKBOX_VALUES: Final = frozenset({"true", "false"})
SUCCESS: Final = frozenset({"created", "updated", "deleted"})
PARAMETER_STEPS: Final = frozenset({"create_parameter", "update_parameter", "delete_parameter"})
MAX_CHANGE_PARTS: Final = 4


def _label(endpoint: MutationEndpoint) -> str:
    return f"{endpoint.value.method} {endpoint.value.path}"


type Existing = dict[int, tuple[int, str]]  # template id -> (parameter id, stored value)
type Templates = dict[int, UpstreamTemplate]


async def _existing_parameters(
    ops: ProtectedOperations, budget: OperationBudget, part_id: int
) -> Existing:
    """template id -> (parameter id, stored value); refuses an incomplete retrieval."""
    paged = await ops.get_paginated(
        Endpoint.PARAMETER_LIST,
        {"model_type": "part.part", "model_id": part_id},
        budget=budget,
        ordering=PARAMETER_ORDERING,
        limits=PARAMETER_LIMITS,
    )
    if not paged.complete:
        raise UnexpectedResponseError("the part's parameters could not be read completely")
    existing = {}
    for item in paged.items:
        parameter = parse_parameter(item, part_id=part_id)
        template_id = parameter.template.template_id
        if template_id in existing:
            raise UnexpectedResponseError("the part has multiple values for a parameter template")
        existing[template_id] = (parameter.parameter_id, parameter.data)
    return existing


async def _check_part(ops: ProtectedOperations, budget: OperationBudget, part_id: int) -> None:
    part = await fetch_part(ops, budget, part_id)
    if not part.flags.get("active", False):
        raise InvalidInputError(f"part {part_id} is inactive")
    if part.flags.get("locked", True):
        raise InvalidInputError(f"part {part_id} is locked")


async def _template(
    ops: ProtectedOperations, budget: OperationBudget, template_id: int, cache: Templates
) -> UpstreamTemplate:
    if template_id not in cache:
        payload = await ops.get_json(
            Endpoint.PARAMETER_TEMPLATE_DETAIL, budget=budget, object_id=template_id
        )
        template = parse_template(payload)
        if template.template_id != template_id:
            raise UnexpectedResponseError("InvenTree returned a different parameter template")
        cache[template_id] = template
    return cache[template_id]


async def _validated_step(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    index: int,
    part_id: int,
    template_id: int,
    value: str,
    existing: tuple[int, str] | None = None,
    cache: Templates | None = None,
) -> PlannedStep:
    """Validate ``value`` for the template; create the value, or update ``existing``."""
    template = await _template(ops, budget, template_id, {} if cache is None else cache)
    problem = None
    if not template.enabled:
        problem = "is disabled"
    elif template.model_type not in (None, "part.part"):
        problem = "does not apply to parts"
    elif template.checkbox and value not in CHECKBOX_VALUES:
        problem = "is a checkbox: the value must be 'true' or 'false'"
    elif template.choices and value not in template.choices:
        problem = "allows only its listed choices"
    elif template.selection_list_id is not None:
        selection = await get_selection_list(
            ops, budget, selection_list_id=template.selection_list_id
        )
        if not selection.complete:
            raise UnexpectedResponseError("the selection list could not be read completely")
        allowed = {e.value for e in selection.entries if e.active}
        if not selection.active or value not in allowed:
            problem = "allows only active entries of its selection list"
    if problem is not None:
        # The template id is the caller's own input; the value is never echoed.
        raise InvalidInputError(f"template {template_id} {problem}")
    if existing is None:
        endpoint = MutationEndpoint.PARAMETER_CREATE
        return PlannedStep(
            index=index,
            action="create_parameter",
            endpoint=_label(endpoint),
            part_id=part_id,
            template_id=template_id,
            template_name=template.name,
            units=template.units,
            value=value,
            precondition="absent",
        )
    endpoint = MutationEndpoint.PARAMETER_UPDATE
    return PlannedStep(
        index=index,
        action="update_parameter",
        endpoint=_label(endpoint),
        part_id=part_id,
        template_id=template_id,
        template_name=template.name,
        units=template.units,
        value=value,
        parameter_id=existing[0],
        previous_value=existing[1],
        precondition="unchanged",
    )


def _planned(
    store: PlanStore,
    operation: str,
    steps: list[PlannedStep],
    notes: list[str] | None = None,
) -> WritePlanResult:
    plan = store.create(operation, tuple(steps))
    audit(
        "plan_created",
        operation=operation,
        plan_id=plan.plan_id,
        digest=plan.digest,
        steps=len(steps),
    )
    return WritePlanResult(
        plan_id=plan.plan_id,
        digest=plan.digest,
        operation=operation,
        expires_in_seconds=int(store.ttl_seconds),
        summary=plan.summary,
        steps=steps,
        notes=notes or [],
    )


async def plan_part_parameter_values(
    ops: ProtectedOperations,
    budget: OperationBudget,
    store: PlanStore,
    *,
    part_id: int,
    values: list[ParameterValueInput],
) -> WritePlanResult:
    template_ids = [v.template_id for v in values]
    if len(set(template_ids)) != len(template_ids):
        raise InvalidInputError("each template may appear only once in a plan")
    await _check_part(ops, budget, part_id)
    existing = await _existing_parameters(ops, budget, part_id)
    steps = []
    for index, item in enumerate(values):
        if item.template_id in existing:
            raise InvalidInputError(f"template {item.template_id} is already set on this part")
        steps.append(
            await _validated_step(
                ops,
                budget,
                index=index,
                part_id=part_id,
                template_id=item.template_id,
                value=item.value,
            )
        )
    return _planned(store, OPERATION, steps)


async def plan_parameter_changes(
    ops: ProtectedOperations,
    budget: OperationBudget,
    store: PlanStore,
    *,
    changes: list[ParameterChangeInput],
) -> WritePlanResult:
    """Set (create or update) and remove parameter values, across one or more parts."""
    keys = [(c.part_id, c.template_id) for c in changes]
    if len(set(keys)) != len(keys):
        raise InvalidInputError("each part and template may appear only once in a plan")
    part_ids = sorted({c.part_id for c in changes})
    if len(part_ids) > MAX_CHANGE_PARTS:
        raise InvalidInputError(f"a plan may cover at most {MAX_CHANGE_PARTS} parts")
    for change in changes:
        if (change.action == "set") != (change.value is not None):
            raise InvalidInputError("set needs a value; remove must not have one")
    current: dict[int, Existing] = {}
    for part_id in part_ids:
        await _check_part(ops, budget, part_id)
        current[part_id] = await _existing_parameters(ops, budget, part_id)
    cache: Templates = {}
    steps: list[PlannedStep] = []
    notes: list[str] = []
    for change in changes:
        found = current[change.part_id].get(change.template_id)
        where = f"part {change.part_id} template {change.template_id}"
        if change.action == "remove":
            if found is None:
                notes.append(f"{where}: no value is set; skipped")
                continue
            template = await _template(ops, budget, change.template_id, cache)
            steps.append(
                PlannedStep(
                    index=len(steps),
                    action="delete_parameter",
                    endpoint=_label(MutationEndpoint.PARAMETER_DELETE),
                    part_id=change.part_id,
                    template_id=change.template_id,
                    template_name=template.name,
                    units=template.units,
                    parameter_id=found[0],
                    previous_value=found[1],
                    precondition="unchanged",
                )
            )
            continue
        value = change.value or ""
        if found is not None and found[1] == value:
            notes.append(f"{where}: already has this value; skipped")
            continue
        steps.append(
            await _validated_step(
                ops,
                budget,
                index=len(steps),
                part_id=change.part_id,
                template_id=change.template_id,
                value=value,
                existing=found,
                cache=cache,
            )
        )
    if not steps:
        raise InvalidInputError("nothing to change: every requested value is already in place")
    return _planned(store, PARAMETER_CHANGES, steps, notes)


# ------------------------------------------------------------------------------ apply


def _required[T](value: T | None) -> T:
    if value is None:  # steps are built by this module; never assert
        raise InvalidInputError("the plan step is incomplete")
    return value


def _request(step: PlannedStep) -> tuple[MutationEndpoint, BaseModel | None, int | None]:
    """The endpoint, body and object id of a step."""
    match step.action:
        case "create_parameter":
            return (
                MutationEndpoint.PARAMETER_CREATE,
                ParameterCreateBody(
                    template=_required(step.template_id),
                    model_type="part.part",
                    model_id=_required(step.part_id),
                    data=_required(step.value),
                ),
                None,
            )
        case "update_parameter":
            return (
                MutationEndpoint.PARAMETER_UPDATE,
                ParameterUpdateBody(data=_required(step.value)),
                _required(step.parameter_id),
            )
        case "delete_parameter":
            return MutationEndpoint.PARAMETER_DELETE, None, _required(step.parameter_id)
        case "create_part":
            return MutationEndpoint.PART_CREATE, PartCreateBody.model_validate(step.changes), None
        case "update_part":
            return (
                MutationEndpoint.PART_UPDATE,
                PartUpdateBody.model_validate(step.changes),
                _required(step.part_id),
            )


def _audit_fields(step: PlannedStep) -> list[str]:
    if step.action in ("create_part", "update_part"):
        return sorted(step.changes)
    if step.action == "delete_parameter":
        return []
    if step.action == "update_parameter":
        return ["data"]
    return ["template", "model_type", "model_id", "data"]


class _State:
    """What apply re-read just before sending: parameters per part, and parts to change."""

    def __init__(self) -> None:
        self.parameters: dict[int, Existing] = {}
        self.parts: dict[int, UpstreamPart] = {}


async def _read_state(
    ops: ProtectedOperations, budget: OperationBudget, steps: tuple[PlannedStep, ...]
) -> _State:
    state = _State()
    cache: Templates = {}
    for step in steps:
        part_id = step.part_id
        if part_id is None:
            continue
        if step.action in PARAMETER_STEPS and part_id not in state.parameters:
            await _check_part(ops, budget, part_id)
            state.parameters[part_id] = await _existing_parameters(ops, budget, part_id)
        elif step.action == "update_part" and part_id not in state.parts:
            state.parts[part_id] = await fetch_part(ops, budget, part_id)
    for step in steps:
        if step.action in ("create_parameter", "update_parameter"):
            existing = (
                None
                if step.action == "create_parameter"
                else (_required(step.parameter_id), _required(step.previous_value))
            )
            checked = await _validated_step(
                ops,
                budget,
                index=step.index,
                part_id=_required(step.part_id),
                template_id=_required(step.template_id),
                value=_required(step.value),
                existing=existing,
                cache=cache,
            )
            if checked != step:
                raise InvalidInputError("a planned template changed; create a new plan")
    return state


def _conflict(step: PlannedStep, state: _State) -> bool:
    """True if the state differs from the one the plan was made against."""
    part_id = step.part_id
    template_id = step.template_id
    if part_id is None:
        return False
    if step.action == "update_part":
        return not part_matches(state.parts[part_id], step.previous)
    found = state.parameters[part_id].get(_required(template_id))
    if step.action == "create_parameter":
        return found is not None
    return found != (step.parameter_id, step.previous_value)


async def _verify(
    ops: ProtectedOperations,
    budget: OperationBudget,
    steps: tuple[PlannedStep, ...],
    outcomes: list[StepOutcome],
) -> bool:
    """Read back every applied step. Returns True if a read-back was unavailable."""
    unavailable = False
    parameters: dict[int, Existing] = {}
    parts: dict[int, UpstreamPart] = {}
    for outcome in outcomes:
        if outcome.status not in SUCCESS:
            continue
        step = steps[outcome.index]
        try:
            if step.action in PARAMETER_STEPS:
                part_id = _required(step.part_id)
                if part_id not in parameters:
                    parameters[part_id] = await _existing_parameters(ops, budget, part_id)
                found = parameters[part_id].get(_required(step.template_id))
                outcome.stored_value = found[1] if found else None
                if step.action == "delete_parameter":
                    outcome.verified = found is None
                else:
                    outcome.verified = (
                        found is not None
                        and found[0] == outcome.parameter_id
                        and found[1] == step.value
                    )
            else:
                part_id = _required(outcome.part_id)
                if part_id not in parts:
                    parts[part_id] = await fetch_part(ops, budget, part_id)
                generated = step.action == "create_part" and not step.changes.get("IPN")
                expected = {k: v for k, v in step.changes.items() if not generated or k != "IPN"}
                outcome.verified = part_matches(parts[part_id], expected)
                if step.action == "create_part":
                    if generated and outcome.verified and parts[part_id].ipn is None:
                        parts[part_id] = await _await_ipn(ops, budget, parts[part_id])
                    outcome.ipn = parts[part_id].ipn
                    outcome.ipn_pending = generated and outcome.verified and outcome.ipn is None
        except InvenTreeMCPError:
            unavailable = True
    return unavailable


# InvenTree core never generates IPNs, but an event plugin (such as the IPN generator) may
# assign one in the background worker after the part is created. Without a requested IPN, a
# created part is re-read a bounded number of times within the operation deadline.
IPN_RECHECKS: Final = 2
IPN_RECHECK_DELAY_SECONDS = 1.0


async def _await_ipn(
    ops: ProtectedOperations, budget: OperationBudget, part: UpstreamPart
) -> UpstreamPart:
    """Re-read a created part until it has an IPN (bounded); the creation stays verified."""
    try:
        for _ in range(IPN_RECHECKS):
            await budget.sleep(IPN_RECHECK_DELAY_SECONDS)
            part = await fetch_part(ops, budget, part.part_id)
            if part.ipn is not None:
                break
    except InvenTreeMCPError:
        pass  # deadline or read failure: report the IPN as still pending
    return part


async def verify_part_ipn(
    ops: ProtectedOperations, budget: OperationBudget, index: int, part_id: int
) -> StructureOutcome:
    """Read a created part's IPN once (verify_write_outcome). Read-only."""
    result = StructureOutcome(
        index=index, action="create_part", status="created", object_id=part_id
    )
    try:
        part = await fetch_part(ops, budget, part_id)
    except InvenTreeMCPError:
        return result  # read-back unavailable: verified stays null
    result.verified = True
    result.ipn = part.ipn
    result.verification_pending = part.ipn is None
    return result


def _outcome(
    step: PlannedStep,
    status: OutcomeLabel,
    *,
    part_id: int | None = None,
    parameter_id: int | None = None,
    rejected_fields: list[str] | None = None,
    http_status: int | None = None,
    error_details: list[str] | None = None,
) -> StepOutcome:
    return StepOutcome(
        index=step.index,
        action=step.action,
        template_id=step.template_id,
        part_id=part_id if part_id is not None else step.part_id,
        status=status,
        parameter_id=parameter_id,
        rejected_fields=rejected_fields or [],
        http_status=http_status,
        error_details=error_details or [],
    )


def _object_id(outcome: MutationOutcome) -> int | None:
    pk = outcome.body.get("pk") if outcome.body is not None else None
    return pk if type(pk) is int and 0 < pk <= MAX_OBJECT_ID else None


async def apply_write_plan(
    ops: ProtectedOperations,
    budget: OperationBudget,
    store: PlanStore,
    client: InvenTreeClient,
    compatibility: CompatibilityCheck,
    *,
    plan_id: str,
    digest: str,
    approval: Approval,
) -> ApplyResult:
    plan = store.peek(plan_id, digest)
    steps = tuple(step for step in plan.steps if isinstance(step, PlannedStep))
    if len(steps) != len(plan.steps):
        raise InvalidInputError("use apply_structure_plan for a structure plan")
    store.consume(plan_id, digest)
    audit(
        "apply_started", operation=plan.operation, plan_id=plan_id, digest=digest, approval=approval
    )
    state = await _read_state(ops, budget, steps)
    outcomes: list[StepOutcome] = []
    stopped = False
    for step in steps:
        if stopped:
            outcomes.append(_outcome(step, "not_attempted"))
            continue
        relationship_changed = False
        if step.variant_context is not None:
            try:
                current_context = await variant_context(
                    ops, budget, step.changes, part_id=step.part_id
                )
                relationship_changed = current_context != step.variant_context
                if step.part_id is not None:
                    state.parts[step.part_id] = await fetch_part(ops, budget, step.part_id)
            except (InvalidInputError, NotFoundError):
                relationship_changed = True
            except InvenTreeMCPError:
                outcomes.append(_outcome(step, "not_sent"))
                audit("step", plan_id=plan_id, step=step.index, outcome="not_sent")
                stopped = True
                continue
        if relationship_changed or _conflict(step, state):
            outcomes.append(_outcome(step, "conflict"))
            audit("step", plan_id=plan_id, step=step.index, outcome="conflict")
            stopped = True
            continue
        endpoint, body, object_id = _request(step)
        try:
            await compatibility.require_verified(budget=budget)
            outcome = await client.mutate(endpoint, body, budget=budget, object_id=object_id)
        except InvenTreeMCPError:
            outcome = MutationOutcome("not_sent")
        created_id = _object_id(outcome)
        part_id = created_id if step.action == "create_part" else step.part_id
        parameter_id = created_id if step.action == "create_parameter" else step.parameter_id
        audit(
            "step",
            plan_id=plan_id,
            step=step.index,
            endpoint=step.endpoint,
            part_id=part_id,
            template_id=step.template_id,
            parameter_id=parameter_id,
            fields=_audit_fields(step),
            outcome=outcome.status,
            http_status=outcome.http_status,
        )
        outcomes.append(
            _outcome(
                step,
                outcome.status,
                part_id=part_id,
                parameter_id=parameter_id,
                rejected_fields=list(outcome.rejected_fields),
                http_status=outcome.http_status,
                error_details=list(outcome.error_details),
            )
        )
        if outcome.status not in SUCCESS:
            stopped = True
    verification_unavailable = False
    if any(o.status in SUCCESS for o in outcomes):
        verification_unavailable = await _verify(ops, budget, steps, outcomes)
    completed = all(o.status in SUCCESS and o.verified for o in outcomes)
    awaiting_ipn = tuple(
        (o.index, o.part_id) for o in outcomes if o.ipn_pending and o.part_id is not None
    )
    if awaiting_ipn:
        store.remember_pending(plan_id, digest, (), parts=awaiting_ipn)
    audit(
        "apply_finished",
        operation=plan.operation,
        plan_id=plan_id,
        outcome="completed" if completed else "incomplete",
        reason="verification_unavailable" if verification_unavailable else None,
    )
    return ApplyResult(
        plan_id=plan_id,
        digest=digest,
        operation=plan.operation,
        approval=approval,
        completed=completed,
        verification_unavailable=verification_unavailable,
        steps=outcomes,
    )
