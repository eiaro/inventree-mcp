"""Inputs and outputs of the write tools."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from inventree_mcp.write.build_models import BuildState
from inventree_mcp.write.purchase_models import PurchaseState
from inventree_mcp.write.stock_models import StockState

__all__ = [
    "ApplyResult",
    "Approval",
    "DuplicateCandidate",
    "FieldValue",
    "OutcomeLabel",
    "ParameterChangeInput",
    "ParameterValueInput",
    "PartFields",
    "PartUpdateInput",
    "PlannedStep",
    "StepOutcome",
    "WritePlanResult",
]

_OUT = ConfigDict(extra="forbid")
_TEXT = r"^[^\x00-\x1f\x7f]*$"
type FieldValue = str | int | bool | None


class ParameterValueInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    template_id: int = Field(gt=0, le=2_147_483_647, description="Parameter template id.")
    value: str = Field(
        min_length=1,
        max_length=500,
        pattern=r"^[^\x00-\x1f\x7f]+$",
        description="The value to store, exactly as InvenTree should receive it.",
    )


class ParameterChangeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    part_id: int = Field(gt=0, le=2_147_483_647, description="InvenTree part id.")
    template_id: int = Field(gt=0, le=2_147_483_647, description="Parameter template id.")
    action: Literal["set", "remove"] = Field(
        default="set",
        description=(
            "set: create the value if it is missing, otherwise update it. remove: delete the "
            "existing value (destructive; shown prominently for approval)."
        ),
    )
    value: str | None = Field(
        default=None,
        min_length=1,
        max_length=500,
        pattern=r"^[^\x00-\x1f\x7f]+$",
        description="Required for set, forbidden for remove.",
    )


class PartFields(BaseModel):
    """Supported part fields; omitted fields are left unchanged (or unset on creation)."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    name: str | None = Field(default=None, min_length=1, max_length=100, pattern=_TEXT)
    description: str | None = Field(default=None, max_length=250, pattern=_TEXT)
    ipn: str | None = Field(default=None, max_length=100, pattern=_TEXT)
    revision: str | None = Field(default=None, max_length=100, pattern=_TEXT)
    keywords: str | None = Field(default=None, max_length=250, pattern=_TEXT)
    units: str | None = Field(default=None, max_length=20, pattern=_TEXT)
    category_id: int | None = Field(
        default=None, gt=0, le=2_147_483_647, description="Target category; null: no category."
    )
    active: bool | None = None
    assembly: bool | None = None
    component: bool | None = None
    purchaseable: bool | None = None
    salable: bool | None = None
    trackable: bool | None = None
    testable: bool | None = None
    virtual: bool | None = None
    is_template: bool | None = None
    variant_of: int | None = Field(
        default=None,
        gt=0,
        le=2_147_483_647,
        description="Parent part template ID. Explicit null detaches the variant.",
    )


class PartUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    part_id: int = Field(gt=0, le=2_147_483_647, description="InvenTree part id.")
    fields: PartFields


class DuplicateCandidate(BaseModel):
    model_config = _OUT

    part_id: int
    name: str
    ipn: str | None
    revision: str | None
    active: bool
    match: Literal["ipn", "name"]


