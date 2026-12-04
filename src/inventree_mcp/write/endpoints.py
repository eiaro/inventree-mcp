"""The mutation allowlist, separate from the GET-only read allowlist.

Endpoint verification and outstanding limitations are recorded in docs/security.md.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from inventree_mcp.errors import SecurityPolicyError
from inventree_mcp.write.build_models import (
    BuildAllocateBody,
    BuildCancelBody,
    BuildCreateBody,
    BuildFinishBody,
    BuildOutputCompleteBody,
    BuildOutputCreateBody,
    BuildPatch,
    BuildUnallocateBody,
)
from inventree_mcp.write.purchase_models import (
    PurchaseCompleteBody,
    PurchaseLineCreateBody,
    PurchaseLineUpdateBody,
    PurchaseOrderCreateBody,
    PurchaseOrderPatch,
    PurchaseReceiveBody,
    PurchaseTransitionBody,
)
from inventree_mcp.write.sales_models import (
    SalesAllocateBody,
    SalesCompleteBody,
    SalesEmptyBody,
    SalesLineCreateBody,
    SalesLinePatch,
    SalesOrderCreateBody,
    SalesOrderPatch,
    SalesShipmentCreateBody,
    SalesShipmentPatch,
)
from inventree_mcp.write.stock_models import (
    AdjustmentBody,
    StatusBody,
    StockItemCreateBody,
    StockItemPatch,
    StockLocationCreateBody,
    StockLocationDeleteBody,
    StockLocationPatch,
    TransferBody,
)
from inventree_mcp.write.structure_models import (
    AssignmentCreateBody,
    AssignmentPatch,
    BomItemCreateBody,
    BomItemPatch,
    BomSubstituteCreateBody,
    BomSubstitutePatch,
    CategoryCreateBody,
    CategoryDeleteBody,
    CategoryPatch,
    CompanyCreateBody,
    CompanyPatch,
    EmptyDeleteBody,
    EntryCreateBody,
    EntryPatch,
    ManufacturerPartCreateBody,
    ManufacturerPartPatch,
    PartPriceCreateBody,
    PriceBreakCreateBody,
    PriceBreakPatch,
    SelectionListCreateBody,
    SelectionListPatch,
    SupplierPartCreateBody,
    SupplierPartPatch,
    SupplierPriceBreakPatch,
    TemplateCreateBody,
    TemplatePatch,
)

__all__ = [
    "MutationEndpoint",
    "MutationSpec",
    "ParameterCreateBody",
    "ParameterUpdateBody",
    "PartCreateBody",
    "PartUpdateBody",
]


class ParameterCreateBody(BaseModel):
    """``POST /api/parameter/`` body (InvenTree 1.7.4 ``ParameterSerializer``).

    ``model_type`` is fixed to parts. Read-only server fields (``updated``, ``updated_by``)
    and anything else cannot be sent (``extra="forbid"``).
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    template: int = Field(gt=0)
    model_type: Literal["part.part"] = "part.part"
    model_id: int = Field(gt=0)
    data: str = Field(min_length=1, max_length=500)


class ParameterUpdateBody(BaseModel):
    """``PATCH /api/parameter/{id}/`` body: the value only (template and target are fixed)."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    data: str = Field(min_length=1, max_length=500)


class PartUpdateBody(BaseModel):
    """``PATCH /api/part/{id}/`` body: the supported subset of ``PartSerializer`` (1.7.4).

    Only fields that were set are sent (``exclude_unset``). ``category`` may be ``null`` to
    remove the category. Supplier, manufacturer, stock, BOM and pricing fields are absent.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=250)
    IPN: str | None = Field(default=None, max_length=100)
    revision: str | None = Field(default=None, max_length=100)
    keywords: str | None = Field(default=None, max_length=250)
    units: str | None = Field(default=None, max_length=20)
    category: int | None = Field(default=None, gt=0)
    active: bool | None = None
    assembly: bool | None = None
    component: bool | None = None
    purchaseable: bool | None = None
    salable: bool | None = None
    trackable: bool | None = None
    testable: bool | None = None
    virtual: bool | None = None
    is_template: bool | None = None
    variant_of: int | None = Field(default=None, gt=0, le=2_147_483_647)


