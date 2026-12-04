#!/bin/sh
# Quality gates for CI. The same commands as AGENTS.md §7, run on Linux for the
# Python version in $PYTHON_VERSION (the job container's interpreter).
# No InvenTree access and no credentials: the test suite blocks real network access itself.
set -eu

: "${PYTHON_VERSION:?PYTHON_VERSION must be set (3.13 or 3.14)}"
export UV_PYTHON="$PYTHON_VERSION"
export UV_PYTHON_DOWNLOADS=never   # use the job container's interpreter, never download one
export UV_NO_PROGRESS=1

step() { printf '\n==> %s\n' "$*"; }

step "lock file is current"
uv --version
uv lock --check

step "locked installation"
uv sync --locked
uv run python --version

step "ruff format"
uv run ruff format --check

step "ruff lint"
uv run ruff check

step "mypy (strict)"
uv run mypy

step "pytest"
uv run pytest

step "pytest under python -O (security controls must not depend on assert)"
uv run python -O -m pytest -W ignore::pytest.PytestConfigWarning

step "branch coverage (informational)"
uv run coverage run -m pytest -q
uv run coverage report

step "dependency audit (runtime dependencies, blocking)"
uv export --locked --no-dev --no-emit-project --format requirements.txt -o .audit-requirements.txt
uv run pip-audit --strict --require-hashes --disable-pip -r .audit-requirements.txt