class PlannedStep(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    index: int
    action: Literal[
        "create_parameter", "update_parameter", "delete_parameter", "create_part", "update_part"
    ]
    endpoint: str
    part_id: int | None = Field(default=None, description="Null when creating a part.")
    template_id: int | None = None
    template_name: str | None = None
    units: str | None = None
    value: str | None = None
    parameter_id: int | None = None
    previous_value: str | None = Field(
        default=None, description="Parameter value required (and replaced or removed) on apply."
    )
    changes: dict[str, FieldValue] = Field(
        default_factory=dict, description="Part fields to send, by InvenTree field name."
    )
    variant_context: tuple[tuple[int, int | None, bool], ...] | None = Field(
        default=None, description="Parent template chain checked again before a relationship write."
    )
    previous: dict[str, FieldValue] = Field(
        default_factory=dict, description="Part field values required on apply."
    )
    precondition: Literal["absent", "unchanged", "none"] = Field(
        description=(
            "State required when applied: absent (the parameter must not exist), unchanged "
            "(the parameter value or part fields must still be as planned), none."
        )
    )


class WritePlanResult(BaseModel):
    model_config = _OUT

    plan_id: str
    digest: str = Field(description="SHA-256 binding of the exact plan content.")
    operation: str
    expires_in_seconds: int
    summary: str = Field(description="Human-readable description to show for approval.")
    steps: list[PlannedStep]
    notes: list[str] = Field(
        default_factory=list, description="Requested changes skipped because nothing differs."
    )
    duplicate_candidates: list[DuplicateCandidate] = Field(
        default_factory=list,
        description="Existing parts that may duplicate a part to create. Review before approval.",
    )
    applied: Literal[False] = Field(default=False, description="Planning never changes data.")


Approval = Literal["client_confirmation", "client_tool_approval_only"]
OutcomeLabel = Literal[
    "created",
    "updated",
    "deleted",
    "rejected",
    "denied",
    "not_sent",
    "unknown",
    "conflict",
    "not_attempted",
]


class StepOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    index: int
    action: str
    template_id: int | None = None
    part_id: int | None = Field(default=None, description="The part (the new one when created).")
    object_id: int | None = Field(
        default=None, description="The structure object, when applicable."
    )
    status: OutcomeLabel = Field(
        description=(
            "created, updated or deleted; rejected (InvenTree refused the value: see "
            "rejected_fields); denied; "
            "not_sent (nothing was sent); unknown (it may or may not have "
            "been applied: check before retrying, never retry blindly); conflict (the "
            "state changed after planning); not_attempted (an earlier step stopped)."
        )
    )
    parameter_id: int | None = None
    stored_value: str | None = None
    verified: bool | None = Field(
        default=None,
        description="True if read-back matched, false if it differed, null if unavailable.",
    )
    verification_pending: bool = Field(
        default=False,
        description=(
            "Accepted, but InvenTree's background task had not finished at read-back. "
            "Call verify_write_outcome later; never apply again."
        ),
    )
    ipn: str | None = Field(
        default=None, description="A created part's IPN as read back (null if it has none)."
    )
    ipn_pending: bool = Field(
        default=False,
        description=(
            "The part was created without an IPN and had none at read-back. If InvenTree "
            "assigns IPNs automatically (a plugin in its background worker), it may still "
            "assign one: call verify_write_outcome later to read it; never apply again. "
            "Without automatic IPN generation the IPN stays empty."
        ),
    )
    purchase: PurchaseState | None = None
    stock: StockState | None = None
    transferred_stock: StockState | None = None
    build: BuildState | None = None
    rejected_fields: list[str] = Field(default_factory=list)
    http_status: int | None = None
    error_details: list[str] = Field(default_factory=list)
    list_id: int | None = None


class ApplyResult(BaseModel):
    model_config = _OUT

    plan_id: str
    digest: str
    operation: str
    approval: Approval = Field(
        description=(
            "client_confirmation: the user confirmed through the client's confirmation "
            "dialog (MCP elicitation). client_tool_approval_only: the client offers no such "
            "dialog; approval rests on the client's own tool-call approval. A digest is "
            "never proof of human consent."
        )
    )
    completed: bool = Field(
        description="Every step succeeded; part, value and sourcing changes were also verified."
    )
    verification_unavailable: bool = Field(
        default=False,
        description="Part, value or sourcing read-back failed; mutation statuses still apply.",
    )
    verification_pending: bool = Field(
        default=False,
        description="A step awaits InvenTree's background task; use verify_write_outcome.",
    )
    steps: list[StepOutcome]
