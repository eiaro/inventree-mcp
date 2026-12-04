"""In-memory operation plans: bound to content, time-bounded, single-use.

A plan is the validated content of one operation: an ordered list of steps, ready for
batches. Its digest is SHA-256 over the canonical JSON of the operation name and steps, so
``apply`` can only execute exactly what was planned and shown. Plans live only in this
process (no database), expire after ``PLAN_TTL_SECONDS``, are capped at ``MAX_PLANS``, and
are consumed on first use: a replay is refused. A digest is a binding, never proof of
human consent.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Final

from inventree_mcp.errors import InvalidInputError
from inventree_mcp.write.models import FieldValue, PlannedStep
from inventree_mcp.write.structure_models import (
    COMPANY_DEPENDENCIES,
    StructureOutcome,
    StructureStep,
)

__all__ = [
    "MAX_CLIENTS",
    "MAX_PENDING",
    "MAX_PLANS",
    "PENDING_TTL_SECONDS",
    "PLAN_TTL_SECONDS",
    "PendingVerification",
    "Plan",
    "PlanError",
    "PlanStore",
    "PlanStores",
    "content_digest",
    "describe_step",
]

PLAN_TTL_SECONDS: Final = 600.0
MAX_PLANS: Final = 32
# Applied steps whose background task was still running, kept for read-only re-verification.
PENDING_TTL_SECONDS: Final = 3600.0
MAX_PENDING: Final = 32
# Client principals with their own plan store (remote clients; stdio uses one).
MAX_CLIENTS: Final = 64


class PlanError(InvalidInputError):
    """A plan cannot be applied (unknown, expired, used, or digest mismatch). Fixed text."""


def content_digest(operation: str, steps: tuple[PlannedStep | StructureStep, ...]) -> str:
    canonical = json.dumps(
        {
            "operation": operation,
            "steps": [
                step.model_dump(mode="json", exclude_unset=isinstance(step, StructureStep))
                for step in steps
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Plan:
    plan_id: str
    operation: str
    steps: tuple[PlannedStep | StructureStep, ...]
    digest: str
    expires_at: float  # monotonic

    @property
    def summary(self) -> str:
        structure = [step for step in self.steps if isinstance(step, StructureStep)]
        if structure:
            lines = [
                "Apply InvenTree structure, company, sourcing, stock, BOM and build order changes."
            ]
            if any(step.change.action == "category_delete" for step in structure):
                lines.append(
                    "Category deletion removes its assignments and moves direct parts and child "
                    "categories to its parent (or to the top level)."
                )
            if any(step.change.action == "template_delete" for step in structure):
                lines.append("Template deletion can also remove linked values and assignments.")
            order_deletes = [
                step.before for step in structure if step.change.action == "purchase_order_delete"
            ]
            if order_deletes:
                lines.append(
                    "Purchase order deletion is permanent. InvenTree deletes its order lines "
                    "and extra lines, including recorded received quantities, and clears the "
                    "purchase order reference on linked stock items. Those stock items remain."
                )
                lines.append(
                    "The preview lists dependency IDs and received quantities by line. "
                    "Other dependencies, including attachments, parameters and audit history, "
                    "are unverified."
                )
                if any(
                    before is None
                    or any(
                        before.get(key) is not True
                        for key in ("lines_complete", "extra_lines_complete", "stock_complete")
                    )
                    for before in order_deletes
                ):
                    lines.append(
                        "Purchase order dependency lookup was incomplete. "
                        "Additional affected records are unknown."
                    )
            if any(step.change.action == "part_delete" for step in structure):
                lines.append(
                    "Part deletion is permanent. InvenTree can delete stock items, BOM lines, "
                    "sourcing records and build orders, and clear variant and order-line "
                    "references. Deleting a template detaches its direct variants. Native locks "
                    "and assembly-use settings can prevent deletion."
                )
                lines.append(
                    "Dependency counts are reported by InvenTree. Null counts are unavailable. "
                    "BOM counts can include inherited rows owned by a template. Where-used "
                    "results can include variants and substitutes. Other links, "
                    "including return orders, attachments and allocations, are unverified."
                )
            company_deletes = [s for s in structure if s.change.action == "company_delete"]
            if company_deletes:
                lines.append(
                    "Company deletion is permanent. InvenTree deletes the company's contacts, "
                    "addresses, manufacturer parts, supplier parts and their price breaks, and "
                    "clears the company on purchase orders, sales orders and customer stock "
                    "items. Return orders are counted; their handling is unverified."
                )
                lines.append(
                    "Dependency counts are reported by InvenTree. Null counts are unavailable, "
                    "including counts InvenTree filters only for companies with the matching "
                    "manufacturer, supplier or customer role. Indirect links, such as stock "
                    "items and order lines that use the deleted supplier parts, attachments "
                    "and parameters, are not counted."
                )
                if any(
                    s.before is not None
                    and any(s.before.get(name) is None for name in COMPANY_DEPENDENCIES)
                    for s in company_deletes
                ):
                    lines.append(
                        "Some company dependency counts are unavailable; the dependency "
                        "information is incomplete."
                    )
            if any(
                step.change.action in ("bom_item_delete", "bom_substitute_delete")
                for step in structure
            ):
                lines.append("Deleting a BOM item or substitute removes that BOM entry.")
            if any(step.change.action == "bom_item_delete" for step in structure):
                lines.append(
                    "Deleting a BOM item also deletes its linked build lines and any allocations "
                    "on those lines, including for historical builds. A build order can be left "
                    "with no build lines. Other consequences are unknown."
                )
            if any(
                step.change.action == "stock_item_delete"
                and step.before is not None
                and step.before.get("consumed_by") is not None
                for step in structure
            ):
                lines.append(
                    "Deleting a consumed stock item removes it from its build order's consumed "
                    "stock and deletes its tracking history. The build line's recorded consumed "
                    "quantity is stored separately and does not change."
                )
            if any(step.change.action == "stock_location_delete" for step in structure):
                lines.append(
                    "Deleting a stock location clears destination references on affected build "
                    "orders, including historical builds."
                )
            if any(
                step.build_dependencies is not None and not step.build_dependencies.complete
                for step in structure
            ):
                lines.append(
                    "Build dependency lookup was incomplete. "
                    "Additional affected builds are unknown."
                )
            if any(step.change.action == "build_cancel" for step in structure):
                lines.append(
                    "Cancelling a build order cannot be undone. With remove_allocated_stock or "
                    "remove_incomplete_outputs it also deletes those allocations or outputs."
                )
            build_deletes = [
                step.before for step in structure if step.change.action == "build_order_delete"
            ]
            if build_deletes:
                lines.append(
                    "Build order deletion is permanent. InvenTree deletes build lines, their "
                    "allocations and consumed stock. It clears the build link on surviving "
                    "outputs and the parent link on child builds."
                )
                lines.append(
                    "Linked purchase order lines lose their build reference. Those lines and "
                    "other dependencies such as attachments and audit history are unverified "
                    "in this preview."
                )
                if any(
                    before is None
                    or any(
                        before.get(f"{group}_complete") is not True
                        for group in (
                            "build_lines",
                            "allocations",
                            "outputs",
                            "consumed_stock",
                            "child_builds",
                        )
                    )
                    for before in build_deletes
                ):
                    lines.append(
                        "Build deletion dependency lookup was incomplete. "
                        "Additional affected records are unknown."
                    )
            if any(step.change.action == "build_finish" for step in structure):
                lines.append(
                    "Finishing a build order uses InvenTree's native completion, which consumes "
                    "the allocated stock. It may continue in the background."
                )
            if any(step.change.action == "manufacturer_part_delete" for step in structure):
                lines.append("Deleting a manufacturer part also deletes linked supplier parts.")
            if any(
                step.change.action in ("manufacturer_part_delete", "supplier_part_delete")
                for step in structure
            ):
                lines.append(
                    "Deleting supplier parts deletes their price breaks and unlinks them from "
                    "stock items and purchase order lines. Other dependencies are not fully known."
                )
            if any(step.change.action == "supplier_price_break_delete" for step in structure):
                lines.append("Supplier price break deletion is permanent.")
            lines.extend(step.model_dump_json(exclude_unset=True) for step in structure)
            return "\n".join(lines)
        steps = [step for step in self.steps if isinstance(step, PlannedStep)]
        lines = [f"{len(self.steps)} step(s), applied in order:"]
        lines.extend(f"{step.index + 1}. {describe_step(step)}" for step in steps)
        return chr(10).join(lines)


@dataclass(frozen=True, slots=True)
class PendingVerification:
    plan_id: str
    digest: str
    steps: tuple[tuple[StructureStep, StructureOutcome], ...]
    expires_at: float  # monotonic
    # (step index, part id) of created parts still awaiting an automatically generated IPN.
    parts: tuple[tuple[int, int], ...] = ()


def describe_step(step: PlannedStep) -> str:
    """One human-readable line per step, shown for approval."""
    unit = f" [units: {step.units}]" if step.units else ""
    match step.action:
        case "create_parameter":
            return f"part {step.part_id}: add {step.template_name} = {step.value}{unit}"
        case "update_parameter":
            return (
                f"part {step.part_id}: change {step.template_name} from "
                f"{step.previous_value} to {step.value}{unit}"
            )
        case "delete_parameter":
            return (
                f"part {step.part_id}: REMOVE (delete) {step.template_name}, "
                f"currently {step.previous_value}"
            )
        case "create_part":
            return f"CREATE a new part: {_fields(step.changes)}"
        case "update_part":
            old = {k: step.previous.get(k) for k in step.changes}
            return f"part {step.part_id}: change {_fields(old)} to {_fields(step.changes)}"


def _fields(values: dict[str, FieldValue]) -> str:
    return ", ".join(f"{k}={v!r}" for k, v in values.items())


class PlanStore:
    def __init__(
        self, *, clock: Callable[[], float] = time.monotonic, ttl_seconds: float = PLAN_TTL_SECONDS
    ) -> None:
        self._clock = clock
        self.ttl_seconds = ttl_seconds
        self._plans: dict[str, Plan] = {}
        self._pending: dict[str, PendingVerification] = {}

    def _expire(self) -> None:
        now = self._clock()
        self._plans = {k: p for k, p in self._plans.items() if p.expires_at > now}
        self._pending = {k: p for k, p in self._pending.items() if p.expires_at > now}

    def remember_pending(
        self,
        plan_id: str,
        digest: str,
        steps: tuple[tuple[StructureStep, StructureOutcome], ...],
        *,
        parts: tuple[tuple[int, int], ...] = (),
    ) -> None:
        """Keep an applied plan's pending steps (bounded; the oldest entry is dropped)."""
        self._expire()
        while len(self._pending) >= MAX_PENDING:
            del self._pending[min(self._pending, key=lambda k: self._pending[k].expires_at)]
        self._pending[plan_id] = PendingVerification(
            plan_id, digest, steps, self._clock() + PENDING_TTL_SECONDS, parts
        )

    def pending(self, plan_id: str, digest: str) -> PendingVerification:
        self._expire()
        entry = self._pending.get(plan_id)
        if entry is None or not secrets.compare_digest(entry.digest, digest):
            raise PlanError(
                "no pending verification for this plan: it was verified, expired, never "
                "pending, or the digest does not match"
            )
        return entry

    def resolve_pending(self, plan_id: str) -> None:
        self._pending.pop(plan_id, None)

    def create(self, operation: str, steps: tuple[PlannedStep | StructureStep, ...]) -> Plan:
        if not steps:
            raise PlanError("a write plan must have at least one step")
        self._expire()
        if len(self._plans) >= MAX_PLANS:
            raise PlanError("too many open plans; apply or let them expire first")
        plan = Plan(
            plan_id=secrets.token_urlsafe(12),
            operation=operation,
            steps=steps,
            digest=content_digest(operation, steps),
            expires_at=self._clock() + self.ttl_seconds,
        )
        self._plans[plan.plan_id] = plan
        return plan

    def consume(self, plan_id: str, digest: str) -> Plan:
        """Take the plan out of the store (single use) after checking its binding."""
        plan = self.peek(plan_id, digest)
        del self._plans[plan_id]
        return plan

    def peek(self, plan_id: str, digest: str) -> Plan:
        """Return the plan for display (approval) without consuming it."""
        self._expire()
        plan = self._plans.get(plan_id)
        if plan is None or not secrets.compare_digest(plan.digest, digest):
            raise PlanError("unknown, expired or already used plan, or a digest mismatch")
        return plan

    def discard(self, plan_id: str) -> None:
        self._plans.pop(plan_id, None)

    def __len__(self) -> int:
        self._expire()
        return len(self._plans)

    def idle(self) -> bool:
        """No open plan and no pending verification."""
        self._expire()
        return not self._plans and not self._pending


class PlanStores:
    """One :class:`PlanStore` per client principal.

    Plans and pending verifications created by one remote client are invisible to every
    other client, and one client cannot exhaust another's plan quota. Local stdio has a
    single principal. The number of tracked principals is bounded; idle stores are dropped
    first, and a new principal is refused while every slot holds open work.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        ttl_seconds: float = PLAN_TTL_SECONDS,
        max_clients: int = MAX_CLIENTS,
    ) -> None:
        self._clock = clock
        self._ttl_seconds = ttl_seconds
        self._max_clients = max_clients
        self._stores: dict[Hashable, PlanStore] = {}

    def for_client(self, principal: Hashable) -> PlanStore:
        store = self._stores.get(principal)
        if store is not None:
            return store
        if len(self._stores) >= self._max_clients:
            self._stores = {key: s for key, s in self._stores.items() if not s.idle()}
            if len(self._stores) >= self._max_clients:
                raise PlanError("too many clients with open plans; try again later")
        store = PlanStore(clock=self._clock, ttl_seconds=self._ttl_seconds)
        self._stores[principal] = store
        return store
