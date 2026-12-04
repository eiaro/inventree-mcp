"""Local sourcing dependency discovery."""

from typing import Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.tools.base import Tool

from inventree_mcp.inventory import sourcing_dependencies as sourcing
from inventree_mcp.server import AppContext
from inventree_mcp.tools.common import run_operation, strict_tool
from inventree_mcp.tools.stock import Limit, ObjectId, Offset


async def get_sourcing_dependencies(
    ctx: Context[AppContext, Any],
    kind: sourcing.SourcingKind,
    object_id: ObjectId,
    relationship: sourcing.Relationship | None = None,
    limit: Limit = 20,
    offset: Offset = 0,
) -> sourcing.SourcingDependencies:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_sourcing_dependencies",
        lambda budget: sourcing.get_sourcing_dependencies(
            app.operations,
            budget,
            kind=kind,
            object_id=object_id,
            relationship=relationship,
            limit=limit,
            offset=offset,
        ),
    )


def sourcing_dependency_tool() -> Tool:
    return strict_tool(
        get_sourcing_dependencies,
        name="get_sourcing_dependencies",
        title="Discover sourcing dependencies",
        description=(
            "Report purchase, stock, sourcing, price-break and attachment dependencies "
            "for a company, manufacturer part or supplier part. Also report contact, "
            "address, note and parameter links where supported. Results can be absent, "
            "present, partial, inaccessible or unknown. Use a relationship and its "
            "next offset for more IDs. Follow the listed unqueried relationships "
            "before deciding on consolidation or deletion."
        ),
    )
