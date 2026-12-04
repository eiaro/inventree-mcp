# Contributing

Thank you for your interest in InvenTree MCP. Bug reports, documentation improvements and
focused pull requests are welcome.

## Reporting issues

- Search existing issues first.
- Include the InvenTree version and API version (`get_server_info` reports both), the
  inventree-mcp version, the transport (stdio or HTTP) and the MCP client.
- Describe what you expected and what happened. Include the tool name and arguments, and the
  error code returned.
- **Never include API tokens, OAuth tokens, internal hostnames or real inventory data.**
  Reduce the problem to synthetic values.
- Report security vulnerabilities privately, as described in [SECURITY.md](SECURITY.md).

## Proposing changes

For anything beyond a small fix, open an issue first to agree on the scope, especially for
new tools, new InvenTree endpoints, write operations or changes to public contracts.

1. Fork the repository and create a branch from `main`.
2. Set up the environment with [uv](https://docs.astral.sh/uv/) 0.13 or newer:

   ```sh
   uv sync --locked
   ```

3. Make the change following [AGENTS.md](AGENTS.md), which holds the architecture
   constraints, API safety rules, write-mode safeguards and testing standards.
4. Run the checks:

   ```sh
   uv run ruff format --check
   uv run ruff check
   uv run mypy
   uv run pytest
   ```

5. Commit using [Conventional Commits](https://www.conventionalcommits.org/)
   (`feat:`, `fix:`, `docs:`, ...).
6. Open a pull request against `main`. Describe the change, user-visible effects, the tests
   you ran and their results, and any limitations. Do not edit `CHANGELOG.md`; it is updated
   when a release is prepared.

## Key rules

- InvenTree is the single source of truth: no local inventory database or cache, and no
  generic REST passthrough.
- Every new InvenTree endpoint must be verified against the InvenTree schema or source and
  recorded in [docs/security.md](docs/security.md) §12 before it is allowlisted.
- Tests use mocks and synthetic fixtures only. Never run tests or mutations against a
  production InvenTree.
- New dependencies need a concrete functional need.

## License

By contributing, you agree that your contributions are licensed under the
[MIT License](LICENSE).
