"""Bill of materials tools. Read-only. Always registered, on every
transport."""

# No ``from __future__ import annotations``: the SDK inspects these signatures for schemas.

from typing import Annotated, Any, Final

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.tools.base import Tool
from pydantic import Field

from inventree_mcp.client import MAX_OBJECT_ID
from inventree_mcp.inventory import bom
from inventree_mcp.inventory.bom import (
    BomItem,
    BomItemListResult,
    BomSubstituteListResult,
    BomTreeResult,
    MaterialRequirements,
    WhereUsedResult,
)
from inventree_mcp.server import AppContext
from inventree_mcp.tools.common import run_operation, strict_tool

__all__ = ["bom_tools"]

ObjectId = Annotated[int, Field(ge=1, le=MAX_OBJECT_ID)]
Limit = Annotated[int, Field(ge=1, le=250, description="Maximum results (1-250).")]
Offset = Annotated[int, Field(ge=0, le=100_000, description="Index of the first result.")]
Depth = Annotated[int, Field(ge=1, le=bom.MAX_DEPTH, description="Maximum BOM levels (1-6).")]

NOTE: Final = (
    " Read-only. One request returns a whole BOM level with component details. Upstream has "
    "no unique ordering key, so a window is reported complete only if it covers every item."
)


async def list_bom_items(
    ctx: Context[AppContext, Any],
    part_id: ObjectId,
    include_substitutes: Annotated[bool, Field(description="Embed substitutes.")] = False,
    limit: Limit = 100,
    offset: Offset = 0,
) -> BomItemListResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_bom_items",
        lambda budget: bom.list_bom_items(
            app.operations,
            budget,
            part_id=part_id,
            include_substitutes=include_substitutes,
            limit=limit,
            offset=offset,
        ),
    )


async def get_bom_item(
    ctx: Context[AppContext, Any],
    bom_item_id: ObjectId,
    include_substitutes: bool = True,
) -> BomItem:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_bom_item",
        lambda budget: bom.get_bom_item(
            app.operations,
            budget,
            bom_item_id=bom_item_id,
            include_substitutes=include_substitutes,
        ),
    )


async def where_used(
    ctx: Context[AppContext, Any], part_id: ObjectId, limit: Limit = 100, offset: Offset = 0
) -> WhereUsedResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "where_used",
        lambda budget: bom.where_used(
            app.operations, budget, part_id=part_id, limit=limit, offset=offset
        ),
    )


async def list_bom_substitutes(
    ctx: Context[AppContext, Any], bom_item_id: ObjectId, limit: Limit = 100, offset: Offset = 0
) -> BomSubstituteListResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_bom_substitutes",
        lambda budget: bom.list_bom_substitutes(
            app.operations, budget, bom_item_id=bom_item_id, limit=limit, offset=offset
        ),
    )


async def get_bom_tree(
    ctx: Context[AppContext, Any], part_id: ObjectId, max_depth: Depth = 3
) -> BomTreeResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_bom_tree",
        lambda budget: bom.get_bom_tree(
            app.operations, budget, part_id=part_id, max_depth=max_depth
        ),
    )


async def calculate_material_requirements(
    ctx: Context[AppContext, Any],
    part_id: ObjectId,
    build_quantity: Annotated[int, Field(ge=1, le=1_000_000)] = 1,
    multilevel: Annotated[bool, Field(description="Expand sub-assemblies.")] = False,
    use_subassembly_stock: Annotated[
        bool, Field(description="Multilevel: subtract available sub-assembly stock first.")
    ] = False,
    max_depth: Depth = 3,
) -> MaterialRequirements:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "calculate_material_requirements",
        lambda budget: bom.material_requirements(
            app.operations,
            budget,
            part_id=part_id,
            build_quantity=build_quantity,
            multilevel=multilevel,
            use_subassembly_stock=use_subassembly_stock,
            max_depth=max_depth,
        ),
    )


def bom_tools() -> list[Tool]:
    return [
        strict_tool(
            list_bom_items,
            name="list_bom_items",
            title="List BOM items",
            description=(
                "The bill of materials of one assembly: components, quantities, references, "
                "optional / consumable status, notes, InvenTree's stock figures and (optionally) "
                "substitutes." + NOTE
            ),
        ),
        strict_tool(
            get_bom_item,
            name="get_bom_item",
            title="Get a BOM item",
            description="One BOM item with its substitutes (their ids are needed to remove "
            "them)." + NOTE,
        ),
        strict_tool(
            where_used,
            name="where_used",
            title="Where a part is used",
            description=(
                "Assemblies whose BOM uses the part, by InvenTree's native filter. 'related' "
                "rows were matched through a variant, template or substitute relation." + NOTE
            ),
        ),
        strict_tool(
            list_bom_substitutes,
            name="list_bom_substitutes",
            title="List BOM substitutes",
            description="Substitute parts of one BOM item, with the association ids." + NOTE,
        ),
        strict_tool(
            get_bom_tree,
            name="get_bom_tree",
            title="Multilevel BOM",
            description=(
                "The BOM and its sub-assemblies, flattened depth-first with level and path. "
                "Depth and the number of assemblies read are bounded; cycles are reported, not "
                "followed. Check complete and incomplete_reasons." + NOTE
            ),
        ),
        strict_tool(
            calculate_material_requirements,
            name="calculate_material_requirements",
            title="Material requirements",
            description=(
                "Component quantities for building N assemblies, single level or multilevel, "
                "aggregated per component and kind (mandatory / optional / consumable), with "
                "InvenTree's available stock and shortages. The assessment covers mandatory "
                "items only and is never a statement that the build is feasible: read "
                "caveats, complete and incomplete_reasons. Allocations, variant and substitute "
                "stock, and sub-assembly stock are handled as the caveats describe." + NOTE
            ),
        ),
    ]
