"""Part and stock tools: search_parts, get_part, get_part_parameters, get_part_stock,
list_stock_locations."""

# No ``from __future__ import annotations``: the SDK inspects these signatures for schemas.

from typing import Annotated, Any, Final, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools.base import Tool
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from inventree_mcp.client import MAX_OBJECT_ID
from inventree_mcp.inventory import part_service
from inventree_mcp.inventory.part_models import (
    PartDetail,
    PartParametersResult,
    PartRequirements,
    PartSearchResult,
    PartStockResult,
    PartVariants,
    StockLocationListResult,
)
from inventree_mcp.server import AppContext
from inventree_mcp.tools.common import (
    SEARCH_MAX_LENGTH,
    no_control_characters,
    run_operation,
    strict_tool,
)

__all__ = ["part_requirements_tool", "part_tools", "part_variants_tool"]

PartId = Annotated[int, Field(ge=1, le=MAX_OBJECT_ID, description="InvenTree part identifier.")]
Search = Annotated[
    str | None,
    Field(min_length=1, max_length=SEARCH_MAX_LENGTH),
    AfterValidator(no_control_characters),
]
Limit = Annotated[int, Field(ge=1, le=100, description="Maximum results (1-100).")]
Offset = Annotated[int, Field(ge=0, le=100_000, description="Index of the first result.")]


class ParameterFilterInput(BaseModel):
    """One native InvenTree parameter filter (filter_parametric_data)."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    template_id: Annotated[int, Field(ge=1, le=MAX_OBJECT_ID)]
    operator: Literal["equals", "not_equals", "gt", "gte", "lt", "lte", "contains"] = "equals"
    value: Annotated[
        str, Field(min_length=1, max_length=100), AfterValidator(no_control_characters)
    ]


SEARCH_DESCRIPTION: Final = """\
Find InvenTree parts (read-only). Use it to identify components and to check for possible \
duplicates before creating a part.

- search: free text over name, description, IPN, revision, keywords, category name, \
manufacturer part number (MPN), supplier SKU and tags.
- ipn: exact internal part number.
- category_id with include_subcategories (default true).
- active: only active (true) or inactive (false) parts.
- parameter_filters (up to 5, all must match; parts lacking the parameter are excluded): \
InvenTree's native filters by template_id with operator equals, not_equals, gt, gte, lt, lte \
or contains. For a template with units, InvenTree converts the value (e.g. '100nF', '25V') to \
the template's units and compares numerically with a small tolerance; checkbox templates \
match true/false exactly; other text compares exactly (or contains). Get template ids from \
list_parameter_templates or get_category_parameters.
Returns compact parts (ordered by name) with category path, flags, total_in_stock and \
unallocated_stock (decimal strings; NOT usable stock - see get_part). Paginated: check \
retrieval."""

GET_PART_DESCRIPTION: Final = """\
Get one InvenTree part (read-only): identity (name, IPN, revision), category path, units, \
flags (active, assembly, component, purchaseable, trackable, ...), and InvenTree's stock \
figures as decimal strings with their exact definitions in stock.definitions. in_stock, \
total_in_stock and unallocated_stock include damaged, expired and external stock: none of \
them is usable or available stock. Use get_part_stock for individual stock items and \
locations, get_part_parameters for technical parameters."""

PARAMETERS_DESCRIPTION: Final = """\
Show a part's technical parameters (the stored parameter values) and compare them with the \
parameter templates its category assigns (directly or inherited; the nearest category wins).

Each parameter has the stored text value exactly as stored, InvenTree's parsed numeric value \
(decimal string, in the template's units) and the template definition. When both retrievals \
are complete, absent_expected_parameters lists category templates the part has no value for \
(category defaults, not mandatory requirements), empty_parameter_ids lists parameters with \
an empty value, and parameters_not_from_category lists parameters outside the category \
configuration. Values are not normalised or converted."""

STOCK_DESCRIPTION: Final = """\
List the stock items of a part (read-only): quantity (decimal string; fractional for bulk \
materials), allocated quantity, status, location path, serial, batch, expiry and owner.

include_variants (default false) adds stock of variant parts (each item's part_id says which \
part). in_stock_only (default true) returns only items InvenTree counts as in stock (status \
OK, Attention, Damaged or Returned; not shipped, installed or consumed). \
quantity_total_of_items is given only when every item was retrieved. Use get_part for \
InvenTree's part-level stock figures."""

LOCATIONS_DESCRIPTION: Final = """\
List InvenTree stock locations (read-only), with the same scopes as list_categories: \
top-level (default), every location (include_descendants=true), or the direct children / \
all descendants of parent_id. Each location has its full path, level, structural and \
external flags, and recursive counts (stock items of any status, sublocations at every \
depth). An unknown parent_id is reported as invalid input."""


