"""Local sales-order tools."""

from typing import Annotated, Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.tools.base import Tool
from pydantic import Field

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import MAX_OBJECT_ID
from inventree_mcp.inventory import sales
from inventree_mcp.inventory.companies import Company, get_company
from inventree_mcp.server import AppContext
from inventree_mcp.tools.common import run_operation, strict_tool
from inventree_mcp.tools.parts import Limit, Offset, Search

SalesOrderId = Annotated[
    int, Field(ge=1, le=MAX_OBJECT_ID, description="InvenTree sales order identifier.")
]
CustomerId = Annotated[
    int, Field(ge=1, le=MAX_OBJECT_ID, description="ID of a company with is_customer=true.")
]


class SalesOrderDetail(sales.SalesOrder):
    customer_detail: Company | None


async def list_sales_orders(
    ctx: Context[AppContext, Any],
    search: Search = None,
    customer_id: CustomerId | None = None,
    status: Annotated[int, Field(ge=1, le=2147483647)] | None = None,
    limit: Limit = 20,
    offset: Offset = 0,
) -> sales.SalesOrders:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_sales_orders",
        lambda budget: sales.list_orders(
            app.operations,
            budget,
            search=search,
            customer_id=customer_id,
            status=status,
            limit=limit,
            offset=offset,
        ),
    )


async def get_sales_order(
    ctx: Context[AppContext, Any], order_id: SalesOrderId
) -> SalesOrderDetail:
    app = ctx.request_context.lifespan_context

    async def read(budget: OperationBudget) -> SalesOrderDetail:
        order = await sales.get_order(app.operations, budget, order_id)
        customer = (
            await get_company(app.operations, budget, company_id=order.customer)
            if order.customer is not None
            else None
        )
        return SalesOrderDetail(**order.model_dump(), customer_detail=customer)

    return await run_operation(app, "get_sales_order", read)


async def list_sales_order_records(
    ctx: Context[AppContext, Any],
    order_id: SalesOrderId,
    kind: sales.RecordKind,
    limit: Limit = 20,
    offset: Offset = 0,
) -> sales.SalesRecords:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_sales_order_records",
        lambda budget: sales.list_records(
            app.operations,
            budget,
            order_id=order_id,
            kind=kind,
            limit=limit,
            offset=offset,
        ),
    )


def sales_tools() -> list[Tool]:
    return [
        strict_tool(
            list_sales_orders,
            name="list_sales_orders",
            title="List sales orders",
            description="Search native sales orders by text, customer and status with pagination.",
        ),
        strict_tool(
            get_sales_order,
            name="get_sales_order",
            title="Get a sales order",
            description="Read one sales order, its customer, shipment counts and native total.",
        ),
        strict_tool(
            list_sales_order_records,
            name="list_sales_order_records",
            title="List sales order records",
            description="Read lines, allocations, shipments or audit history for one order.",
        ),
    ]
