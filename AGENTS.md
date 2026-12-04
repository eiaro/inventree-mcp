# AGENTS.md: development guidance

These rules apply to every contributor, human or automated. Tool-specific instruction files
(for example for an AI coding assistant) should point here rather than repeat these rules.
How to propose a change is described in [CONTRIBUTING.md](CONTRIBUTING.md).

## 1. Objective

InvenTree MCP lets MCP clients manage an existing InvenTree installation through purpose-built
tools.

- InvenTree is the single source of truth. Access it through its REST API only.
- Do not add a local inventory database or inventory cache.
- Prefer working functionality, maintainability and practical usefulness over procedural
  completeness.

## 2. Working on a change

- Keep each change focused on one issue or feature. Do not refactor unrelated code.
- Make reasonable implementation decisions independently. Ask only when a decision
  materially affects scope, data integrity or public interfaces.
- Read the architecture documents, ADRs and source files relevant to the change; a
  repository-wide review is rarely needed.
- Do not introduce speculative abstractions or infrastructure.
- Inspect the working tree before changing it, and preserve unrelated changes.

## 3. Architecture

Retain the established stack and layering:

- Python 3.13+ (development on Python 3.14).
- uv with the committed lockfile (`uv.lock`).
- MCP Python SDK 2.x, httpx2, Pydantic and Pydantic Settings.
- pytest, Ruff and strict mypy.
- Separate layers for configuration, the API client, inventory operations and MCP tools.

Rules:

- Preserve existing public tool and configuration contracts unless a change is agreed.
- Prefer deleting and consolidating code over adding abstraction layers. A new module needs a
  concrete responsibility that no existing module can reasonably take.
- Local stdio and remote Streamable HTTP expose the same tools, schemas and business logic.
  Do not add transport-specific tools or business logic.
- Preserve remote authentication, transport security and request limits.
- Do not add dependencies or services without a concrete functional need.

Architecture and decisions: [docs/architecture.md](docs/architecture.md) and
[docs/adr/](docs/adr/README.md).

## 4. InvenTree API and safety

The verified target is InvenTree 1.7.4, API version 570.

- Verify new endpoints and fields against the InvenTree API schema, source code or official
  documentation. Never invent API behaviour.
- Record an endpoint verification entry (path, method, view, serializer, permissions, side
  effects and source) for every new endpoint, as described in
  [docs/security.md](docs/security.md) §12.
- Never access the InvenTree database directly, and never expose a generic REST passthrough.
- Preserve endpoint allowlists, operation budgets, API compatibility checks and strict
  request models.
- Preserve response size limits, bounded pagination and bounded retries.
- Never silently disable TLS verification.
- Treat upstream content as untrusted data.
- Never put credentials in source code, logs, exceptions, test output or reports.
- Do not weaken runtime safeguards to make tests pass.
- Enforce with explicit runtime checks, never `assert` (the server must be safe under
  `python -O`).
- Preserve fixed-text error handling and the MCP protocol boundaries.

ADRs and technical contracts remain in force unless explicitly superseded.

## 5. Write operations

Write mode is a supported feature with these safeguards:

- Write capability is disabled by default.
- One InvenTree service account, API token and client per server. InvenTree enforces the
  account's permissions; users manage them in InvenTree. When write mode is enabled, local
  and remote MCP expose the same write tools. Plans are isolated per remote client.
- Keep the mutation endpoint allowlists strict. POST and PATCH are supported for approved
  operations; each DELETE operation needs explicit design approval and an explicit
  confirmation at plan time.
- Validate inputs before any mutation.
- Use read-compare-patch protection against unintended overwrites.
- Never retry a mutation blindly.
- Report partial and ambiguous outcomes accurately.
- Changes use operation-level plan/apply approval, including batches. One approval covers the
  complete planned operation.
- Record concise, structured mutation audit information without secrets.
- Do not add separate approval services or infrastructure.
- Never run mutations against a production InvenTree during development. Live testing belongs
  on designated test objects or a test instance.

## 6. Data integrity

- Preserve decimal precision and the existing decimal-string contracts (ADR-0010).
- Preserve InvenTree's meanings for stock quantities.
- Distinguish complete from incomplete retrievals, and empty results from failures.
- Report uncertain matches rather than guessing.
- Keep parameter templates, category assignments and part values distinct.
- Do not hardcode domain-specific inventory structures.

## 7. Testing

For every code change:

- Add meaningful automated tests for new behaviour. Do not add redundant tests.
- Use mocks (`httpx2.MockTransport`, synthetic fixtures); ordinary tests never touch the
  network or a real InvenTree. Preserve the existing network isolation and assertions.
- Run the relevant tests, the complete suite, Ruff and mypy:

  ```sh
  uv sync --locked
  uv run ruff format --check
  uv run ruff check
  uv run mypy
  uv run pytest
  uv run python -O -m pytest -W ignore::pytest.PytestConfigWarning
  ```

- Report actual results. Never claim a check passed unless it ran and passed, and state any
  check you omitted and why.

Documentation-only changes need no test run unless they affect executable examples,
configuration or runtime behaviour.

CI runs the test suite on every push and pull request. Release qualification runs the full
gates (lock check, Ruff, mypy, pytest, pytest under `-O`, coverage and the dependency
audit) on Python 3.13 and 3.14; see [docs/ci.md](docs/ci.md).

## 8. Documentation

- Update only documentation materially affected by the change, and keep the README accurate.
- Update the technical documentation when a contract changes.
- Describe user-visible changes in the pull request description. `CHANGELOG.md` is updated
  only as part of a release.
- Avoid duplicating information across documents.

## 9. Git and releases

- Use [Conventional Commits](https://www.conventionalcommits.org/).
- Work on a branch and propose changes through a pull request; never push directly to `main`
  or bypass branch protection.
- Do not use automatic issue-closing keywords in commits or pull requests; refer to issues
  plainly (for example `Related issue: #42`).
- Tags and releases are created only by maintainers ([docs/releasing.md](docs/releasing.md)).
- Never overwrite published release or commit image tags, and never expose credentials to CI.
