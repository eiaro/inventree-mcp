"""Strict inputs for native sales-order mutations."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from inventree_mcp.write.purchase_models import CurrencyCode, DateText, UnitPrice
from inventree_mcp.write.stock_models import Quantity, StockId, StockInput


class SalesPatch(StockInput):
    @model_validator(mode="after")
    def require_fields(self) -> "SalesPatch":
        if not self.model_fields_set:
            raise ValueError("an update must specify at least one field")
        return self


class SalesOrderPatch(SalesPatch):
    description: str = Field("", max_length=250)
    customer_reference: str = Field("", max_length=64)
    target_date: DateText | None = None


class SalesOrderCreateBody(SalesOrderPatch):
    customer: StockId
    order_currency: CurrencyCode = "USD"


class SalesLinePatch(SalesPatch):
    quantity: Quantity = "1"
    reference: str = Field("", max_length=100)
    target_date: DateText | None = None
    sale_price: UnitPrice | None = None
    sale_price_currency: CurrencyCode = "USD"


class SalesLineCreateBody(SalesLinePatch):
    order: StockId
    part: StockId
    quantity: Quantity = Field()


class SalesShipmentPatch(SalesPatch):
    tracking_number: str = Field("", max_length=100)
    delivery_date: DateText | None = None


class SalesShipmentCreateBody(SalesShipmentPatch):
    order: StockId
    reference: str = Field(min_length=1, max_length=100)


class SalesAllocationItem(StockInput):
    line_item: StockId
    stock_item: StockId
    quantity: Quantity


class SalesAllocateBody(StockInput):
    items: Annotated[list[SalesAllocationItem], Field(min_length=1, max_length=1)]
    shipment: StockId


class SalesEmptyBody(StockInput):
    pass


class SalesCompleteBody(StockInput):
    accept_incomplete: Literal[False] = False


class SalesOrderCreate(StockInput):
    action: Literal["sales_order_create"]
    fields: SalesOrderCreateBody


class SalesOrderUpdate(StockInput):
    action: Literal["sales_order_update"]
    object_id: StockId
    changes: SalesOrderPatch


class SalesLineCreate(StockInput):
    action: Literal["sales_line_create"]
    fields: SalesLineCreateBody


class SalesLineUpdate(StockInput):
    action: Literal["sales_line_update"]
    object_id: StockId
    changes: SalesLinePatch


class SalesShipmentCreate(StockInput):
    action: Literal["sales_shipment_create"]
    fields: SalesShipmentCreateBody


class SalesShipmentUpdate(StockInput):
    action: Literal["sales_shipment_update"]
    object_id: StockId
    changes: SalesShipmentPatch


class SalesAllocate(StockInput):
    action: Literal["sales_order_allocate"]
    object_id: StockId
    fields: SalesAllocateBody


class SalesObjectAction(StockInput):
    action: Literal[
        "sales_order_delete",
        "sales_order_issue",
        "sales_order_hold",
        "sales_order_cancel",
        "sales_order_complete",
        "sales_line_delete",
        "sales_shipment_delete",
        "sales_shipment_ship",
        "sales_allocation_delete",
    ]
    object_id: StockId


SalesChange = (
    SalesOrderCreate
    | SalesOrderUpdate
    | SalesLineCreate
    | SalesLineUpdate
    | SalesShipmentCreate
    | SalesShipmentUpdate
    | SalesAllocate
    | SalesObjectAction
)
