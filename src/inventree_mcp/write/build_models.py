"""Build order plan inputs and exact API 570 request bodies.

Sources: the API v570 schema (``Build``, ``BuildAllocation``, ``BuildUnallocation``,
``BuildOutputCreate``, ``BuildOutputComplete``, ``BuildCancel`` and ``BuildComplete``) and the
InvenTree 1.7.4 source (``build/models.py``, ``build/api.py``, ``build/serializers.py``).
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from inventree_mcp.write.stock_models import StockStatus

BuildId = Annotated[int, Field(gt=0, le=2_147_483_647)]
ObjectId = Annotated[int, Field(gt=0, le=2_147_483_647)]
# Build quantities are positive integers in InvenTree (PositiveIntegerField, minimum 1).
BuildQuantity = Annotated[int, Field(ge=1, le=2_147_483_647)]
# Whole numbers only: outputs of a build add to its integer ``completed`` count.
OutputQuantity = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,9}$")]
# Allocation quantity: API 570, 15 digits, at most 10 integer digits and 5 decimal places.
AllocationQuantity = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,9})(\.[0-9]{1,5})?$")]
Date = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
Notes = Annotated[str, Field(max_length=500)]

MAX_ALLOCATIONS = 8  # stock items per allocation step (request budget)


class BuildInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class BuildPatch(BuildInput):
    """The updatable subset of the ``Build`` serializer. ``part`` cannot change after creation
    (InvenTree rejects it) and status changes use the transition actions."""

    title: str = Field("", max_length=100)
    quantity: BuildQuantity = 1
    batch: str | None = Field(None, max_length=100)
    destination: ObjectId | None = None
    start_date: Date | None = None
    target_date: Date | None = None
    link: str = Field("", max_length=2000, pattern=r"^(https?://\S+)?$")
    priority: int = Field(0, ge=0, le=2_147_483_647)


class BuildCreateBody(BuildPatch):
    part: ObjectId
    reference: Annotated[str, Field(min_length=1, max_length=64, pattern=r"\S")]
    quantity: BuildQuantity = Field()


class BuildCancelBody(BuildInput):
    remove_allocated_stock: bool = False
    remove_incomplete_outputs: bool = False


class BuildFinishBody(BuildInput):
    accept_overallocated: Literal["reject", "accept", "trim"] = "reject"
    accept_unallocated: bool = False
    accept_incomplete: bool = False


class AllocationItem(BuildInput):
    build_line: ObjectId
    stock_item: ObjectId
    quantity: AllocationQuantity


class BuildAllocateBody(BuildInput):
    items: Annotated[list[AllocationItem], Field(min_length=1, max_length=MAX_ALLOCATIONS)]


class BuildUnallocateBody(BuildInput):
    build_line: ObjectId


class BuildOutputCreateBody(BuildInput):
    quantity: OutputQuantity
    batch_code: str = Field("", max_length=100)
    location: ObjectId | None = None


class OutputQuantityItem(BuildInput):
    output: ObjectId
    quantity: OutputQuantity


class BuildOutputCompleteBody(BuildInput):
    outputs: Annotated[list[OutputQuantityItem], Field(min_length=1, max_length=1)]
    location: ObjectId
    status_custom_key: StockStatus = 10
    accept_incomplete_allocation: bool = False
    notes: Notes = ""


# ------------------------------------------------------------------------------ actions


class BuildCreate(BuildInput):
    action: Literal["build_create"]
    fields: BuildCreateBody


class BuildUpdate(BuildInput):
    action: Literal["build_update"]
    object_id: BuildId
    changes: BuildPatch


class BuildIssue(BuildInput):
    """Pending or on hold -> production."""

    action: Literal["build_issue"]
    object_id: BuildId


class BuildHold(BuildInput):
    """Pending or production -> on hold."""

    action: Literal["build_hold"]
    object_id: BuildId


class BuildCancel(BuildInput):
    """Pending, production or on hold -> cancelled. Irreversible."""

    action: Literal["build_cancel"]
    object_id: BuildId
    remove_allocated_stock: bool = False
    remove_incomplete_outputs: bool = False


class BuildOrderDelete(BuildInput):
    action: Literal["build_order_delete"]
    object_id: BuildId


class BuildFinish(BuildInput):
    """Production -> complete, by InvenTree's native completion (it may run in the background)."""

    action: Literal["build_finish"]
    object_id: BuildId
    accept_overallocated: Literal["reject", "accept", "trim"] = "reject"
    accept_unallocated: bool = False
    accept_incomplete: bool = False


class BuildAllocate(BuildInput):
    action: Literal["build_allocate"]
    object_id: BuildId
    allocations: Annotated[list[AllocationItem], Field(min_length=1, max_length=MAX_ALLOCATIONS)]


class BuildUnallocate(BuildInput):
    action: Literal["build_unallocate"]
    object_id: BuildId
    build_line: ObjectId


class BuildOutputCreate(BuildInput):
    action: Literal["build_output_create"]
    object_id: BuildId
    quantity: OutputQuantity
    batch_code: str = Field("", max_length=100)
    location: ObjectId | None = None


class BuildOutputComplete(BuildInput):
    action: Literal["build_output_complete"]
    object_id: BuildId
    output: ObjectId
    quantity: OutputQuantity
    location: ObjectId
    status: StockStatus = 10
    accept_incomplete_allocation: bool = False
    notes: Notes = ""


type BuildChange = (
    BuildCreate
    | BuildUpdate
    | BuildIssue
    | BuildHold
    | BuildCancel
    | BuildOrderDelete
    | BuildFinish
    | BuildAllocate
    | BuildUnallocate
    | BuildOutputCreate
    | BuildOutputComplete
)

BUILD_ACTIONS = (
    BuildCreate,
    BuildUpdate,
    BuildIssue,
    BuildHold,
    BuildCancel,
    BuildOrderDelete,
    BuildFinish,
    BuildAllocate,
    BuildUnallocate,
    BuildOutputCreate,
    BuildOutputComplete,
)


class BuildState(BaseModel):
    """The build as read back after a step (InvenTree's own figures)."""

    build_id: int
    status_code: int
    quantity: str
    completed: str
    output_id: int | None = Field(
        default=None, description="The build output created by this step."
    )
