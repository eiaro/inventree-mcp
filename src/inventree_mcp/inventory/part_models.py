"""Public output models of the part, stock and audit tools.

Quantities are :data:`DecimalString` (ADR-0010). Every stock figure is named after what it is
and described with InvenTree 1.7.4's definition: none is "available" or "usable".
"""

from __future__ import annotations

from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from inventree_mcp.inventory.decimals import DecimalString
from inventree_mcp.inventory.models import CategoryRef, ParameterTemplate, Retrieval

__all__ = [
    "Part",
    "PartDetail",
    "PartParameter",
    "PartParametersResult",
    "PartRequirements",
    "PartSearchResult",
    "PartStockResult",
    "SelectionList",
    "StockItem",
    "StockLocation",
    "StockLocationListResult",
    "StockSummary",
    "TemplateAssignment",
    "TemplateAssignmentsResult",
]

_CONFIG = ConfigDict(frozen=True, extra="forbid")


class PartRequirements(BaseModel):
    """InvenTree's native requirements for one part. Null means unavailable."""

    model_config = _CONFIG

    part_id: int
    complete: bool = Field(description="All native quantities were available.")
    total_stock: DecimalString | None
    unallocated_stock: DecimalString | None = Field(description="Native available_stock.")
    can_build: DecimalString | None
    ordering: DecimalString | None = Field(description="Inbound quantity on purchase orders.")
    building: DecimalString | None = Field(description="Quantity currently in production.")
    scheduled_to_build: DecimalString | None
    required_for_build_orders: DecimalString | None
    allocated_to_build_orders: DecimalString | None
    required_for_sales_orders: DecimalString | None
    allocated_to_sales_orders: DecimalString | None


#: Fixed definitions, published with every stock summary.
STOCK_DEFINITIONS: Final = (
    "in_stock: quantity of this exact part in stock items that InvenTree counts as in stock: "
    "quantity > 0; not assigned to a sales order, installed in another item, sent to a "
    "customer, consumed or in production; status OK, Attention, Damaged or Returned. It "
    "includes expired stock and stock in external locations.",
    "variant_stock: the same for variants of this part (template parts only).",
    "total_in_stock: in_stock + variant_stock.",
    "external_stock: the part of in_stock held in locations marked external.",
    "allocated_to_build_orders / allocated_to_sales_orders: allocations to open orders.",
    "unallocated_stock: max(0, total_in_stock - sales-order allocations - build-order "
    "allocations); transfer-order allocations are not subtracted. It still includes "
    "damaged, expired and external stock: it is NOT usable or available stock.",
    "on_order: quantity on open purchase orders. in_production: quantity in open builds.",
)


# ------------------------------------------------------------------------------ parts


class StockSummary(BaseModel):
    """InvenTree's part-level stock figures, as computed upstream (decimal strings)."""

    model_config = _CONFIG

    in_stock: DecimalString | None
    variant_stock: DecimalString | None
    total_in_stock: DecimalString | None
    external_stock: DecimalString | None
    allocated_to_build_orders: DecimalString | None
    allocated_to_sales_orders: DecimalString | None
    unallocated_stock: DecimalString | None
    on_order: DecimalString | None
    in_production: DecimalString | None
    definitions: tuple[str, ...] = Field(description="What each figure means (fixed text).")


class PartFlags(BaseModel):
    model_config = _CONFIG

    active: bool
    assembly: bool
    component: bool
    purchaseable: bool
    salable: bool
    trackable: bool
    testable: bool
    virtual: bool
    is_template: bool
    locked: bool


class Part(BaseModel):
    model_config = _CONFIG

    part_id: int = Field(description="Stable InvenTree part identifier.")
    name: str
    full_name: str = Field(description="InvenTree's display name (may include IPN/revision).")
    description: str
    ipn: str | None = Field(description="Internal part number; null when not set.")
    revision: str | None
    category: CategoryRef | None = Field(description="Null when the part has no category.")
    units: str | None = Field(description="Units of measure of the part's stock; null if none.")
    flags: PartFlags
    total_in_stock: DecimalString | None = Field(
        description="in_stock + variant_stock as InvenTree reports it; see get_part."
    )
    unallocated_stock: DecimalString | None = Field(
        description="Not usable/available stock; see get_part for the definition."
    )


