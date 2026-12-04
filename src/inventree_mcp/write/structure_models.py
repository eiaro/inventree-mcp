"""Strict inputs and results for category and parameter structure management."""

from __future__ import annotations

from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_serializer, model_validator

from inventree_mcp.write.build_models import (
    BuildAllocate,
    BuildCancel,
    BuildCreate,
    BuildFinish,
    BuildHold,
    BuildIssue,
    BuildOrderDelete,
    BuildOutputComplete,
    BuildOutputCreate,
    BuildState,
    BuildUnallocate,
    BuildUpdate,
)
from inventree_mcp.write.purchase_models import (
    CurrencyCode,
    PurchaseLineCreate,
    PurchaseLineDelete,
    PurchaseLineUpdate,
    PurchaseOrderCancel,
    PurchaseOrderComplete,
    PurchaseOrderCreate,
    PurchaseOrderDelete,
    PurchaseOrderHold,
    PurchaseOrderIssue,
    PurchaseOrderReceive,
    PurchaseOrderUpdate,
    PurchaseState,
    UnitPrice,
)
from inventree_mcp.write.sales_models import SalesChange
from inventree_mcp.write.stock_models import (
    StockAdd,
    StockChangeStatus,
    StockCount,
    StockItemCreate,
    StockItemDelete,
    StockItemUpdate,
    StockLocationCreate,
    StockLocationDelete,
    StockLocationUpdate,
    StockRemove,
    StockState,
    StockTransfer,
)

ObjectId = Annotated[int, Field(gt=0, le=2_147_483_647)]
Name = Annotated[str, Field(min_length=1, max_length=100, pattern=r"\S")]
EntryText = Annotated[str, Field(min_length=1, max_length=255, pattern=r"\S")]
Description = Annotated[str, Field(max_length=250)]

type Scalar = str | int | bool | None


class StructureInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


# Defaults allow omission in PATCH. Only explicitly supplied fields are sent, including null
# on nullable relationships and empty strings on fields that can be cleared.
class CategoryPatch(StructureInput):
    name: Name = ""
    description: Description = ""
    parent: ObjectId | None = None
    structural: bool = False


class CategoryCreateBody(CategoryPatch):
    name: Name = Field()


class CategoryDeleteBody(StructureInput):
    delete_child_categories: Literal[False] = False
    delete_parts: Literal[False] = False


class EmptyDeleteBody(StructureInput):
    pass


class TemplatePatch(StructureInput):
    name: Name = ""
    units: Annotated[str, Field(max_length=25)] = ""
    description: Description = ""
    choices: Annotated[str, Field(max_length=5000)] = ""
    checkbox: bool = False
    enabled: bool = True
    unique: int = Field(0, ge=0, le=2)
    model_type: (
        Annotated[str, Field(max_length=100, pattern=r"^[a-z0-9_]+\.[a-z0-9_]+$")] | None
    ) = None
    selectionlist: ObjectId | None = None


class TemplateCreateBody(TemplatePatch):
    name: Name = Field()


class AssignmentPatch(StructureInput):
    default_value: str = Field("", max_length=500)


class AssignmentCreateBody(AssignmentPatch):
    category: ObjectId
    template: ObjectId


class SelectionListPatch(StructureInput):
    name: Name = ""
    description: Description = ""
    active: bool = True
    locked: bool = False


class SelectionListCreateBody(SelectionListPatch):
    name: Name = Field()


class EntryPatch(StructureInput):
    value: EntryText = ""
    label: EntryText = ""
    description: Description = ""
    active: bool = True


class EntryCreateFields(EntryPatch):
    value: EntryText = Field()
    label: EntryText = Field()


class EntryCreateBody(EntryCreateFields):
    list: ObjectId


Url = Annotated[str, Field(max_length=2000, pattern=r"^(https?://[^\x00-\x20\x7f]+)?$")]
Identifier = Annotated[
    str,
    Field(
        min_length=1,
        max_length=100,
        pattern=r"^[^\x00-\x20\x7f](?:[^\x00-\x1f\x7f]*[^\x00-\x20\x7f])?$",
    ),
]


# Companies and company parts (InvenTree 1.7.4, API 570: Company, ManufacturerPart,
# SupplierPart). Permanent company deletion is a separate ``company_delete`` action: the
# company must be inactive, at most two per plan, with its dependencies disclosed at plan time
# (``write/sourcing.py``, ``write/structure.py``). Datasheets are attachments in InvenTree
# 1.x, not a field.
class CompanyPatch(StructureInput):
    name: Name = ""
    description: Annotated[str, Field(max_length=500)] = ""
    website: Url = ""
    link: Url = ""
    active: bool = True
    is_manufacturer: bool = False
    is_supplier: bool = False
    is_customer: bool = False


