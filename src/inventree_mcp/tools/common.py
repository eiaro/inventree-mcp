"""Shared tool plumbing: strict input validation and bounded, fixed-text execution.

Strict input. The SDK (``mcp`` 2.3.0) builds a pydantic argument model per
tool whose base config ignores unknown fields. :func:`strict_tool` derives a subclass of that
model with ``extra="forbid"`` and ``strict=True``, then installs it through the SDK's public
``Tool`` fields (``fn_metadata.arg_model`` and ``parameters``):

* unknown arguments are rejected, and the advertised input schema says
  ``additionalProperties: false``;
* ``true`` is not accepted as an integer, ``"5"`` is not accepted as a number, ``1`` is not
  accepted as a boolean.

Validation failures are reported by the SDK before the tool body runs, so no InvenTree
request is made. Their message is pydantic's and refers only to the client's own input.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, Final, cast

from mcp.server.mcpserver.tools.base import Tool
from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase
from mcp.types import ToolAnnotations
from pydantic import ConfigDict

from inventree_mcp.budget import OperationBudget, operation_budget
from inventree_mcp.errors import InvenTreeMCPError
from inventree_mcp.server import AppContext
from inventree_mcp.tools.errors import internal_tool_error, tool_error_for

__all__ = ["SEARCH_MAX_LENGTH", "read_only_annotations", "run_operation", "strict_tool"]

logger = logging.getLogger(__name__)

SEARCH_MAX_LENGTH: Final = 100
_STRICT: Final = ConfigDict(extra="forbid", strict=True, arbitrary_types_allowed=True)


def read_only_annotations(title: str) -> ToolAnnotations:
    """ADR-0007 annotations. Descriptive metadata only, not a security control."""
    return ToolAnnotations(
        title=title,
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )


def strict_tool(
    fn: Callable[..., Any],
    *,
    name: str,
    title: str,
    description: str,
    annotations: ToolAnnotations | None = None,
) -> Tool:
    tool = Tool.from_function(
        fn,
        name=name,
        title=title,
        description=description,
        annotations=annotations or read_only_annotations(title),
        structured_output=True,
    )
    base = tool.fn_metadata.arg_model
    strict = cast(
        "type[ArgModelBase]",
        type(base.__name__, (base,), {"model_config": _STRICT, "__module__": __name__}),
    )
    tool.fn_metadata.arg_model = strict
    tool.parameters = strict.model_json_schema(by_alias=True)
    return tool


def no_control_characters(value: str | None) -> str | None:
    """Reject control characters and blank strings (used by search inputs)."""
    if value is None:
        return None
    if not value.strip() or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise ValueError("must contain visible characters and no control characters")
    return value


async def run_operation[T](
    app: AppContext, tool_name: str, work: Callable[[OperationBudget], Awaitable[T]]
) -> T:
    """Run ``work`` under a fresh operation budget; every failure becomes fixed text."""
    started = time.monotonic()
    logger.info("tool %s: started", tool_name)
    failure: InvenTreeMCPError | None = None
    unexpected: str | None = None
    with operation_budget(timeout=app.operation_timeout, max_requests=app.max_requests) as budget:
        try:
            result = await work(budget)
        except InvenTreeMCPError as exc:
            failure = exc
        except Exception as exc:  # never let unexpected text reach the client
            unexpected = type(exc).__name__
        else:
            logger.info(
                "tool %s: finished in %.0f ms (%d upstream requests)",
                tool_name,
                (time.monotonic() - started) * 1000,
                budget.requests_consumed,
            )
            return result
    # Raised outside the except blocks: the client-visible error carries no chained exception.
    if failure is not None:
        logger.warning("tool %s: failed (%s)", tool_name, failure.category.value)
        raise tool_error_for(failure)
    logger.error("tool %s: unexpected internal error (%s)", tool_name, unexpected)
    raise internal_tool_error()
