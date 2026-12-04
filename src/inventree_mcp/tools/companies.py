"""Manufacturer and supplier discovery tools. Read-only. Always registered, on
every transport."""

# No ``from __future__ import annotations``: the SDK inspects these signatures for schemas.

from typing import Annotated, Any, Final

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.tools.base import Tool
from pydantic import AfterValidator, BeforeValidator, Field

from inventree_mcp.client import MAX_OBJECT_ID
from inventree_mcp.inventory import companies
from inventree_mcp.inventory.companies import (
    Company,
    CompanyListResult,
    ManufacturerPart,
    ManufacturerPartListResult,
    SupplierPart,
    SupplierPartListResult,
    SupplierPriceBreakListResult,
)
from inventree_mcp.server import AppContext
from inventree_mcp.tools.common import (
    SEARCH_MAX_LENGTH,
    no_control_characters,
    run_operation,
    strict_tool,
)

__all__ = ["company_tools"]

ObjectId = Annotated[int, Field(ge=1, le=MAX_OBJECT_ID)]
Search = Annotated[
    str | None,
    Field(min_length=1, max_length=SEARCH_MAX_LENGTH),
    AfterValidator(no_control_characters),
]
Exact = Annotated[
    str | None,
    Field(min_length=1, max_length=100, description="Exact value."),
    AfterValidator(no_control_characters),
]
Limit = Annotated[int, Field(ge=1, le=100, description="Maximum results (1-100).")]
Offset = Annotated[int, Field(ge=0, le=100_000, description="Index of the first result.")]


def _role_filter(value: object) -> object:
    if value is not None and type(value) is not bool:
        raise ValueError("use true or false for a company role filter, or omit it")
    return value


RoleFilter = Annotated[
    bool | None,
    Field(description="True or false; omit or use null for no role filter."),
    BeforeValidator(_role_filter),
]

NOTE: Final = (
    " Read-only. Related objects are identifiers (use get_part / get_company). Upstream order "
    "is not unique, so a window is reported complete only when it covers every match."
)


async def list_companies(
    ctx: Context[AppContext, Any],
    search: Search = None,
    is_manufacturer: RoleFilter = None,
    is_supplier: RoleFilter = None,
    active: bool | None = None,
    limit: Limit = 25,
    offset: Offset = 0,
) -> CompanyListResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_companies",
        lambda budget: companies.list_companies(
            app.operations,
            budget,
            search=search,
            is_manufacturer=is_manufacturer,
            is_supplier=is_supplier,
            active=active,
            limit=limit,
            offset=offset,
        ),
    )


async def get_company(ctx: Context[AppContext, Any], company_id: ObjectId) -> Company:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_company",
        lambda budget: companies.get_company(app.operations, budget, company_id=company_id),
    )


async def list_manufacturer_parts(
    ctx: Context[AppContext, Any],
    search: Search = None,
    part_id: ObjectId | None = None,
    manufacturer_id: ObjectId | None = None,
    mpn: Exact = None,
    limit: Limit = 25,
    offset: Offset = 0,
) -> ManufacturerPartListResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_manufacturer_parts",
        lambda budget: companies.list_manufacturer_parts(
            app.operations,
            budget,
            search=search,
            part_id=part_id,
            manufacturer_id=manufacturer_id,
            mpn=mpn,
            limit=limit,
            offset=offset,
        ),
    )


async def get_manufacturer_part(
    ctx: Context[AppContext, Any], manufacturer_part_id: ObjectId
) -> ManufacturerPart:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_manufacturer_part",
        lambda budget: companies.get_manufacturer_part(
            app.operations, budget, manufacturer_part_id=manufacturer_part_id
        ),
    )


async def list_supplier_parts(
    ctx: Context[AppContext, Any],
    search: Search = None,
    part_id: ObjectId | None = None,
    supplier_id: ObjectId | None = None,
    manufacturer_part_id: ObjectId | None = None,
    sku: Exact = None,
    active: bool | None = None,
    limit: Limit = 25,
    offset: Offset = 0,
) -> SupplierPartListResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_supplier_parts",
        lambda budget: companies.list_supplier_parts(
            app.operations,
            budget,
            search=search,
            part_id=part_id,
            supplier_id=supplier_id,
            manufacturer_part_id=manufacturer_part_id,
            sku=sku,
            active=active,
            limit=limit,
            offset=offset,
        ),
    )


async def get_supplier_part(
    ctx: Context[AppContext, Any], supplier_part_id: ObjectId
) -> SupplierPart:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_supplier_part",
        lambda budget: companies.get_supplier_part(
            app.operations, budget, supplier_part_id=supplier_part_id
        ),
    )


async def list_supplier_price_breaks(
    ctx: Context[AppContext, Any],
    supplier_part_id: ObjectId,
    limit: Limit = 25,
    offset: Offset = 0,
) -> SupplierPriceBreakListResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_supplier_price_breaks",
        lambda budget: companies.list_supplier_price_breaks(
            app.operations, budget, supplier_part_id=supplier_part_id, limit=limit, offset=offset
        ),
    )


def company_tools() -> list[Tool]:
    return [
        strict_tool(
            list_companies,
            name="list_companies",
            title="List manufacturers and suppliers",
            description=(
                "Find InvenTree companies, filtered by is_manufacturer / is_supplier / active, "
                "with free-text search over the name." + NOTE
            ),
        ),
        strict_tool(
            get_company,
            name="get_company",
            title="Get a company",
            description="One company with its manufacturer / supplier flags." + NOTE,
        ),
        strict_tool(
            list_manufacturer_parts,
            name="list_manufacturer_parts",
            title="List manufacturer parts",
            description=(
                "Find manufacturer parts (manufacturer part numbers, MPN) by internal part, "
                "manufacturer, exact MPN or free text. Use it to see which external "
                "identifiers a part already has." + NOTE
            ),
        ),
        strict_tool(
            get_manufacturer_part,
            name="get_manufacturer_part",
            title="Get a manufacturer part",
            description="One manufacturer part: part, manufacturer, MPN, description, link." + NOTE,
        ),
        strict_tool(
            list_supplier_parts,
            name="list_supplier_parts",
            title="List supplier parts",
            description=(
                "Find supplier parts (supplier stock keeping units, SKU) by internal part, "
                "supplier, manufacturer part, exact SKU or free text." + NOTE
            ),
        ),
        strict_tool(
            get_supplier_part,
            name="get_supplier_part",
            title="Get a supplier part",
            description=(
                "One supplier part: part, supplier, SKU, manufacturer part, description, "
                "link, active." + NOTE
            ),
        ),
        strict_tool(
            list_supplier_price_breaks,
            name="list_supplier_price_breaks",
            title="List supplier price breaks",
            description=(
                "The native quantity price breaks of one supplier part: id, quantity threshold, "
                "unit price and currency as InvenTree stores them. A null price means no price "
                "(unlike 0). No conversion or calculation is applied." + NOTE
            ),
        ),
    ]
