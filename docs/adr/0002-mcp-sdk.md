# ADR-0002: MCP SDK

- **Status:** Accepted. Verified against the installed release.

## Context

The MCP protocol must not be implemented by hand. The current specification revision is
2026-07-28.

## Decision

Use the official `mcp` package, constrained to `>=2.3,<3`, and its high-level `MCPServer` API.

The installed and locked version is `mcp` 2.3.0 with `mcp-types` 2.3.0. The following was
checked against that installed release, not against documentation:

- `from mcp.server import MCPServer` works.
- `MCPServer.tool()` accepts `annotations: ToolAnnotations`. `ToolAnnotations` has the fields
  `read_only_hint`, `destructive_hint`, `idempotent_hint` and `open_world_hint`.
- The in-memory `Client(server)` negotiates protocol `2026-07-28`.
- Raising `ToolError` produces `is_error=True` with the text
  `"Error executing tool <name>: <message>"`.
- A tool's return model becomes `structured_content` and JSON text in `content`.
- `MCPServer(...)` calls `logging.basicConfig` with a `RichHandler` on stderr when
  it is constructed. The application therefore configures its own stderr logging first.
- Unexpected tool exceptions are reported as `"Error executing tool <name>:
  <str(exc)>"`, so tools convert them to fixed text themselves (ADR-0007).
- Unknown tool arguments are accepted and ignored.
- `InMemoryTransport` exchanges framed messages with the real server loop, using
  either the 2026-07-28 discovery or the legacy `initialize` handshake (`2025-11-25`).
- MCP Inspector 2.17.0 (CLI) interoperates over stdio.

## Alternatives considered

- `mcp` 1.x. Rejected because it is in maintenance mode.
- The low-level `Server` API. Rejected as unnecessary complexity.
- Third-party frameworks. Rejected because they add a dependency without adding a capability.

## Consequences

- `mcp` 2.x depends on `httpx2`, Starlette, Uvicorn and OpenTelemetry. These are installed even
  when only stdio is used.
- Protocol-level MCP logging is deprecated in 2026-07-28. Diagnostics go to stderr through the
  `logging` module.