class CompanyCreateBody(CompanyPatch):
    name: Name = Field()

    @model_validator(mode="before")
    @classmethod
    def include_defaults(cls, value: object) -> object:
        if isinstance(value, dict):
            return {
                "description": "",
                "website": "",
                "link": "",
                "active": True,
                "is_manufacturer": False,
                "is_supplier": False,
                "is_customer": False,
                **value,
            }
        return value


class ManufacturerPartPatch(StructureInput):
    part: ObjectId = 1
    manufacturer: ObjectId = 1
    MPN: Identifier = ""
    description: Description = ""
    link: Url = ""


class ManufacturerPartCreateBody(ManufacturerPartPatch):
    part: ObjectId = Field()
    manufacturer: ObjectId = Field()
    MPN: Identifier = Field()


class SupplierPartPatch(StructureInput):
    part: ObjectId = 1
    supplier: ObjectId = 1
    SKU: Identifier = ""
    manufacturer_part: ObjectId | None = None
    description: Description = ""
    link: Url = ""
    active: bool = True


class SupplierPartCreateBody(SupplierPartPatch):
    part: ObjectId = Field()
    supplier: ObjectId = Field()
    SKU: Identifier = Field()


# Supplier price breaks (InvenTree 1.7.4, API 570: SupplierPriceBreak). The native quantity
# threshold has 15 digits with 5 decimal places and a minimum of 1; it is refused here rather
# than rounded.
# The unit price is native money (6 decimal places); null means no price, unlike "0". Each
# supplier part may have one price break per quantity (unique_together part, quantity).
PriceBreakQuantity = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,9}(\.[0-9]{1,5})?$")]


class PriceBreakPatch(StructureInput):
    quantity: PriceBreakQuantity = "1"
    price: UnitPrice | None = None
    price_currency: CurrencyCode = "USD"


class SupplierPriceBreakPatch(PriceBreakPatch):
    # InvenTree runs model validation on create and update. PriceBreak.price
    # permits database NULL but has blank=False, so explicit null fails.
    price: UnitPrice = "0"


class PriceBreakCreateBody(SupplierPriceBreakPatch):
    part: ObjectId = Field(description="The supplier part.")
    quantity: PriceBreakQuantity = Field()
    price: UnitPrice = Field()
    price_currency: CurrencyCode = Field()


# Bills of materials (InvenTree 1.7.4, API 570: BomItem, BomItemSubstitute). Quantities are decimal
# strings. `validated` (BOM validation) is deliberately not writable here.
Quantity = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,11})(\.[0-9]{1,8})?$")]


class BomItemPatch(StructureInput):
    sub_part: ObjectId = 1
    quantity: Quantity = "1"
    piece_count: Annotated[int, Field(ge=1, le=1_000_000)] = 1
    reference: Annotated[str, Field(max_length=5000, pattern=r"^[^\x00-\x1f\x7f]*$")] = ""
    note: Annotated[str, Field(max_length=500, pattern=r"^[^\x00-\x1f\x7f]*$")] = ""
    optional: bool = False
    consumable: bool = False
    allow_variants: bool = False
    inherited: bool = False
    setup_quantity: Quantity = "0"
    attrition: Quantity = "0"
    rounding_multiple: Quantity | None = None


class BomItemCreateBody(BomItemPatch):
    part: ObjectId = Field()
    sub_part: ObjectId = Field()


class BomSubstitutePatch(StructureInput):
    part: ObjectId = 1


class BomSubstituteCreateBody(BomSubstitutePatch):
    bom_item: ObjectId = Field()
    part: ObjectId = Field()


class StructureAction(StructureInput):
    @model_validator(mode="after")
    def validate_patch(self) -> StructureAction:
        # All update actions have a changes payload. Deletion has no caller-controlled body.
        changes = getattr(self, "changes", None)
        if isinstance(changes, BaseModel) and not changes.model_fields_set:
            raise ValueError("an update must specify at least one field")
        return self


class PartDelete(StructureAction):
    action: Literal["part_delete"]
    object_id: ObjectId


class CategoryCreate(StructureAction):
    action: Literal["category_create"]
    fields: CategoryCreateBody


