"""Mapping of application errors to MCP tool errors.

Every client-visible message is fixed text: chosen from the error category, an allowlisted
sourcing refusal, or the fixed message of a local validation failure (an ``InvalidInputError``
raised by this server rather than for an HTTP 400 response). It never
contains upstream text, credentials, URLs, query values, file paths or stack traces. A tool
error reaches the MCP client as a result with ``is_error: true``. The SDK prefixes the
message with ``Error executing tool <name>:``.
"""

from __future__ import annotations

from typing import Final

from mcp.server.mcpserver.exceptions import ToolError

from inventree_mcp.errors import (
    ErrorCategory,
    InvalidInputError,
    InvenTreeMCPError,
    SourcingRefusal,
)

__all__ = ["internal_tool_error", "tool_error", "tool_error_for"]

_MESSAGES: Final[dict[ErrorCategory, str]] = {
    ErrorCategory.CONFIGURATION: "the MCP server configuration is invalid; check the server log",
    ErrorCategory.CONNECTION: (
        "InvenTree could not be reached; check INVENTREE_BASE_URL and network connectivity"
    ),
    ErrorCategory.TLS_VALIDATION: (
        "the InvenTree TLS certificate could not be validated; check the server certificate "
        "or INVENTREE_CA_BUNDLE"
    ),
    ErrorCategory.TIMEOUT: "InvenTree did not respond in time",
    ErrorCategory.AUTHENTICATION: "InvenTree rejected the configured API token",
    ErrorCategory.PERMISSION: "InvenTree refused the request for the configured account",
    ErrorCategory.NOT_FOUND: "the requested InvenTree resource was not found",
    ErrorCategory.INVALID_INPUT: "InvenTree rejected the request parameters",
    ErrorCategory.RATE_LIMITED: "InvenTree is limiting the request rate; try again later",
    ErrorCategory.UPSTREAM: "InvenTree returned a server error; try again later",
    ErrorCategory.UNEXPECTED_RESPONSE: "InvenTree returned a response in an unexpected form",
    ErrorCategory.SECURITY_POLICY: "the request was refused by a client-side security control",
    ErrorCategory.INCOMPATIBLE_VERSION: (
        "the InvenTree API version does not permit ordinary operations; call get_server_info "
        "for details"
    ),
    ErrorCategory.DEADLINE_EXCEEDED: "the operation did not finish within its time limit",
    ErrorCategory.BUDGET_EXHAUSTED: "the operation reached its limit on InvenTree requests",
    ErrorCategory.INTERNAL_ERROR: "an unexpected internal error occurred; see the server log",
}


def tool_error(category: ErrorCategory) -> ToolError:
    """A ``ToolError`` with the fixed message for ``category``, prefixed ``[category]``."""
    return ToolError(f"[{category.value}] {_MESSAGES[category]}")


def tool_error_for(error: InvenTreeMCPError) -> ToolError:
    # Local validation messages are written in this code base and name the failed condition;
    # an upstream rejection (status_code set) keeps the fixed category text.
    if isinstance(error, InvalidInputError) and (
        error.status_code is None or error.message in SourcingRefusal
    ):
        return ToolError(f"[{error.category.value}] {error.message}")
    return tool_error(error.category)


def internal_tool_error() -> ToolError:
    return tool_error(ErrorCategory.INTERNAL_ERROR)