class PartDetail(Part):
    keywords: str | None
    variant_of: int | None = Field(description="Template part this part is a variant of.")
    minimum_stock: DecimalString | None
    stock_item_count: int | None = Field(description="All stock items of the part (source).")
    stock: StockSummary


class VariantPart(BaseModel):
    model_config = _CONFIG

    part_id: int
    name: str
    ipn: str | None
    variant_of: int | None
    is_template: bool
    active: bool
    assembly: bool


class PartVariants(BaseModel):
    model_config = _CONFIG

    parts: tuple[VariantPart, ...]
    retrieval: Retrieval


class PartSearchResult(BaseModel):
    model_config = _CONFIG

    search: str | None
    ipn: str | None
    category_id: int | None
    include_subcategories: bool
    active: bool | None
    parameter_filters: tuple[str, ...] = Field(
        description="The parameter filters applied, as sent to InvenTree."
    )
    parts: tuple[Part, ...] = Field(description="Ordered by name, then identifier.")
    retrieval: Retrieval


# ------------------------------------------------------------------------- parameters


class PartParameter(BaseModel):
    """A parameter instance attached to the part (a stored value)."""

    model_config = _CONFIG

    parameter_id: int
    template: ParameterTemplate
    stored_value: str = Field(description="The value exactly as stored (text).")
    is_empty: bool = Field(description="The stored value is an empty string.")
    numeric_value: DecimalString | None = Field(
        description=(
            "InvenTree's parsed numeric value, in the template's units when it has units; "
            "null when the value is not numeric. Derived upstream; not a conversion here."
        )
    )
    note: str
    from_category_configuration: bool | None = Field(
        description=(
            "True when the template is an effective assignment of the part's category "
            "(directly or inherited); null when that cannot be determined."
        )
    )


class ExpectedParameter(BaseModel):
    """An effective category assignment the part has no parameter for."""

    model_config = _CONFIG

    template: ParameterTemplate
    source_category: CategoryRef
    default_value: str | None
    copied_on_part_creation: bool = Field(
        description=(
            "False when InvenTree would not copy this template to new parts because the "
            "template requires unique values."
        )
    )


class PartParametersResult(BaseModel):
    model_config = _CONFIG

    part_id: int
    category: CategoryRef | None
    parameters: tuple[PartParameter, ...] = Field(description="Ordered by template.")
    comparison_complete: bool = Field(
        description=(
            "True only when both the part's parameters and the category's assignments were "
            "retrieved completely; only then are absent parameters reported."
        )
    )
    absent_expected_parameters: tuple[ExpectedParameter, ...] | None = Field(
        description=(
            "Effective category templates the part has no parameter for. These are "
            "category defaults, NOT mandatory requirements (InvenTree has no required "
            "parameters). null when the comparison is not complete."
        )
    )
    empty_parameter_ids: tuple[int, ...] = Field(
        description="Parameters that exist but whose stored value is empty."
    )
    parameters_not_from_category: tuple[int, ...] | None = Field(
        description=(
            "Parameters whose template is not an effective category assignment; null when "
            "category assignments were not retrieved completely."
        )
    )
    parameter_retrieval: Retrieval
    category_assignment_retrieval: Retrieval | None


# ------------------------------------------------------------------------------ stock


class StockItem(BaseModel):
    model_config = _CONFIG

    stock_item_id: int
    part_id: int = Field(
        description="May differ from the requested part when variants are included."
    )
    quantity: DecimalString = Field(description="Quantity of this stock item (source).")
    allocated: DecimalString | None = Field(
        description=(
            "Allocated quantity of this item: open sales orders (not shipped), open transfer "
            "orders and build orders (source). Note: it includes transfer-order allocations, "
            "unlike the part-level unallocated_stock."
        )
    )
    in_stock: bool = Field(description="InvenTree counts this item as in stock (see get_part).")
    status: Literal[
        "ok", "attention", "damaged", "destroyed", "rejected", "lost", "quarantined", "returned"
    ]
    status_code: int
    location_id: int | None
    location_path: tuple[str, ...] | None = Field(description="Names from top-level location.")
    serial: str | None
    batch: str | None
    expiry_date: str | None = Field(description="ISO date, as stored.")
    expired: bool | None
    owner_id: int | None


