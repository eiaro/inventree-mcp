# ADR-0005: Read-only enforcement (fail-closed)

- **Status:** Accepted (2026-11-29).
- **Implementation:** Controls 3 (GET only) and 4 (endpoint allowlist) are implemented in
  `client.py`. Control 2 (the account gate) is implemented in `access.py` and
  `models.py`) and tested against synthetic fixtures derived from the InvenTree 1.7.4
  source. Its diagnostic contract was **verified against a live InvenTree installation on
  2026-11-29** (`docs/security.md` §6). Status unchanged.

> Superseded for account policy. InvenTree authorises requests directly. MCP retains
> method and endpoint allowlists. Remote MCP exposes the same tools as
> local stdio, including write tools when write mode is enabled.

## Context

The initial read-only releases must not modify inventory. The design review rejected two
ideas: relying on account configuration plus warnings, and relying on Python `assert`, which is
removed under `python -O`.

## Decision

Read-only access is enforced by four independent controls. **Each one must hold even when
Python runs with optimisations enabled (`-O`).**

1. **InvenTree account.** The account is dedicated, not staff, not a superuser, and has `view`
   on the required rulesets only (see `docs/architecture.md`).
2. **Account gate (fail-closed).** Before any ordinary inventory operation runs, the server
   checks `/api/user/me/roles/`. It refuses inventory operations when:
   - `is_superuser` is true;
   - `is_staff` is true;
   - any role grants `add`, `change` or `delete`;
   - the permissions cannot be determined: the request failed, the response did not have the
     expected shape, or a role or permission value was not recognised.

   The gate is a plain function that takes the parsed roles response and returns a verdict
   with reasons. It is testable without MCP and without HTTP.

   The verdict is computed at startup. It is recomputed on authentication or permission errors
   and after a bounded interval (proposed: 10 minutes), so that permission changes on the
   account are picked up.
3. **Method restriction.** The HTTP client exposes only read methods. Its single request
   builder rejects any method other than `GET` with an explicit `raise`, never with `assert`.
4. **Endpoint allowlist.** The client accepts only request paths that match an explicit list
   of approved path templates, for example `/api/part/`, `/api/part/{int}/` and `/api/stock/`.
   Path parameters are integers only. Anything else is rejected before a request is built.
   Adding an endpoint is a reviewed code change.

**Diagnostic operations** such as `get_server_info` stay available when the gate fails, so the
operator can see *why*. They are restricted to `/api/` (field-allowlisted) and
`/api/user/me/roles/`.

No MCP tool that modifies data exists until a write phase is approved. Tool annotations are
descriptive only and are not counted as a control.

## Alternatives considered

- **Warn but continue on a privileged account.** Rejected by the review because it is
  fail-open.
- **`assert`-based guards.** Rejected because they are disabled by `-O`.
- **A `MCP_READ_ONLY` flag.** Rejected for now: a flag that controls nothing is misleading.
  Write mode was later introduced as an explicit, default-off configuration.

## Consequences

- A misconfigured account produces a clear, diagnosable refusal instead of a silent risk.
- The CI suite runs the tests a second time under `python -O`.
- The allowlist must be extended deliberately for each new tool.

## Implementation notes

These notes record how the decision above is implemented. They do not change it.

- **Response shape.** The shape of `roles` and `permissions` was taken from the 1.7.4
  source (`RoleSerializer`, `get_user_roles` and `get_user_permissions` in
  `users/serializers.py`), because the schema types both only as free-form `object`. See
  `docs/security.md` §5.
- **Effective permissions.** The gate evaluates both `roles` (rulesets from all
  groups) and `permissions` (direct and group Django permissions). It also refuses:
  - `admin` ruleset entries and permissions on administrative models, even `view`;
  - unknown rulesets, verbs and models, and unrecognised top-level fields;
  - an incomplete role list;
  - a staff signal from `/api/` that contradicts `is_staff: false`.

  Full rules: `docs/security.md` §6–6.3.
