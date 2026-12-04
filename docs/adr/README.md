# Architecture Decision Records

Each ADR records context, decision, alternatives and consequences. Statuses:

- **Proposed**: awaiting approval or re-review.
- **Accepted**: approved by the maintainers.
- **Superseded**: replaced by a later ADR.

| ADR | Title | Status |
|---|---|---|
| [0001](0001-language.md) | Implementation language | Accepted |
| [0002](0002-mcp-sdk.md) | MCP SDK | Accepted |
| [0003](0003-http-client.md) | InvenTree HTTP client | Accepted |
| [0004](0004-configuration.md) | Configuration | Accepted |
| [0005](0005-read-only-enforcement.md) | Read-only enforcement (fail-closed) | Accepted; account policy superseded (see the ADR) |
| [0006](0006-pagination.md) | Pagination safety | Accepted |
| [0007](0007-tool-design.md) | MCP tool design | Accepted |
| [0008](0008-transport.md) | Initial transport | Accepted; remote transport added by ADR-0009 |
| [0009](0009-remote-authentication.md) | Remote access and authentication | Accepted |
| [0010](0010-quantities.md) | Quantity semantics and precision | Accepted |
| [0011](0011-api-compatibility.md) | API compatibility policy | Accepted |
| [0012](0012-delivery-pipeline.md) | Delivery pipeline: GitHub Actions, container image, releases | Accepted (amended 2026-12-04) |

Changing an ADR's status to Accepted requires maintainer approval.
