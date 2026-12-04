"""Stock plan inputs and exact API 570 request bodies."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

StockId = Annotated[int, Field(gt=0, le=2_147_483_647)]
StockStatus = Literal[10, 50, 55, 60, 65, 70, 75, 85]
# API 570 quantity: 15 digits, at most 10 integer digits and 5 decimal places.
Quantity = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,9})(\.[0-9]{1,5})?$")]
Notes = Annotated[str, Field(max_length=500)]


class StockInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class StockLocationPatch(StockInput):
    name: Annotated[str, Field(min_length=1, max_length=100, pattern=r"\S")] = ""
    description: str = Field("", max_length=250)
    parent: StockId | None = None
    structural: bool = False
    external: bool = False


class StockLocationCreateBody(StockLocationPatch):
    name: Annotated[str, Field(min_length=1, max_length=100, pattern=r"\S")] = Field()


class StockLocationDeleteBody(StockInput):
    delete_stock_items: Literal[False] = False
    delete_sub_locations: Literal[False] = False


class StockItemPatch(StockInput):
    batch: str | None = Field(None, max_length=100)
    packaging: str = Field("", max_length=50)
    expiry_date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")] | None = None
    delete_on_deplete: bool = False


class StockItemCreateBody(StockItemPatch):
    part: StockId
    location: StockId
    quantity: Quantity


class StockQuantityAction(StockInput):
    object_id: StockId
    quantity: Quantity
    notes: Notes = ""


class StockLocationCreate(StockInput):
    action: Literal["stock_location_create"]
    fields: StockLocationCreateBody


class StockLocationUpdate(StockInput):
    action: Literal["stock_location_update"]
    object_id: StockId
    changes: StockLocationPatch


class StockLocationDelete(StockInput):
    action: Literal["stock_location_delete"]
    object_id: StockId


class StockItemCreate(StockInput):
    action: Literal["stock_item_create"]
    fields: StockItemCreateBody


class StockItemUpdate(StockInput):
    action: Literal["stock_item_update"]
    object_id: StockId
    changes: StockItemPatch


class StockItemDelete(StockInput):
    action: Literal["stock_item_delete"]
    object_id: StockId


class StockAdd(StockQuantityAction):
    action: Literal["stock_add"]


class StockRemove(StockQuantityAction):
    action: Literal["stock_remove"]


class StockCount(StockQuantityAction):
    action: Literal["stock_count"]


class StockTransfer(StockQuantityAction):
    action: Literal["stock_transfer"]
    location: StockId


class StockChangeStatus(StockInput):
    action: Literal["stock_change_status"]
    object_id: StockId
    status: StockStatus
    note: Notes = ""


type StockChange = (
    StockLocationCreate
    | StockLocationUpdate
    | StockLocationDelete
    | StockItemCreate
    | StockItemUpdate
    | StockItemDelete
    | StockAdd
    | StockRemove
    | StockCount
    | StockTransfer
    | StockChangeStatus
)

STOCK_ACTIONS = (
    StockLocationCreate,
    StockLocationUpdate,
    StockLocationDelete,
    StockItemCreate,
    StockItemUpdate,
    StockItemDelete,
    StockAdd,
    StockRemove,
    StockCount,
    StockTransfer,
    StockChangeStatus,
)


class AdjustmentItem(StockInput):
    pk: StockId
    quantity: Quantity


class AdjustmentBody(StockInput):
    items: Annotated[list[AdjustmentItem], Field(min_length=1, max_length=1)]
    notes: Notes = ""


class TransferItem(AdjustmentItem):
    merge: Literal[False] = False


class TransferBody(StockInput):
    items: Annotated[list[TransferItem], Field(min_length=1, max_length=1)]
    location: StockId
    notes: Notes = ""


class StatusBody(StockInput):
    items: Annotated[list[StockId], Field(min_length=1, max_length=1)]
    status: StockStatus
    note: Notes = ""


class StockState(BaseModel):
    stock_item_id: int
    quantity: str
    allocated: str | None
    location_id: int | None
    status_code: int
    status_custom_key: int | None = None