async def search_parts(
    ctx: Context[AppContext, Any],
    search: Search = None,
    ipn: Annotated[
        str | None,
        Field(min_length=1, max_length=100, description="Exact internal part number."),
        AfterValidator(no_control_characters),
    ] = None,
    category_id: Annotated[int | None, Field(ge=1, le=MAX_OBJECT_ID)] = None,
    include_subcategories: Annotated[
        bool, Field(description="With category_id: include parts in subcategories.")
    ] = True,
    active: Annotated[bool | None, Field(description="Filter by active status.")] = None,
    parameter_filters: Annotated[
        list[ParameterFilterInput] | None, Field(max_length=5, description="Native filters.")
    ] = None,
    limit: Limit = 25,
    offset: Offset = 0,
) -> PartSearchResult:
    filters = tuple((f.template_id, f.operator, f.value) for f in parameter_filters or ())
    keys = [(template_id, operator) for template_id, operator, _ in filters]
    if len(set(keys)) != len(keys):
        raise ToolError("[invalid_input] each template and operator may be filtered only once")
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "search_parts",
        lambda budget: part_service.search_parts(
            app.operations,
            budget,
            search=search,
            ipn=ipn,
            category_id=category_id,
            include_subcategories=include_subcategories,
            active=active,
            parameter_filters=filters,
            limit=limit,
            offset=offset,
        ),
    )


async def get_part(ctx: Context[AppContext, Any], part_id: PartId) -> PartDetail:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_part",
        lambda budget: part_service.get_part(
            app.operations,
            budget,
            part_id=part_id,
        ),
    )


async def get_part_parameters(
    ctx: Context[AppContext, Any], part_id: PartId
) -> PartParametersResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_part_parameters",
        lambda budget: part_service.get_part_parameters(app.operations, budget, part_id=part_id),
    )


async def get_part_stock(
    ctx: Context[AppContext, Any],
    part_id: PartId,
    include_variants: Annotated[bool, Field(description="Include stock of variant parts.")] = False,
    in_stock_only: Annotated[bool, Field(description="Only items counted as in stock.")] = True,
    limit: Limit = 50,
    offset: Offset = 0,
) -> PartStockResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_part_stock",
        lambda budget: part_service.get_part_stock(
            app.operations,
            budget,
            part_id=part_id,
            include_variants=include_variants,
            in_stock_only=in_stock_only,
            limit=limit,
            offset=offset,
        ),
    )


async def list_stock_locations(
    ctx: Context[AppContext, Any],
    parent_id: Annotated[int | None, Field(ge=1, le=MAX_OBJECT_ID)] = None,
    include_descendants: Annotated[bool, Field(description="Include every level below.")] = False,
    search: Search = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> StockLocationListResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_stock_locations",
        lambda budget: part_service.list_stock_locations(
            app.operations,
            budget,
            parent_id=parent_id,
            include_descendants=include_descendants,
            search=search,
            limit=limit,
            offset=offset,
        ),
    )


async def get_part_requirements(ctx: Context[AppContext, Any], part_id: PartId) -> PartRequirements:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_part_requirements",
        lambda budget: part_service.get_part_requirements(app.operations, budget, part_id=part_id),
    )


def part_requirements_tool() -> Tool:
    return strict_tool(
        get_part_requirements,
        name="get_part_requirements",
        title="Get native part requirements",
        description=(
            "Read native stock, inbound purchase quantities, production and build or sales order "
            "requirements for one part. Quantities are decimal strings. Unavailable values "
            "are null and set complete=false."
        ),
    )


async def list_part_variants(
    ctx: Context[AppContext, Any],
    template_id: Annotated[
        int | None, Field(ge=1, le=MAX_OBJECT_ID, description="Parent part template ID.")
    ] = None,
    include_descendants: bool = False,
    limit: Limit = 20,
    offset: Offset = 0,
) -> PartVariants:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_part_variants",
        lambda budget: part_service.list_part_variants(
            app.operations,
            budget,
            template_id=template_id,
            include_descendants=include_descendants,
            limit=limit,
            offset=offset,
        ),
    )


def part_variants_tool() -> Tool:
    return strict_tool(
        list_part_variants,
        name="list_part_variants",
        title="List part templates and variants",
        description=(
            "List native part templates when template_id is omitted. With a template_id, "
            "list direct variants or all descendants. Each row identifies its immediate parent."
        ),
    )


def part_tools() -> list[Tool]:
    return [
        strict_tool(
            search_parts, name="search_parts", title="Search parts", description=SEARCH_DESCRIPTION
        ),
        strict_tool(
            get_part, name="get_part", title="Get a part", description=GET_PART_DESCRIPTION
        ),
        strict_tool(
            get_part_parameters,
            name="get_part_parameters",
            title="Part parameters",
            description=PARAMETERS_DESCRIPTION,
        ),
        strict_tool(
            get_part_stock,
            name="get_part_stock",
            title="Part stock items",
            description=STOCK_DESCRIPTION,
        ),
        strict_tool(
            list_stock_locations,
            name="list_stock_locations",
            title="List stock locations",
            description=LOCATIONS_DESCRIPTION,
        ),
    ]
