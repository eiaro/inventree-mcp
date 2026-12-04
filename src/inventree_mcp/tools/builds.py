"""Build order tools. Read-only. Always registered, on every transport.
Changes use the plan tools."""

# No ``from __future__ import annotations``: the SDK inspects these signatures for schemas.

from typing import Annotated, Any, Final, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.tools.base import Tool
from pydantic import Field

from inventree_mcp.client import MAX_OBJECT_ID
from inventree_mcp.inventory import builds
from inventree_mcp.inventory.builds import (
    BuildAllocationsResult,
    BuildLinesResult,
    BuildOrder,
    BuildOrderListResult,
    BuildStockResult,
)
from inventree_mcp.server import AppContext
from inventree_mcp.tools.common import run_operation, strict_tool

__all__ = ["build_tools"]

ObjectId = Annotated[int, Field(ge=1, le=MAX_OBJECT_ID)]
Limit = Annotated[int, Field(ge=1, le=250, description="Maximum results (1-250).")]
Offset = Annotated[int, Field(ge=0, le=100_000, description="Index of the first result.")]

NOTE: Final = (
    " Read-only. InvenTree's own figures. Upstream has no unique ordering key, so a window is "
    "reported complete only if it covers every match."
)


async def list_build_orders(
    ctx: Context[AppContext, Any],
    search: Annotated[str | None, Field(min_length=1, max_length=100)] = None,
    part_id: Annotated[int | None, Field(ge=1, le=MAX_OBJECT_ID)] = None,
    status: Annotated[
        int | None,
        Field(description="10 pending, 20 production, 25 on hold, 30 cancelled, 40 complete."),
    ] = None,
    outstanding: Annotated[bool | None, Field(description="Only active orders.")] = None,
    overdue: bool | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> BuildOrderListResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_build_orders",
        lambda budget: builds.list_build_orders(
            app.operations,
            budget,
            search=search,
            part_id=part_id,
            status=status,
            outstanding=outstanding,
            overdue=overdue,
            limit=limit,
            offset=offset,
        ),
    )


async def get_build_order(ctx: Context[AppContext, Any], build_id: ObjectId) -> BuildOrder:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_build_order",
        lambda budget: builds.get_build_order(app.operations, budget, build_id=build_id),
    )


async def get_build_lines(
    ctx: Context[AppContext, Any],
    build_id: ObjectId,
    include_allocations: Annotated[
        bool, Field(description="Embed each line's allocations.")
    ] = False,
    limit: Limit = 100,
    offset: Offset = 0,
) -> BuildLinesResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_build_lines",
        lambda budget: builds.get_build_lines(
            app.operations,
            budget,
            build_id=build_id,
            include_allocations=include_allocations,
            limit=limit,
            offset=offset,
        ),
    )


async def list_build_allocations(
    ctx: Context[AppContext, Any],
    build_id: ObjectId,
    build_line_id: Annotated[int | None, Field(ge=1, le=MAX_OBJECT_ID)] = None,
    limit: Limit = 100,
    offset: Offset = 0,
) -> BuildAllocationsResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_build_allocations",
        lambda budget: builds.list_build_allocations(
            app.operations,
            budget,
            build_id=build_id,
            build_line_id=build_line_id,
            limit=limit,
            offset=offset,
        ),
    )


async def list_build_stock(
    ctx: Context[AppContext, Any],
    build_id: ObjectId,
    kind: Annotated[
        Literal["outputs", "consumed"],
        Field(description="outputs: stock produced by the build; consumed: stock it consumed."),
    ] = "outputs",
    limit: Limit = 100,
    offset: Offset = 0,
) -> BuildStockResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_build_stock",
        lambda budget: builds.list_build_stock(
            app.operations, budget, build_id=build_id, kind=kind, limit=limit, offset=offset
        ),
    )


def build_tools() -> list[Tool]:
    return [
        strict_tool(
            list_build_orders,
            name="list_build_orders",
            title="List build orders",
            description=(
                "Build orders, filtered by search text, assembly, status, outstanding or "
                "overdue." + NOTE
            ),
        ),
        strict_tool(
            get_build_order,
            name="get_build_order",
            title="Get a build order",
            description="One build order: status, quantity, completed quantity, dates." + NOTE,
        ),
        strict_tool(
            get_build_lines,
            name="get_build_lines",
            title="Build order components and outstanding requirements",
            description=(
                "The components a build order requires with InvenTree's required, allocated "
                "and consumed quantities and stock figures, the derived unallocated and "
                "shortfall quantities, and a summary of the outstanding material "
                "requirements (mandatory, optional and consumable lines kept apart). Never "
                "a statement that the build can be completed; read caveats." + NOTE
            ),
        ),
        strict_tool(
            list_build_allocations,
            name="list_build_allocations",
            title="Build order allocations",
            description="Stock allocated to a build order, optionally for one line." + NOTE,
        ),
        strict_tool(
            list_build_stock,
            name="list_build_stock",
            title="Build outputs and consumed stock",
            description=(
                "Stock produced by a build (outputs, in production or completed) or stock "
                "consumed by it." + NOTE
            ),
        ),
    ]
