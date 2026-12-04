# ADR-0011: InvenTree API compatibility policy

- **Status:** Accepted (2026-11-29). Implemented in
  `access.evaluate_compatibility`.

The API version decision remains in force. InvenTree now authorises each request directly.

## Context

The verified target is InvenTree 1.7.4, API version 570. The reference
deployment ran exactly this version when this was decided (2026-11-29). Field names can keep their name while
their meaning changes.

## Decision

- `MIN_SUPPORTED_API_VERSION = 570`. The list of tested versions starts as {570}.
- **API version below the minimum, or not determinable:** only diagnostic functionality
  (`get_server_info`) is available. Inventory tools refuse with a `[incompatible_version]`
  error.
- **Tested version:** normal operation.
- **Newer, untested version:** inventory tools may run, but only if:
  - every critical response field the tool depends on is present with the expected type
    (validated per response); and
  - the result carries an explicit warning that the version is untested and semantics may
    differ.

  If validation fails, the tool fails with `[unexpected_response]`. It never falls back to
  partial interpretation.
- Semantic changes cannot be detected from field presence alone. Before a new API version is
  added to the tested set, review the InvenTree `api_version.py` changelog entries between the
  versions for the endpoints in the allowlist (ADR-0005), and record the review.

## Implementation notes

- **Statuses:** `verified`, `newer_untested`, `unsupported_older`, `unknown` (`apiVersion`
  missing or `null`, or `/api/` unreachable) and `invalid`. `invalid` covers a server that is
  not InvenTree, a wrongly typed or implausible `apiVersion`, and a missing or malformed
  release `version`.
- **API version vs release version.** `apiVersion` (an `int`, 570) is the only input to the
  version comparison. The release `version` (`"1.7.4"`) is validated and reported, but never
  compared.
- **Newer untested versions are diagnostics-only, for now.** The "Newer, untested version"
  rule above lets inventory tools run once their own response fields validate. The account
  gate, however, depends on the *permission semantics* of `/api/user/me/roles/`, and those
  have been verified only for API 570. The design requires diagnostics-only mode when critical
  security semantics cannot be verified. So `newer_untested` currently blocks ordinary
  operations, with a warning.

  Relaxing this needs a reviewed change: for each newer version, review `api_version.py`
  and the `users` app, then add the version to `VERIFIED_API_VERSIONS`. This is stricter
  than the decision text. It is recorded here deliberately.

## Verification terminology

- **Levels.** Four levels are kept apart:
  - source-verified API contracts;
  - mock-tested implementation behaviour;
  - live-verified diagnostic contracts;
  - live-verified inventory endpoint behaviour.

  Definitions are in `docs/security.md` §13.
- **Current status.** The two diagnostic endpoints are source-verified and mock-tested, and
  they were **live-verified** on production (1.7.4, API 570) on 2026-11-29. No inventory
  endpoint is live-verified.
- **What a live check proves.** A successful live diagnostic verification establishes the
  diagnostic contract only, not compatibility with any other endpoint of API 570. Each
  inventory endpoint needs its own verification.

## Consequences

- Upgrading InvenTree may temporarily put the MCP server into warning mode. Support is added
  by a reviewed change, not automatically.
