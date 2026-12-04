# ADR-0008: Initial transport

- **Status:** Accepted. `python -m inventree_mcp` and `inventree-mcp` serve stdio by default;
  authenticated Streamable HTTP was added by ADR-0009.

## Context

Local development and testing need an MCP transport. Remote access requires authentication,
which was out of scope for the initial releases. Remote transport must never be enabled by accident.

## Decision

Use stdio only until remote access is designed. No transport setting is introduced before then, so
remote mode cannot be switched on by configuration. Diagnostic logging goes to stderr. stdout
is reserved for the protocol.

## Alternatives considered

- A transport flag from the start, defaulting to stdio. Rejected because a single
  misconfiguration would then expose the server.

## Consequences

- Clients that support only remote servers (ChatGPT, see ADR-0009 and
  `docs/remote-access.md`) cannot be used before remote access exists. Secure MCP Tunnel (ChatGPT) can
  reach a stdio server. That is an evaluation item for remote access, not an initial change.