class PartStockResult(BaseModel):
    model_config = _CONFIG

    part_id: int
    include_variants: bool
    in_stock_only: bool
    items: tuple[StockItem, ...]
    quantity_total_of_items: DecimalString | None = Field(
        description=(
            "Sum of 'quantity' over the returned items, only when retrieval is complete and "
            "consistent; null otherwise. It is a sum of item quantities, not usable stock."
        )
    )
    retrieval: Retrieval


class StockLocation(BaseModel):
    model_config = _CONFIG

    location_id: int
    name: str
    description: str
    parent_id: int | None
    location_path: tuple[str, ...]
    location_path_ids: tuple[int, ...]
    hierarchy_level: int
    structural: bool = Field(description="Stock cannot be placed directly in this location.")
    external: bool = Field(description="An external location (its stock counts as external).")
    stock_item_count_including_sublocations: int | None = Field(
        description="All stock items in this location and all below it, of any status."
    )
    sublocation_count_all_levels: int | None


class StockLocationListResult(BaseModel):
    model_config = _CONFIG

    scope: Literal["top_level", "all", "children", "descendants"]
    parent_id: int | None
    search: str | None
    locations: tuple[StockLocation, ...] = Field(description="In tree order.")
    retrieval: Retrieval


# ------------------------------------------------------------------------------ audit


class TemplateAssignment(BaseModel):
    model_config = _CONFIG

    assignment_id: int
    category_id: int
    category_name: str
    category_pathstring: str = Field(
        description="InvenTree's cached path text of the category (may lag after moves)."
    )
    default_value: str | None


class TemplateAssignmentsResult(BaseModel):
    model_config = _CONFIG

    template_id: int
    template: ParameterTemplate = Field(
        description=(
            "The template definition. Present for every existing template, assigned or not; "
            "a template id that does not exist is a not_found error."
        )
    )
    direct_assignments: tuple[TemplateAssignment, ...] = Field(
        description=(
            "Categories the template is assigned to directly. Every subcategory of each of "
            "them inherits it (effective inherited usage); list them with list_categories "
            "(parent_id, include_descendants)."
        )
    )
    assigned_anywhere: bool | None = Field(
        description=(
            "True if any assignment was found; false only if the complete assignment "
            "collection was retrieved and none uses the template; null when retrieval was "
            "incomplete and nothing was found."
        )
    )
    retrieval: Retrieval


class SelectionEntry(BaseModel):
    model_config = _CONFIG

    entry_id: int
    value: str = Field(description="The stored value.")
    label: str = Field(description="The display label.")
    description: str
    active: bool


class SelectionList(BaseModel):
    model_config = _CONFIG

    selection_list_id: int
    name: str
    description: str
    active: bool
    locked: bool
    entry_count: int = Field(description="Number of entries InvenTree reports (source).")
    entries: tuple[SelectionEntry, ...]
    complete: bool = Field(description="All reported entries were returned.")


class ParameterInstance(BaseModel):
    model_config = _CONFIG

    parameter_id: int
    model_type: str
    model_id: int
    part_id: int | None
    template_id: int
    value: str
    numeric_value: DecimalString | None


class ParameterInstancesResult(BaseModel):
    model_config = _CONFIG

    instances: list[ParameterInstance]
    retrieval: Retrieval = Field(
        description="Pagination of the upstream parameter rows before category filtering."
    )
    has_matching_instances: bool | None = Field(
        description="False only for a complete empty result visible to the service account."
    )


class TemplateAssignmentsBatch(BaseModel):
    model_config = _CONFIG

    templates: list[TemplateAssignmentsResult]
