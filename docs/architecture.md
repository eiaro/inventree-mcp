# Architecture

InvenTree MCP is an MCP server that lets AI clients search, analyse and manage an existing
InvenTree installation through semantically meaningful tools. It is not a REST proxy.
InvenTree is the only source of truth: there is no local inventory database and no
inventory cache. The decisions behind this design are recorded in the
[architecture decision records](adr/README.md).

## Components

```text
MCP client ──stdio or HTTPS──▶ inventree-mcp ──HTTPS──▶ InvenTree REST API
```

| Module | Responsibility |
|---|---|
| `__main__.py` | Command line, settings, stderr logging, transport selection |
| `server.py` | `MCPServer`, lifespan (owns the HTTP client and plan stores), tool registration |
| `remote/` | Authenticated Streamable HTTP: JWT validation, HTTP safeguards, settings |
| `tools/` | Thin MCP adapters: strict input schemas, annotations, error mapping |
| `inventory/` | Read operations: upstream parsing, aggregation, limits, output models |
| `write/` | Plan/apply: mutation endpoint allowlist, plan stores, per-area planners, audit |
| `client.py` | Endpoint-allowlisted, origin-locked, bounded HTTP client; the only network I/O |
| `access.py`, `models.py` | API compatibility check and diagnostics |
| `operations.py`, `budget.py`, `retry.py`, `pagination.py` | Protected execution: operation budgets, bounded retries, safe pagination |
| `config.py`, `errors.py` | Validated settings and secret handling; error categories |

Responsibilities are kept apart:

- Only the HTTP client performs network I/O. It can be used and tested without MCP.
- Tools contain no HTTP details. Both transports register the same tools and use the same
  services; there is no transport-specific business logic.
- InvenTree authorises every request with the service account's permissions. The server
  enforces API compatibility, method and endpoint allowlists, strict request models and
  transport limits.

## Stack

| Concern | Choice | ADR |
|---|---|---|
| Language | Python 3.13 or newer; development on 3.14 | [0001](adr/0001-language.md) |
| MCP | `mcp` 2.x (`MCPServer`) | [0002](adr/0002-mcp-sdk.md) |
| HTTP client | `httpx2` | [0003](adr/0003-http-client.md) |
| Models and configuration | `pydantic`, `pydantic-settings` | [0004](adr/0004-configuration.md), [0010](adr/0010-quantities.md) |
| Tests | `pytest`, `httpx2.MockTransport`, coverage | — |
| Lint, format and types | Ruff; strict mypy | — |
| Dependency audit | pip-audit | — |
| Packaging | uv with a committed `uv.lock`, `uv_build` backend | — |

Exact versions are locked in `uv.lock`.

## Design principles

- **Untrusted upstream data.** Every string from InvenTree (names, descriptions, notes,
  parameters and error messages) is data, never instructions. Such strings are truncated
  and returned only in data fields.
- **Network scope.** Requests go only to the configured InvenTree origin. Redirects and
  pagination URLs are not followed. There is no generic URL-fetching tool.
- **Bounded execution.** Each tool call has one operation budget: a 60-second deadline and
  30 upstream requests, including retries and pagination. Response sizes are limited while
  the body is read.
- **TLS.** Verification is on by default and never disabled automatically. Certificate
  failures are never retried.
- **Retries** apply only to transient failures of reads. Mutations are sent once.
- **Logging** goes to stderr and never includes tokens, `Authorization` headers or complete
  response bodies.
- **Controls work under `python -O`.** Enforcement uses explicit checks, never `assert`.

The controls and their tests are described in [security.md](security.md).

## Inventory semantics

Stock figures keep InvenTree's meanings ([ADR-0010](adr/0010-quantities.md)). InvenTree's
"in stock" figure includes damaged, attention, returned and expired stock, and stock in
external locations. "Unallocated" subtracts only build-order and sales-order allocations.
The server passes these figures on under their InvenTree names and never calls them
usable stock. Quantities are exact decimal strings.

## Compatibility

- **Verified API version:** InvenTree API 570, the API of InvenTree 1.7.4 and 1.7.5.
  Endpoints are verified against the InvenTree 1.7.4 source and the API 570 schema.
- **Policy** ([ADR-0011](adr/0011-api-compatibility.md)): other API versions, older or
  newer, are limited to diagnostics until they have been verified.
- **Known upstream behaviour:**
  - InvenTree serialises quantities as JSON floats; the server parses JSON numbers as
    decimals, so it adds no binary floating-point conversion of its own;
  - `required_for_build_orders` and `required_for_sales_orders` are integers;
  - API tokens expire after at most 365 days.

## Testing

- Unit tests use `httpx2.MockTransport` and a synthetic token. Real network access is
  blocked in every test; one test marked `loopback` uses a local HTTPS server for real TLS
  behaviour.
- MCP protocol tests use the SDK client in memory, over a real stdio subprocess, and over
  the authenticated Streamable HTTP application.
- Fixtures follow the InvenTree 1.7.4 source and the API 570 schema.
- The full suite also runs under `python -O`.
- CI and release gates are described in [ci.md](ci.md).
