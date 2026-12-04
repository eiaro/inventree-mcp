"""Local tools for native part pricing."""

from typing import Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.tools.base import Tool

from inventree_mcp.inventory import pricing
from inventree_mcp.server import AppContext
from inventree_mcp.tools.common import run_operation, strict_tool
from inventree_mcp.tools.stock import Limit, ObjectId, Offset


async def get_part_pricing(ctx: Context[AppContext, Any], part_id: ObjectId) -> pricing.PartPricing:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_part_pricing",
        lambda budget: pricing.get_part_pricing(app.operations, budget, part_id),
    )


async def list_part_prices(
    ctx: Context[AppContext, Any],
    part_id: ObjectId,
    kind: pricing.PriceKind,
    limit: Limit = 20,
    offset: Offset = 0,
) -> pricing.PartPriceList:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_part_prices",
        lambda budget: pricing.list_part_prices(
            app.operations, budget, part_id, kind, limit, offset
        ),
    )


def pricing_tools() -> tuple[Tool, Tool]:
    return (
        strict_tool(
            get_part_pricing,
            name="get_part_pricing",
            title="Get native part pricing",
            description="Read native BOM, purchase, internal, sale and other price ranges.",
        ),
        strict_tool(
            list_part_prices,
            name="list_part_prices",
            title="List part price breaks",
            description="List native internal or sale unit prices at their quantity thresholds.",
        ),
    )
