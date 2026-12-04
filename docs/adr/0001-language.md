# ADR-0001: Implementation language

- **Status:** Accepted (2026-11-29)

## Context

The server must implement MCP through an established SDK, run on Windows and Linux, and later
run in a Linux container. Python and Go both have official MCP SDKs.

## Decision

Use Python. Develop and test on Python 3.14, and support Python 3.13 and newer
(`requires-python = ">=3.13"`).

## Alternatives considered

- **Go** (official `go-sdk` v1.8.0). Its advantages are a static binary, a smaller footprint
  and simpler containers. It was not chosen because the Python SDK is the reference
  implementation and already tracks protocol 2026-07-28. Pydantic also generates tool schemas
  from types.
- **Python 3.13 as the development target.** Rejected because 3.14 is the current mature
  stable line.

## Consequences

- The container image needs an interpreter.
- Python 3.15 is not supported until all dependencies declare support for it.
- The tool contract is language-neutral, so a later rewrite in Go remains possible.