- **Re-check interval.** It is 60 seconds, instead of the proposed 10 minutes. The
  verdict is recomputed after any 401 or 403 response. Refusals are not cached. See
  `docs/security.md` §6.
- **Protected operations.** Endpoints are protected unless marked `diagnostic`. The client
  refuses a protected endpoint without a current `OperationPermit` from the gate
  (`docs/security.md` §6).
- **Residual risk.** InvenTree grants every active user write access to the permission-free
  tables listed in `get_ruleset_ignore()`. No account configuration removes this.
  "Verified read-only" therefore means "no reported role or Django permission grants a
  write". Control 3 (GET only) remains the control against writes
  (`docs/security.md` §6).

## Clarification

- **Meaning of `reported_read_only`** (renamed from `read_only_verified` before
  it was first published). The status means that *the permissions InvenTree
  reports for the account* grant no write or administrative right. It does **not** mean the
  upstream API token cannot mutate anything. InvenTree's permission-free tables and plugin
  permission behaviour are outside what the account gate can see. This is an accepted,
  documented architectural limitation.
- **Read-only enforcement is the combination of all controls.** No single control is
  sufficient on its own:
  - restricted MCP tools;
  - the account gate;
  - operation permits;
  - the endpoint allowlist;
  - the GET-only method restriction;
  - endpoint-specific verification.
- **Endpoint-specific verification.** Before any production endpoint is added,
  record its path, method, query parameters, permission checks, potential side effects,
  version-specific behaviour and verification source (`docs/security.md` §12). A GET request
  is **not** assumed to be free of side effects.
- **Residual risk.** Unknown plugin-specific permission behaviour.
- **Multi-request operations.** Every attempt obtains a fresh permit (every page and
  every retry), and revalidation requests are charged to the operation budget
  (`docs/security.md` §10.5).

## Implementation notes: categories and parameter templates

- **Allowlist extension.** Four protected GET endpoints are added: the category list, the
  category detail, category parameter assignments, and parameter templates. Each has an
  explicit query-parameter set and an endpoint verification record
  (`docs/inventree-categories-parameters.md`).
- **Path templates.** Control 4 is extended to path templates with a single positive-integer
  `{id}`. The control's original wording, "Path parameters are integers only", is unchanged
  in spirit. The final destination check also requires the template's strict pattern
  (`docs/security.md` §16).
- **Permission-free tables.** Parameter templates are one: `common_parametertemplate` is
  ignore-listed for rulesets, and its view uses `IsStaffOrReadOnlyScope`. So any
  authenticated user can read them, and only staff can write them. This is the residual
  risk recorded in §6 of `docs/security.md`; the GET-only client remains the write
  control.

## Implementation notes: parts and stock

- **Six more protected GET endpoints:** the part list and detail, parameter instances,
  stock items, stock locations, and the selection-list detail. Each has an endpoint verification record in
  `docs/inventree-parts-stock.md`.
- **Name pattern for parameter filters.** The part list also admits query names matching
  `parameter_<positive id>[_gt|_gte|_lt|_lte|_ne|_icontains]`: InvenTree's native parametric
  filters. This is the only name pattern on the allowlist, and is checked under `-O`.

## Open points for re-review

- (Resolved 2026-11-29.) The diagnostic contract was confirmed against a live
  installation. The service account is `reported_read_only`, with 11 read roles.
- (Resolved.) The status is now named `reported_read_only`.
- (Review decision.) Transient errors during account discovery are no longer recorded
  as `discovery_failed`. They propagate, so the single existing retry loop of the operation
  can retry the whole validation, within the same budget. No decision is recorded, and no
  stale decision is restored.
- A required revalidation that cannot be completed within the operation budget
  raises `AuthorisationIncompleteError` (`authorisation_incomplete`). It is a failure,
  never a partial result.
