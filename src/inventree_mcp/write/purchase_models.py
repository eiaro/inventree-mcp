"""Strict purchase order actions and API 570 request bodies."""

from typing import Annotated, Literal

from pydantic import BaseModel, Field

from inventree_mcp.write.stock_models import Quantity, StockId, StockInput, StockState

DateText = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
# API 570 purchase_price: at most 13 integer digits and 6 decimal places; never negative.
UnitPrice = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,12})(\.[0-9]{1,6})?$")]
# ISO 4217 code; InvenTree checks it against its CURRENCY_CODES setting.
CurrencyCode = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class PurchaseOrderPatch(StockInput):
    description: str = Field("", max_length=250)
    supplier_reference: str = Field("", max_length=64)
    target_date: DateText | None = None
    destination: StockId | None = None


class PurchaseOrderCreateBody(PurchaseOrderPatch):
    supplier: StockId


class PurchaseLinePatch(StockInput):
    quantity: Quantity = "0"
    reference: str = Field("", max_length=100)
    target_date: DateText | None = None
    destination: StockId | None = None
    # Unit price per supplier pack; null clears it (unpriced), which differs from "0".
    purchase_price: UnitPrice | None = None
    purchase_price_currency: CurrencyCode = "USD"


class PurchaseLineCreateBody(PurchaseLinePatch):
    quantity: Quantity = Field()
    order: StockId
    part: StockId
    merge_items: Literal[False] = False
    auto_pricing: Literal[False] = False


class PurchaseLineUpdateBody(PurchaseLinePatch):
    order: StockId
    part: StockId


class PurchaseTransitionBody(StockInput):
    pass


class PurchaseCompleteBody(StockInput):
    accept_incomplete: Literal[False] = False


class PurchaseReceiptItem(StockInput):
    line_item: StockId
    quantity: Quantity


class PurchaseReceiveBody(StockInput):
    items: Annotated[list[PurchaseReceiptItem], Field(min_length=1, max_length=1)]
    location: StockId
    batch_code: str = Field("", max_length=100)


class PurchaseOrderCreate(StockInput):
    action: Literal["purchase_order_create"]
    fields: PurchaseOrderCreateBody


class PurchaseOrderUpdate(StockInput):
    action: Literal["purchase_order_update"]
    object_id: StockId
    changes: PurchaseOrderPatch


class PurchaseLineCreate(StockInput):
    action: Literal["purchase_line_create"]
    fields: PurchaseLineCreateBody


class PurchaseLineUpdate(StockInput):
    action: Literal["purchase_line_update"]
    object_id: StockId
    changes: PurchaseLinePatch


class PurchaseLineDelete(StockInput):
    action: Literal["purchase_line_delete"]
    object_id: StockId


class PurchaseOrderDelete(StockInput):
    action: Literal["purchase_order_delete"]
    object_id: StockId


class PurchaseOrderIssue(StockInput):
    action: Literal["purchase_order_issue"]
    object_id: StockId


class PurchaseOrderHold(StockInput):
    action: Literal["purchase_order_hold"]
    object_id: StockId


class PurchaseOrderCancel(StockInput):
    action: Literal["purchase_order_cancel"]
    object_id: StockId


class PurchaseOrderComplete(StockInput):
    action: Literal["purchase_order_complete"]
    object_id: StockId


class PurchaseOrderReceive(StockInput):
    action: Literal["purchase_order_receive"]
    object_id: StockId
    line_id: StockId
    location: StockId
    quantity: Quantity
    batch_code: str = Field("", max_length=100)


type PurchaseChange = (
    PurchaseOrderCreate
    | PurchaseOrderUpdate
    | PurchaseOrderDelete
    | PurchaseLineCreate
    | PurchaseLineUpdate
    | PurchaseLineDelete
    | PurchaseOrderIssue
    | PurchaseOrderHold
    | PurchaseOrderCancel
    | PurchaseOrderComplete
    | PurchaseOrderReceive
)

PURCHASE_ACTIONS = (
    PurchaseOrderCreate,
    PurchaseOrderUpdate,
    PurchaseOrderDelete,
    PurchaseLineCreate,
    PurchaseLineUpdate,
    PurchaseLineDelete,
    PurchaseOrderIssue,
    PurchaseOrderHold,
    PurchaseOrderCancel,
    PurchaseOrderComplete,
    PurchaseOrderReceive,
)


class PurchaseState(BaseModel):
    order_id: int
    status_code: int
    line_id: int | None = None
    ordered: str | None = None
    received: str | None = None
    outstanding: str | None = None
    reference: str | None = None
    target_date: str | None = None
    destination_id: StockId | None = None
    unit_price: str | None = None
    currency: str | None = None
    line_total: str | None = None
    order_total: str | None = None
    order_currency: str | None = None
    received_stock: list[StockState] = Field(default_factory=list)
