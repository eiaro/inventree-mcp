"""Container verification scripts and the container build inputs.

The image itself is built and verified in CI (no Docker daemon is assumed in the test
environment). Here:

* the in-image self-test runs against the locally installed server, over a real stdio MCP
  session and a synthetic HTTPS InvenTree on the loopback interface;
* the image-configuration checks of ``container_smoke.py`` are exercised on synthetic
  ``docker image inspect`` data;
* the Dockerfile and ``.dockerignore`` are checked for the container build rules.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.loopback
def test_selftest_passes_against_the_installed_server() -> None:
    pytest.importorskip("cryptography")
    completed = subprocess.run(  # noqa: S603 - this interpreter, a repository script
        [sys.executable, str(SCRIPTS / "container_selftest.py")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    summary = json.loads(completed.stdout.strip().splitlines()[-1])
    assert completed.returncode == 0, summary
    assert summary["passed"] is True
    assert summary["tools"] == 50
    assert summary["write_mode"]["passed"] is True
    assert summary["write_mode"]["tools"] == 58
    assert summary["exit_status"] == 0
    assert summary["compatibility_status"] == "verified"
    assert summary["upstream_paths"] == ["/api/"]
    assert summary["stdout_non_protocol_lines"] == 0


def test_selftest_tool_list_matches_the_stdio_contract() -> None:
    from .test_stdio import STDIO_TOOLS

    assert STDIO_TOOLS == load("container_selftest").EXPECTED_TOOLS


GOOD_CONFIG: dict[str, Any] = {
    "User": "10001:10001",
    "Entrypoint": ["inventree-mcp"],
    "Env": ["PATH=/opt/venv/bin:/usr/local/bin", "PYTHONUNBUFFERED=1"],
    "Labels": {
        "org.opencontainers.image.version": "0.1.0rc1",
        "org.opencontainers.image.source": "https://github.com/eiaro/inventree-mcp",
        "org.opencontainers.image.revision": "0" * 40,
        "org.opencontainers.image.created": "2026-12-01T10:00:00+01:00",
    },
}


def test_smoke_accepts_a_correct_image_configuration() -> None:
    smoke = load("container_smoke")
    failures: list[str] = []
    smoke.check_config(GOOD_CONFIG, version="0.1.0rc1", revision="0" * 40, failures=failures)
    assert failures == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"User": ""}, "image user"),
        ({"User": "0:0"}, "image user"),
        ({"Entrypoint": ["sh"]}, "entry point"),
        ({"ExposedPorts": {"8000/tcp": {}}}, "exposes ports"),
        ({"Env": ["INVENTREE_API_TOKEN=x"]}, "baked into the image"),
        ({"Labels": {}}, "missing OCI label"),
    ],
)
def test_smoke_refuses_a_wrong_image_configuration(change: dict[str, Any], message: str) -> None:
    smoke = load("container_smoke")
    failures: list[str] = []
    smoke.check_config(
        {**GOOD_CONFIG, **change}, version="0.1.0rc1", revision=None, failures=failures
    )
    assert any(message in failure for failure in failures)


@pytest.mark.parametrize("revision", ["0" * 40, "0" * 64])
def test_smoke_accepts_sha1_and_sha256_revisions(revision: str) -> None:
    smoke = load("container_smoke")
    config = {
        **GOOD_CONFIG,
        "Labels": {**GOOD_CONFIG["Labels"], "org.opencontainers.image.revision": revision},
    }
    failures: list[str] = []
    smoke.check_config(config, version="0.1.0rc1", revision=revision, failures=failures)
    assert failures == []
    assert smoke._SHA.fullmatch(revision)


@pytest.mark.parametrize("revision", ["", "0" * 39, "0" * 41, "0" * 63, "0" * 65, "A" * 40])
def test_smoke_refuses_malformed_expected_revisions(revision: str) -> None:
    smoke = load("container_smoke")
    with pytest.raises(SystemExit) as caught:
        smoke.main(
            [
                "--image",
                "inventree-mcp:test",
                "--expect-version",
                "1.0.0",
                "--expect-revision",
                revision,
            ]
        )
    assert caught.value.code == 2


def test_smoke_refuses_label_mismatches() -> None:
    smoke = load("container_smoke")
    failures: list[str] = []
    smoke.check_config(GOOD_CONFIG, version="0.1.0", revision="1" * 40, failures=failures)
    assert len(failures) == 2


def test_dockerfile_rules() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    # Literal, digest-pinned FROM lines (no ARG indirection), so Dependabot can update them.
    found = re.findall(r"^FROM (\S+) AS (\w+)$", text, flags=re.MULTILINE)
    stages = {stage: image for image, stage in found}
    assert set(stages) == {"uv", "build", "runtime"}
    assert len(re.findall(r"^FROM ", text, flags=re.MULTILINE)) == 3
    assert "ARG " not in text
    assert all(re.search(r"@sha256:[0-9a-f]{64}$", image) for image in stages.values())
    assert stages["build"] == stages["runtime"]
    assert "COPY pyproject.toml uv.lock README.md LICENSE ./" in text
    assert "uv sync --locked --no-dev" in text
    assert re.search(r"^USER 10001:10001$", text, flags=re.MULTILINE)
    assert re.search(r'^ENTRYPOINT \["inventree-mcp"\]$', text, flags=re.MULTILINE)
    assert "EXPOSE" not in text
    assert "--env-file" not in text.split("ENTRYPOINT")[1]
    instructions = [line for line in text.splitlines() if line and not line.startswith("#")]
    for forbidden in ("SECRET", "TOKEN=", "PASSWORD", "INVENTREE_"):
        assert not any(forbidden in line for line in instructions)


def test_dockerignore_excludes_everything_but_the_build_inputs() -> None:
    lines = [
        line
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    ]
    assert lines[0] == "*"
    allowed = {line[1:] for line in lines if line.startswith("!")}
    assert allowed == {"pyproject.toml", "uv.lock", "README.md", "LICENSE", "src/"}
    for pattern in ("**/.env", "**/.env.*", "**/*.token", "**/secrets"):
        assert pattern in lines


def _jobs(path: str) -> dict[str, str]:
    """Split a workflow into its top-level jobs (text only: no YAML dependency is added)."""
    text = (ROOT / path).read_text(encoding="utf-8")
    body = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([a-z_-]+):\n", body, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def _top_level_permissions(path: str) -> str:
    text = (ROOT / path).read_text(encoding="utf-8")
    return text.split("\npermissions:\n", 1)[1].split("\njobs:\n", 1)[0]


def test_workflows_keep_publication_out_of_untrusted_runs() -> None:
    ci = _jobs(".github/workflows/ci.yml")
    release = _jobs(".github/workflows/release.yml")
    assert set(ci) == {"tests", "image"}
    assert set(release) == {"quality", "release"}
    development = ci["tests"]
    quality = release["quality"]
    assert "secrets." not in development
    assert "secrets." not in quality
    assert re.findall(r"-python(3\.\d+)-trixie@sha256:[0-9a-f]{64}", development) == ["3.14"]
    assert "matrix:" not in development
    assert "uv run --locked pytest" in development
    assert re.findall(r'python: "(3\.\d+)"', quality) == ["3.13", "3.14"]
    assert len(re.findall(r"-trixie@sha256:[0-9a-f]{64}", quality)) == 2
    image = ci["image"]
    assert "needs: tests" in image
    assert "if: github.event_name == 'push' && github.ref == 'refs/heads/main'" in image
    assert ":latest" not in image
    job = release["release"]
    assert "needs: quality" in job
    assert "if: github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')" in job
    text = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert '\non:\n  push:\n    tags: ["v*"]\n' in text
    assert "\n  workflow_dispatch:\n" in text
    order = [
        "name: Release metadata",
        "release_tools.py release-exists",
        "name: Verify the built image",
        "name: Publish the version tag",
        "name: Move latest (newest regular release only)",
        "name: Create the GitHub Release",
    ]
    positions = [job.index(marker) for marker in order]
    assert positions == sorted(positions)
    assert (
        "if: steps.meta.outputs.prerelease == 'false' && steps.meta.outputs.latest == 'true'" in job
    )
    assert "git merge-base --is-ancestor" in job
    # GitHub-hosted runners, least privilege: read-only by default; only the trusted
    # publication jobs may write packages, and only the release job may create releases.
    for path in (".github/workflows/ci.yml", ".github/workflows/release.yml"):
        assert _top_level_permissions(path).strip() == "contents: read"
    assert "permissions:" not in development
    assert "permissions:" not in quality
    assert "      contents: read\n      packages: write\n" in image
    assert "      contents: write\n      packages: write\n" in job
    for workflow in (ci, release):
        for spec in workflow.values():
            assert "runs-on: ubuntu-latest" in spec
            assert "uses:" not in spec  # no third-party actions
            assert "secrets." not in spec  # only the run's own GITHUB_TOKEN
            assert "IMAGE: ghcr.io/eiaro/inventree-mcp" in spec or "IMAGE:" not in spec
