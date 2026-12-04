"""The get_server_info MCP tool reports reachability and API compatibility."""

# No ``from __future__ import annotations`` here: the MCP SDK inspects this function's
# signature at registration time to build the input and output schemas.

import logging
import time
from typing import Any, Final

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.tools.base import Tool

from inventree_mcp.access import CompatibilityVerdict, ServerDiagnostics
from inventree_mcp.budget import operation_budget
from inventree_mcp.errors import ErrorCategory, InvenTreeMCPError
from inventree_mcp.retry import with_retries
from inventree_mcp.server import AppContext
from inventree_mcp.tools.common import strict_tool
from inventree_mcp.tools.errors import internal_tool_error, tool_error, tool_error_for

__all__ = ["DESCRIPTION", "TOOL_NAME", "get_server_info", "server_info_tool"]

logger = logging.getLogger(__name__)

TOOL_NAME: Final = "get_server_info"
DESCRIPTION: Final = """\
Check whether the InvenTree integration is ready for inventory questions. Call this first, \
and whenever another InvenTree call fails.

It never modifies anything. It reports whether InvenTree is reachable and whether its API \
version is verified.
InvenTree determines access to each inventory request using the configured token.
Use the inventory tools to inspect parts, part parameters, stock items and stock locations."""


async def get_server_info(ctx: Context[AppContext, Any]) -> ServerDiagnostics:
    app = ctx.request_context.lifespan_context
    started = time.monotonic()
    logger.info("tool %s: started", TOOL_NAME)
    verdict = await _diagnose(app)
    diagnostics = ServerDiagnostics.from_verdict(verdict)
    if not diagnostics.server_reachable:
        category = verdict.server_error or ErrorCategory.CONNECTION
        logger.warning("tool %s: InvenTree not reachable (%s)", TOOL_NAME, category.value)
        raise tool_error(category)
    logger.info(
        "tool %s: finished in %.0f ms (compatibility=%s, allowed=%s)",
        TOOL_NAME,
        (time.monotonic() - started) * 1000,
        diagnostics.compatibility_status.value,
        diagnostics.ordinary_operations_allowed,
    )
    return diagnostics


async def _diagnose(app: AppContext) -> CompatibilityVerdict:
    """Fresh validation under a bounded budget; every failure becomes a fixed-text error."""
    failure: InvenTreeMCPError | None = None
    unexpected: str | None = None
    with operation_budget(timeout=app.operation_timeout, max_requests=app.max_requests) as budget:
        try:
            return await with_retries(
                lambda: app.compatibility.validate(budget=budget),
                budget=budget,
                policy=app.retry_policy,
                description=TOOL_NAME,
                sleep=app.sleep,
                random_fraction=app.random_fraction,
            )
        except InvenTreeMCPError as exc:
            failure = exc
        except Exception as exc:  # never let unexpected text reach the client
            unexpected = type(exc).__name__
    # Raised outside the except blocks: the client-visible error carries no chained exception.
    if failure is not None:
        logger.warning("tool %s: failed (%s)", TOOL_NAME, failure.category.value)
        raise tool_error_for(failure)
    logger.error("tool %s: unexpected internal error (%s)", TOOL_NAME, unexpected)
    raise internal_tool_error()


def server_info_tool() -> Tool:
    return strict_tool(
        get_server_info,
        name=TOOL_NAME,
        title="InvenTree server information",
        description=DESCRIPTION,
    )
