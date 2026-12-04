"""Local purchase-order discovery."""

from typing import Annotated, Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.tools.base import Tool
from pydantic import AfterValidator, Field

from inventree_mcp.inventory import purchasing
from inventree_mcp.server import AppContext
from inventree_mcp.tools.common import no_control_characters, run_operation, strict_tool
from inventree_mcp.tools.stock import Limit, ObjectId, Offset


async def list_purchase_orders(
    ctx: Context[AppContext, Any],
    search: Annotated[
        str | None, Field(min_length=1, max_length=100), AfterValidator(no_control_characters)
    ] = None,
    supplier_id: ObjectId | None = None,
    status_code: ObjectId | None = None,
    part_id: ObjectId | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> purchasing.PurchaseOrders:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_purchase_orders",
        lambda budget: purchasing.list_orders(
            app.operations,
            budget,
            search=search,
            supplier_id=supplier_id,
            status_code=status_code,
            part_id=part_id,
            limit=limit,
            offset=offset,
        ),
    )


async def get_purchase_order(
    ctx: Context[AppContext, Any], order_id: ObjectId
) -> purchasing.PurchaseOrder:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_purchase_order",
        lambda budget: purchasing.get_order(
            app.operations,
            budget,
            order_id,
        ),
    )


async def list_purchase_order_lines(
    ctx: Context[AppContext, Any],
    order_id: ObjectId,
    part_id: ObjectId | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> purchasing.PurchaseLines:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_purchase_order_lines",
        lambda budget: purchasing.list_lines(
            app.operations,
            budget,
            order_id=order_id,
            part_id=part_id,
            limit=limit,
            offset=offset,
        ),
    )


async def list_purchase_order_history(
    ctx: Context[AppContext, Any],
    order_id: ObjectId,
    limit: Limit = 50,
    offset: Offset = 0,
) -> purchasing.PurchaseHistory:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_purchase_order_history",
        lambda budget: purchasing.list_history(
            app.operations,
            budget,
            order_id=order_id,
            limit=limit,
            offset=offset,
        ),
    )


async def get_currencies(ctx: Context[AppContext, Any]) -> purchasing.Currencies:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_currencies",
        lambda budget: purchasing.get_currencies(app.operations, budget),
    )


def purchasing_tools() -> list[Tool]:
    return [
        strict_tool(
            list_purchase_orders,
            name="list_purchase_orders",
            title="List purchase orders",
            description="Search and filter purchase orders by supplier, status or internal part.",
        ),
        strict_tool(
            get_purchase_order,
            name="get_purchase_order",
            title="Get purchase order",
            description=(
                "Read one purchase order: supplier, status, destination and native total price."
            ),
        ),
        strict_tool(
            list_purchase_order_lines,
            name="list_purchase_order_lines",
            title="List purchase order lines",
            description=(
                "Read ordered, received and outstanding quantities, related part IDs, "
                "unit prices, currencies and line totals."
            ),
        ),
        strict_tool(
            list_purchase_order_history,
            name="list_purchase_order_history",
            title="List purchase history",
            description="Read retained InvenTree audit entries for the purchase order itself.",
        ),
        strict_tool(
            get_currencies,
            name="get_currencies",
            title="Get currencies",
            description=(
                "Read the currency codes InvenTree accepts for prices, its base currency and "
                "the currencies that currently have exchange rates."
            ),
        ),
    ]
