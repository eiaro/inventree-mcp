"""Local stock reads. The existing part and location list tools remain available."""

from typing import Annotated, Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.tools.base import Tool
from pydantic import AfterValidator, Field

from inventree_mcp.inventory import stock
from inventree_mcp.inventory.part_models import StockLocation
from inventree_mcp.server import AppContext
from inventree_mcp.tools.common import no_control_characters, run_operation, strict_tool

ObjectId = Annotated[int, Field(ge=1, le=2_147_483_647)]
Limit = Annotated[int, Field(ge=1, le=100)]
Offset = Annotated[int, Field(ge=0, le=100_000)]
Search = Annotated[
    str | None, Field(min_length=1, max_length=100), AfterValidator(no_control_characters)
]


async def get_stock_location(ctx: Context[AppContext, Any], location_id: ObjectId) -> StockLocation:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_stock_location",
        lambda budget: stock.get_stock_location(app.operations, budget, location_id),
    )


async def get_stock_item(
    ctx: Context[AppContext, Any], stock_item_id: ObjectId
) -> stock.StockItemDetail:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_stock_item",
        lambda budget: stock.get_stock_item(app.operations, budget, stock_item_id),
    )


async def list_stock_items(
    ctx: Context[AppContext, Any],
    search: Search = None,
    part_id: ObjectId | None = None,
    category_id: ObjectId | None = None,
    purchase_order_id: ObjectId | None = None,
    location_id: ObjectId | None = None,
    include_descendants: bool = False,
    status_code: ObjectId | None = None,
    in_stock: bool | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> stock.StockListResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_stock_items",
        lambda budget: stock.list_stock_items(
            app.operations,
            budget,
            search=search,
            part_id=part_id,
            category_id=category_id,
            purchase_order_id=purchase_order_id,
            location_id=location_id,
            include_descendants=include_descendants,
            status_code=status_code,
            in_stock=in_stock,
            limit=limit,
            offset=offset,
        ),
    )


async def list_stock_history(
    ctx: Context[AppContext, Any],
    stock_item_id: ObjectId,
    event_type: Annotated[int, Field(ge=0, le=2_147_483_647)] | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> stock.StockHistoryResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_stock_history",
        lambda budget: stock.list_stock_history(
            app.operations,
            budget,
            stock_item_id,
            event_type=event_type,
            limit=limit,
            offset=offset,
        ),
    )


def stock_tools() -> list[Tool]:
    return [
        strict_tool(
            get_stock_location,
            name="get_stock_location",
            title="Get stock location",
            description="Read one location, its hierarchy, flags, and recursive counts.",
        ),
        strict_tool(
            get_stock_item,
            name="get_stock_item",
            title="Get stock item",
            description="Read stock quantity, allocations, status, and location.",
        ),
        strict_tool(
            list_stock_items,
            name="list_stock_items",
            title="List stock items",
            description=(
                "Search stock by stock text or filter by exact part, category subtree, "
                "location, purchase order, status and in-stock flag. "
                "Use retrieval.next_offset for more items. Unallocated quantity is physical "
                "quantity minus allocations and does not imply usability."
            ),
        ),
        strict_tool(
            list_stock_history,
            name="list_stock_history",
            title="List stock item history",
            description=(
                "Read InvenTree audit history for one stock item, including deleted items if "
                "history was retained. Returns transaction codes, quantity and location changes, "
                "timestamps and visible references. Use retrieval.next_offset for more records."
            ),
        ),
    ]
