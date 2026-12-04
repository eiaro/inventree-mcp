# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). The project will use
[Semantic Versioning](https://semver.org/); Python package versions use the PEP 440 form
(`docs/releasing.md`).

## [Unreleased]

## [1.0.0] - 2026-12-04

InvenTree MCP now provides the same 58 tools via local stdio and authenticated
Streamable HTTP. The default catalog has 50 read-only tools. Opt-in write mode
adds eight tools for planning, approving, applying and verifying changes.
InvenTree enforces the configured service account's permissions. Remote plans
are isolated per authenticated client.

### Added

- Manage parts, native templates and variants, categories, parameter templates
  and assignments, selection lists and part parameter values. Query parameter
  instances directly and look up assignments in batches. Engineering ranges use
  separate minimum and maximum templates.
- Discover manufacturers, suppliers, customers, manufacturer part numbers and
  supplier part numbers. Inspect sourcing dependencies and manage companies,
  manufacturer parts, supplier parts and supplier price breaks.
- Read stock and stock-location details, filtered stock lists and stock history.
  Plan adjustments, stocktakes, transfers and status changes. Preview dependencies
  before deletion, including build destinations and supported consumed-stock cases.
- Read and manage BOM items and substitutes. Walk bounded BOM trees, find where a
  part is used, and calculate material requirements. Inspect native part demand
  and supply alongside InvenTree's cached pricing and BOM costs. Manage internal
  and sale price breaks.
- Manage purchase orders and lines, including native pricing, currencies, totals,
  status transitions and partial receipts. Manage sales orders and lines, stock
  reservations, shipments and partial deliveries. Inspect order history.
- Inspect build orders, requirements, allocations and outputs. Plan native build
  creation, updates, issue, hold, cancellation, completion, stock allocation and
  output actions. Supported permanent deletions cover parts, companies, stock and
  purchase, sales and build orders, with explicit confirmation.
- Report pending background write outcomes and allow read-only re-verification
  where supported.

### Changed

- InvenTree is authoritative for account permissions. The server uses one
  configured InvenTree service account and API client for reads and writes.
- Plans validate current state before applying changes. Destructive actions
  disclose known dependencies or verification gaps and require explicit deletion
  confirmation. Write results distinguish confirmed mutations, verified
  readback and ambiguous outcomes.
- Development CI runs pytest on Python 3.14. Release quality gates cover
  Python 3.13 and 3.14, and manual dispatch runs the quality jobs only.

### Fixed

- Preserve existing order-line relationships on updates and handle mixed sales
  shipment plans and deletion readback. Validate purchase currencies and supplier
  price-break precision before submitting changes.
- Reconcile native variant and template stock across search and detail. Handle
  equivalent stock status keys, empty BOMs and build output capacity consistently.
- Improve write diagnostics and verification for category and parameter
  mutations, background-generated IPNs, build completion and linked deletions.
  Detect cycles introduced by multiple planned BOM changes.

### Compatibility and limitations

- Requires Python 3.13 or later. InvenTree 1.7.4 is the source and schema
  verification baseline. Live compatibility with InvenTree 1.7.5 (API 570) has
  been confirmed.
- Plans involving dependent objects can apply partially when a later step fails
  or needs follow-up verification. Applied steps remain in InvenTree. Inspect the
  per-step results and re-read current state before preparing a follow-up plan.
- Some build actions complete in the background. A pending or unverified result
  means the final state still needs readback. The server does not retry mutations
  automatically.
- Material requirements use the stock figures provided by InvenTree. Incomplete
  retrievals are identified, and quantities and monetary values can only retain
  the precision InvenTree supplies.
- The [tool catalog](docs/tools.md) lists all 58 tools and their operation-specific
  limitations.

## Earlier versions

Versions 0.1.0-rc.1 and 0.2.0 were pre-releases developed in a private repository before
the public 1.0.0 release. They are superseded by 1.0.0.