class PartCreateBody(PartUpdateBody):
    """``POST /api/part/`` body: the same fields; ``name`` is checked before planning."""


@dataclass(frozen=True, slots=True)
class MutationSpec:
    method: Literal["POST", "PATCH", "DELETE"]
    path: str
    body: type[BaseModel] | None

    def resolve(self, object_id: int | None, list_id: int | None) -> str:
        path = self.path
        for placeholder, value in (("{id}", object_id), ("{list_id}", list_id)):
            if placeholder in path:
                if type(value) is not int or not 1 <= value <= 2_147_483_647:
                    raise SecurityPolicyError("the endpoint identifier must be a positive integer")
                path = path.replace(placeholder, str(value))
            elif value is not None:
                raise SecurityPolicyError("this endpoint does not take that identifier")
        return path


class MutationEndpoint(Enum):
    SALES_ORDER_CREATE = MutationSpec("POST", "/api/order/so/", SalesOrderCreateBody)
    SALES_ORDER_UPDATE = MutationSpec("PATCH", "/api/order/so/{id}/", SalesOrderPatch)
    SALES_ORDER_DELETE = MutationSpec("DELETE", "/api/order/so/{id}/", SalesEmptyBody)
    SALES_LINE_CREATE = MutationSpec("POST", "/api/order/so-line/", SalesLineCreateBody)
    SALES_LINE_UPDATE = MutationSpec("PATCH", "/api/order/so-line/{id}/", SalesLinePatch)
    SALES_LINE_DELETE = MutationSpec("DELETE", "/api/order/so-line/{id}/", SalesEmptyBody)
    SALES_SHIPMENT_CREATE = MutationSpec("POST", "/api/order/so/shipment/", SalesShipmentCreateBody)
    SALES_SHIPMENT_UPDATE = MutationSpec(
        "PATCH", "/api/order/so/shipment/{id}/", SalesShipmentPatch
    )
    SALES_SHIPMENT_DELETE = MutationSpec("DELETE", "/api/order/so/shipment/{id}/", SalesEmptyBody)
    SALES_ORDER_ISSUE = MutationSpec("POST", "/api/order/so/{id}/issue/", SalesEmptyBody)
    SALES_ORDER_HOLD = MutationSpec("POST", "/api/order/so/{id}/hold/", SalesEmptyBody)
    SALES_ORDER_CANCEL = MutationSpec("POST", "/api/order/so/{id}/cancel/", SalesEmptyBody)
    SALES_ORDER_COMPLETE = MutationSpec("POST", "/api/order/so/{id}/complete/", SalesCompleteBody)
    SALES_ORDER_ALLOCATE = MutationSpec("POST", "/api/order/so/{id}/allocate/", SalesAllocateBody)
    SALES_SHIPMENT_SHIP = MutationSpec("POST", "/api/order/so/shipment/{id}/ship/", SalesEmptyBody)
    SALES_ALLOCATION_DELETE = MutationSpec(
        "DELETE", "/api/order/so-allocation/{id}/", SalesEmptyBody
    )
    PURCHASE_ORDER_CREATE = MutationSpec("POST", "/api/order/po/", PurchaseOrderCreateBody)
    PURCHASE_ORDER_UPDATE = MutationSpec("PATCH", "/api/order/po/{id}/", PurchaseOrderPatch)
    PURCHASE_ORDER_DELETE = MutationSpec("DELETE", "/api/order/po/{id}/", PurchaseTransitionBody)
    PURCHASE_LINE_CREATE = MutationSpec("POST", "/api/order/po-line/", PurchaseLineCreateBody)
    PURCHASE_LINE_UPDATE = MutationSpec("PATCH", "/api/order/po-line/{id}/", PurchaseLineUpdateBody)
    PURCHASE_LINE_DELETE = MutationSpec(
        "DELETE", "/api/order/po-line/{id}/", PurchaseTransitionBody
    )
    PURCHASE_ORDER_ISSUE = MutationSpec("POST", "/api/order/po/{id}/issue/", PurchaseTransitionBody)
    PURCHASE_ORDER_HOLD = MutationSpec("POST", "/api/order/po/{id}/hold/", PurchaseTransitionBody)
    PURCHASE_ORDER_CANCEL = MutationSpec(
        "POST", "/api/order/po/{id}/cancel/", PurchaseTransitionBody
    )
    PURCHASE_ORDER_COMPLETE = MutationSpec(
        "POST", "/api/order/po/{id}/complete/", PurchaseCompleteBody
    )
    PURCHASE_ORDER_RECEIVE = MutationSpec(
        "POST", "/api/order/po/{id}/receive/", PurchaseReceiveBody
    )

    STOCK_LOCATION_CREATE = MutationSpec("POST", "/api/stock/location/", StockLocationCreateBody)
    STOCK_LOCATION_UPDATE = MutationSpec("PATCH", "/api/stock/location/{id}/", StockLocationPatch)
    STOCK_LOCATION_DELETE = MutationSpec(
        "DELETE", "/api/stock/location/{id}/", StockLocationDeleteBody
    )
    STOCK_ITEM_CREATE = MutationSpec("POST", "/api/stock/", StockItemCreateBody)
    STOCK_ITEM_UPDATE = MutationSpec("PATCH", "/api/stock/{id}/", StockItemPatch)
    # Stock items: StockDetail (RetrieveUpdateDestroyAPI) DELETE 204 at 1.7.4 calls
    # StockItem.delete(), which only refuses serialized items and does not apply can_delete().
    # Plan preconditions therefore enforce the dependency checks. Pending live verification.
    STOCK_ITEM_DELETE = MutationSpec("DELETE", "/api/stock/{id}/", EmptyDeleteBody)
    STOCK_ADD = MutationSpec("POST", "/api/stock/add/", AdjustmentBody)
    STOCK_REMOVE = MutationSpec("POST", "/api/stock/remove/", AdjustmentBody)
    STOCK_COUNT = MutationSpec("POST", "/api/stock/count/", AdjustmentBody)
    STOCK_TRANSFER = MutationSpec("POST", "/api/stock/transfer/", TransferBody)
    STOCK_CHANGE_STATUS = MutationSpec("POST", "/api/stock/change_status/", StatusBody)

    # common/api.py ParameterList (ListCreateAPI) and common/serializers.py ParameterSerializer
    # at 1.7.4; permission: 'change' on the linked part (check_model_change_permission).
    # Live-verified on the local 1.7.4 test instance: 201 created; 400 with field errors for
    # an invalid choice or unit; 400 non_field_errors for a duplicate; 403 without 'change'.
    PARAMETER_CREATE = MutationSpec("POST", "/api/parameter/", ParameterCreateBody)
    CATEGORY_CREATE = MutationSpec("POST", "/api/part/category/", CategoryCreateBody)
    CATEGORY_UPDATE = MutationSpec("PATCH", "/api/part/category/{id}/", CategoryPatch)
    CATEGORY_DELETE = MutationSpec("DELETE", "/api/part/category/{id}/", CategoryDeleteBody)
    TEMPLATE_CREATE = MutationSpec("POST", "/api/parameter/template/", TemplateCreateBody)
    TEMPLATE_UPDATE = MutationSpec("PATCH", "/api/parameter/template/{id}/", TemplatePatch)
    TEMPLATE_DELETE = MutationSpec("DELETE", "/api/parameter/template/{id}/", EmptyDeleteBody)
    ASSIGNMENT_CREATE = MutationSpec("POST", "/api/part/category/parameters/", AssignmentCreateBody)
    ASSIGNMENT_UPDATE = MutationSpec(
        "PATCH", "/api/part/category/parameters/{id}/", AssignmentPatch
    )
    ASSIGNMENT_DELETE = MutationSpec(
        "DELETE", "/api/part/category/parameters/{id}/", EmptyDeleteBody
    )
    SELECTION_LIST_CREATE = MutationSpec("POST", "/api/selection/", SelectionListCreateBody)
    SELECTION_LIST_UPDATE = MutationSpec("PATCH", "/api/selection/{id}/", SelectionListPatch)
    SELECTION_ENTRY_CREATE = MutationSpec(
        "POST", "/api/selection/{list_id}/entry/", EntryCreateBody
    )
    SELECTION_ENTRY_UPDATE = MutationSpec(
        "PATCH", "/api/selection/{list_id}/entry/{id}/", EntryPatch
    )
    SELECTION_ENTRY_DELETE = MutationSpec(
        "DELETE", "/api/selection/{list_id}/entry/{id}/", EmptyDeleteBody
    )
    # Part parameter values: ParameterDetail (RetrieveUpdateDestroyAPI) at 1.7.4: PATCH 200,
    # DELETE 204, same permission rule as the list. Pending live verification.
    PARAMETER_UPDATE = MutationSpec("PATCH", "/api/parameter/{id}/", ParameterUpdateBody)
    PARAMETER_DELETE = MutationSpec("DELETE", "/api/parameter/{id}/", None)
    # Parts: part/api.py PartList (ListCreateAPI, POST 201) and PartDetail
    # (RetrieveUpdateDestroyAPI, PATCH 200); PartSerializer; 'part' role add/change.
    # PartDetail also supports native DELETE.
    PART_CREATE = MutationSpec("POST", "/api/part/", PartCreateBody)
    PART_UPDATE = MutationSpec("PATCH", "/api/part/{id}/", PartUpdateBody)
    PART_DELETE = MutationSpec("DELETE", "/api/part/{id}/", EmptyDeleteBody)
    # Companies: company/api.py CompanyList (POST 201), CompanyDetail (PATCH 200) and the
    # ManufacturerPart and SupplierPart list/detail views (POST 201, PATCH 200, DELETE 204) at
    # 1.7.4, per the API v570 schema. CompanyDetail (RetrieveUpdateDestroyAPI) also supports
    # native DELETE. Pending live verification.
    COMPANY_CREATE = MutationSpec("POST", "/api/company/", CompanyCreateBody)
    COMPANY_UPDATE = MutationSpec("PATCH", "/api/company/{id}/", CompanyPatch)
    COMPANY_DELETE = MutationSpec("DELETE", "/api/company/{id}/", EmptyDeleteBody)
    MANUFACTURER_PART_CREATE = MutationSpec(
        "POST", "/api/company/part/manufacturer/", ManufacturerPartCreateBody
    )
    MANUFACTURER_PART_UPDATE = MutationSpec(
        "PATCH", "/api/company/part/manufacturer/{id}/", ManufacturerPartPatch
    )
    MANUFACTURER_PART_DELETE = MutationSpec(
        "DELETE", "/api/company/part/manufacturer/{id}/", EmptyDeleteBody
    )
    SUPPLIER_PART_CREATE = MutationSpec("POST", "/api/company/part/", SupplierPartCreateBody)
    SUPPLIER_PART_UPDATE = MutationSpec("PATCH", "/api/company/part/{id}/", SupplierPartPatch)
    SUPPLIER_PART_DELETE = MutationSpec("DELETE", "/api/company/part/{id}/", EmptyDeleteBody)
    # Internal and sale price breaks: pricing/api.py price views at InvenTree 1.7.4.
    INTERNAL_PRICE_CREATE = MutationSpec(
        "POST", "/api/pricing/internal-price/", PartPriceCreateBody
    )
    INTERNAL_PRICE_UPDATE = MutationSpec(
        "PATCH", "/api/pricing/internal-price/{id}/", PriceBreakPatch
    )
    INTERNAL_PRICE_DELETE = MutationSpec(
        "DELETE", "/api/pricing/internal-price/{id}/", EmptyDeleteBody
    )
    SALE_PRICE_CREATE = MutationSpec("POST", "/api/pricing/sale-price/", PartPriceCreateBody)
    SALE_PRICE_UPDATE = MutationSpec("PATCH", "/api/pricing/sale-price/{id}/", PriceBreakPatch)
    SALE_PRICE_DELETE = MutationSpec("DELETE", "/api/pricing/sale-price/{id}/", EmptyDeleteBody)
    # Supplier price breaks: SupplierPriceBreakList and SupplierPriceBreakDetail at InvenTree 1.7.4.
    # SupplierPriceBreakSerializer. Pending live verification.
    SUPPLIER_PRICE_BREAK_CREATE = MutationSpec(
        "POST", "/api/company/price-break/", PriceBreakCreateBody
    )
    SUPPLIER_PRICE_BREAK_UPDATE = MutationSpec(
        "PATCH", "/api/company/price-break/{id}/", SupplierPriceBreakPatch
    )
    SUPPLIER_PRICE_BREAK_DELETE = MutationSpec(
        "DELETE", "/api/company/price-break/{id}/", EmptyDeleteBody
    )
    # Bills of materials: BomList (POST 201), BomDetail (PATCH 200, DELETE 204) and the
    # BomItemSubstitute list and detail views, per the API v570 schema. Pending live verification.
    # `validated` is never sent: BOM validation is not changed by this server.
    BOM_ITEM_CREATE = MutationSpec("POST", "/api/bom/", BomItemCreateBody)
    BOM_ITEM_UPDATE = MutationSpec("PATCH", "/api/bom/{id}/", BomItemPatch)
    BOM_ITEM_DELETE = MutationSpec("DELETE", "/api/bom/{id}/", EmptyDeleteBody)
    BOM_SUBSTITUTE_CREATE = MutationSpec("POST", "/api/bom/substitute/", BomSubstituteCreateBody)
    BOM_SUBSTITUTE_UPDATE = MutationSpec("PATCH", "/api/bom/substitute/{id}/", BomSubstitutePatch)
    BOM_SUBSTITUTE_DELETE = MutationSpec("DELETE", "/api/bom/substitute/{id}/", EmptyDeleteBody)
    # Build orders: BuildList (POST 201), BuildDetail (PATCH 200) and the native action views at
    # 1.7.4 (build/api.py), per the API v570 schema: issue, hold, cancel and finish (201), allocate
    # and unallocate (201), create-output (201, a list of the new outputs) and complete (200,
    # TaskDetail: it may run in the background). Build deletion, output deletion and scrapping,
    # consume and auto-allocate are deliberately not allowlisted. Pending live verification.
    BUILD_CREATE = MutationSpec("POST", "/api/build/", BuildCreateBody)
    BUILD_UPDATE = MutationSpec("PATCH", "/api/build/{id}/", BuildPatch)
    BUILD_ISSUE = MutationSpec("POST", "/api/build/{id}/issue/", None)
    BUILD_HOLD = MutationSpec("POST", "/api/build/{id}/hold/", None)
    BUILD_CANCEL = MutationSpec("POST", "/api/build/{id}/cancel/", BuildCancelBody)
    BUILD_ORDER_DELETE = MutationSpec("DELETE", "/api/build/{id}/", None)
    BUILD_FINISH = MutationSpec("POST", "/api/build/{id}/finish/", BuildFinishBody)
    BUILD_ALLOCATE = MutationSpec("POST", "/api/build/{id}/allocate/", BuildAllocateBody)
    BUILD_UNALLOCATE = MutationSpec("POST", "/api/build/{id}/unallocate/", BuildUnallocateBody)
    BUILD_OUTPUT_CREATE = MutationSpec(
        "POST", "/api/build/{id}/create-output/", BuildOutputCreateBody
    )
    BUILD_OUTPUT_COMPLETE = MutationSpec(
        "POST", "/api/build/{id}/complete/", BuildOutputCompleteBody
    )
