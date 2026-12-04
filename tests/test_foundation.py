"""Foundation tests: package metadata consistency and repository secret hygiene."""

import re
import sys
import tomllib
from importlib.metadata import metadata
from pathlib import Path

import inventree_mcp

REPO_ROOT = Path(__file__).resolve().parent.parent


def _pyproject() -> dict[str, object]:
    with (REPO_ROOT / "pyproject.toml").open("rb") as f:
        return tomllib.load(f)


def _project_table() -> dict[str, object]:
    project = _pyproject()["project"]
    assert isinstance(project, dict)
    return project


def test_package_version_matches_pyproject() -> None:
    """The runtime version, installed metadata and pyproject.toml must agree."""
    declared = _project_table()["version"]
    assert inventree_mcp.__version__ == declared
    assert metadata("inventree-mcp")["Version"] == declared


def test_running_interpreter_satisfies_requires_python() -> None:
    """The interpreter running the tests must be inside the declared support range."""
    requires = _project_table()["requires-python"]
    assert requires == ">=3.13"
    assert sys.version_info >= (3, 13)


def test_package_is_typed() -> None:
    """The package ships a PEP 561 marker so downstream type checkers use our annotations."""
    package_dir = Path(inventree_mcp.__file__).parent
    assert (package_dir / "py.typed").is_file()


def test_env_files_are_git_ignored() -> None:
    """Real .env files must be ignored, while the example stays tracked."""
    lines = {
        line.strip()
        for line in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    assert ".env" in lines
    assert ".env.*" in lines
    assert "!.env.example" in lines


def test_env_example_contains_no_secret_values() -> None:
    """The example configuration must not carry a token value."""
    text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assignments: dict[str, str] = {
        match.group(1): match.group(2)
        for match in re.finditer(r"^([A-Z][A-Z0-9_]*)=(.*)$", text, flags=re.MULTILINE)
    }
    assert "INVENTREE_API_TOKEN" in assignments
    assert assignments["INVENTREE_API_TOKEN"] == ""
    # The example URL must be a documentation placeholder, not a real host.
    assert assignments["INVENTREE_BASE_URL"].endswith(".example.com")