class CategoryUpdate(StructureAction):
    action: Literal["category_update"]
    object_id: ObjectId
    changes: CategoryPatch


class CategoryDelete(StructureAction):
    action: Literal["category_delete"]
    object_id: ObjectId


class TemplateCreate(StructureAction):
    action: Literal["template_create"]
    fields: TemplateCreateBody


class TemplateUpdate(StructureAction):
    action: Literal["template_update"]
    object_id: ObjectId
    changes: TemplatePatch


class TemplateDelete(StructureAction):
    action: Literal["template_delete"]
    object_id: ObjectId


class AssignmentCreate(StructureAction):
    action: Literal["assignment_create"]
    fields: AssignmentCreateBody


class AssignmentUpdate(StructureAction):
    action: Literal["assignment_update"]
    object_id: ObjectId
    changes: AssignmentPatch


class AssignmentDelete(StructureAction):
    action: Literal["assignment_delete"]
    object_id: ObjectId


class SelectionListCreate(StructureAction):
    action: Literal["selection_list_create"]
    fields: SelectionListCreateBody


class SelectionListUpdate(StructureAction):
    action: Literal["selection_list_update"]
    object_id: ObjectId
    changes: SelectionListPatch


class SelectionEntryCreate(StructureAction):
    action: Literal["selection_entry_create"]
    list_id: ObjectId
    fields: EntryCreateFields


class SelectionEntryUpdate(StructureAction):
    action: Literal["selection_entry_update"]
    list_id: ObjectId
    object_id: ObjectId
    changes: EntryPatch


class SelectionEntryDelete(StructureAction):
    action: Literal["selection_entry_delete"]
    list_id: ObjectId
    object_id: ObjectId


class CompanyCreate(StructureAction):
    action: Literal["company_create"]
    fields: CompanyCreateBody


class CompanyUpdate(StructureAction):
    action: Literal["company_update"]
    object_id: ObjectId
    changes: CompanyPatch


#: Dependency counts in a company deletion snapshot (``sourcing.COMPANY_DEPENDENCY_FILTERS``).
COMPANY_DEPENDENCIES: Final = (
    "manufacturer_parts",
    "supplier_parts",
    "supplier_price_breaks",
    "contacts",
    "addresses",
    "purchase_orders",
    "sales_orders",
    "return_orders",
    "customer_stock_items",
)


class CompanyDelete(StructureAction):
    action: Literal["company_delete"]
    object_id: ObjectId


class ManufacturerPartCreate(StructureAction):
    action: Literal["manufacturer_part_create"]
    fields: ManufacturerPartCreateBody


class ManufacturerPartUpdate(StructureAction):
    action: Literal["manufacturer_part_update"]
    object_id: ObjectId
    changes: ManufacturerPartPatch


class ManufacturerPartDelete(StructureAction):
    action: Literal["manufacturer_part_delete"]
    object_id: ObjectId


class SupplierPartCreate(StructureAction):
    action: Literal["supplier_part_create"]
    fields: SupplierPartCreateBody


class SupplierPartUpdate(StructureAction):
    action: Literal["supplier_part_update"]
    object_id: ObjectId
    changes: SupplierPartPatch


class SupplierPartDelete(StructureAction):
    action: Literal["supplier_part_delete"]
    object_id: ObjectId


class SupplierPriceBreakCreate(StructureAction):
    action: Literal["supplier_price_break_create"]
    fields: PriceBreakCreateBody


class SupplierPriceBreakUpdate(StructureAction):
    action: Literal["supplier_price_break_update"]
    object_id: ObjectId
    changes: SupplierPriceBreakPatch


class SupplierPriceBreakDelete(StructureAction):
    action: Literal["supplier_price_break_delete"]
    object_id: ObjectId


class PartPriceCreateBody(PriceBreakPatch):
    part: ObjectId
    quantity: PriceBreakQuantity = Field()
    price: UnitPrice = Field()
    price_currency: CurrencyCode = Field()


class PartPriceCreate(StructureAction):
    action: Literal["internal_price_create", "sale_price_create"]
    fields: PartPriceCreateBody


class PartPriceUpdate(StructureAction):
    action: Literal["internal_price_update", "sale_price_update"]
    object_id: ObjectId
    changes: PriceBreakPatch


class PartPriceDelete(StructureAction):
    action: Literal["internal_price_delete", "sale_price_delete"]
    object_id: ObjectId


class BomItemCreate(StructureAction):
    action: Literal["bom_item_create"]
    fields: BomItemCreateBody


class BomItemUpdate(StructureAction):
    action: Literal["bom_item_update"]
    object_id: ObjectId
    changes: BomItemPatch


class BomItemDelete(StructureAction):
    action: Literal["bom_item_delete"]
    object_id: ObjectId


class BomSubstituteCreate(StructureAction):
    action: Literal["bom_substitute_create"]
    fields: BomSubstituteCreateBody


class BomSubstituteUpdate(StructureAction):
    action: Literal["bom_substitute_update"]
    object_id: ObjectId
    changes: BomSubstitutePatch


class BomSubstituteDelete(StructureAction):
    action: Literal["bom_substitute_delete"]
    object_id: ObjectId


StructureChange = Annotated[
    PartDelete
    | CategoryCreate
    | CategoryUpdate
    | CategoryDelete
    | TemplateCreate
    | TemplateUpdate
    | TemplateDelete
    | AssignmentCreate
    | AssignmentUpdate
    | AssignmentDelete
    | SelectionListCreate
    | SelectionListUpdate
    | SelectionEntryCreate
    | SelectionEntryUpdate
    | SelectionEntryDelete
    | CompanyCreate
    | CompanyUpdate
    | CompanyDelete
    | ManufacturerPartCreate
    | ManufacturerPartUpdate
    | ManufacturerPartDelete
    | SupplierPartCreate
    | SupplierPartUpdate
    | SupplierPartDelete
    | PartPriceCreate
    | PartPriceUpdate
    | PartPriceDelete
    | SupplierPriceBreakCreate
    | SupplierPriceBreakUpdate
    | SupplierPriceBreakDelete
    | StockLocationCreate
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
    | BomItemCreate
    | BomItemUpdate
    | BomItemDelete
    | BomSubstituteCreate
    | BomSubstituteUpdate
    | BomSubstituteDelete
    | SalesChange
    | PurchaseOrderCreate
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
    | BuildCreate
    | BuildUpdate
    | BuildIssue
    | BuildHold
    | BuildCancel
    | BuildOrderDelete
    | BuildFinish
    | BuildAllocate
    | BuildUnallocate
    | BuildOutputCreate
    | BuildOutputComplete,
    Field(discriminator="action"),
]


class BomBuildDependencies(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    active_build_ids: tuple[int, ...]
    historical_build_ids: tuple[int, ...]
    complete: bool = Field(description="Whether both dependency lists were fully retrieved.")


class StructureStep(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    index: int
    change: StructureChange
    before: dict[str, Scalar] | None
    build_dependencies: BomBuildDependencies | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_serializer("change")
    def serialize_change(self, change: StructureChange) -> dict[str, JsonValue]:
        return change.model_dump(mode="json", exclude_unset=True)


class StructurePlanResult(BaseModel):
    plan_id: str
    digest: str
    operation: Literal["manage_category_structure"]
    expires_in_seconds: int
    summary: str
    steps: list[StructureStep]
    requires_delete_approval: bool
    applied: Literal[False] = False


class StructureOutcome(BaseModel):
    purchase: PurchaseState | None = None
    stock: StockState | None = None
    transferred_stock: StockState | None = None
    build: BuildState | None = None
    index: int
    action: str
    status: Literal[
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
    object_id: int | None = None
    rejected_fields: list[str] = Field(default_factory=list)
    http_status: int | None = None
    error_details: list[str] = Field(default_factory=list)
    list_id: int | None = None
    verified: bool | None = Field(
        default=None,
        description="Whether sourcing, stock, BOM or build read-back matched; null if unavailable.",
    )
    verification_pending: bool = Field(
        default=False,
        description=(
            "InvenTree accepted the action but its background task had not finished at "
            "read-back. Call verify_write_outcome later; never apply the plan again."
        ),
    )
    ipn: str | None = Field(
        default=None,
        description="create_part re-checks only: the part's IPN as read back (null if none yet).",
    )


class StructureApplyResult(BaseModel):
    plan_id: str
    digest: str
    approval: Literal["client_confirmation", "client_tool_approval_only"]
    completed: bool
    steps: list[StructureOutcome]


class StructureVerifyResult(BaseModel):
    plan_id: str
    digest: str
    all_verified: bool = Field(
        description="Every previously pending step is now verified. Later steps that were "
        "not attempted stay unapplied."
    )
    steps: list[StructureOutcome]
