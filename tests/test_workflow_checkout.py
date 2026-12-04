"""The workflow checkout steps work for SHA-1 and SHA-256 repositories.

Regression: a checkout that initialised a SHA-1 repository failed against a SHA-256 GitHub
repository ("mismatched algorithms: client sha1; server sha256"). These tests run the
*actual* ``run:`` scripts of every checkout step in ``.github/workflows/`` against local
bare repositories of both object formats, served over ``file://`` (no network), and check
that a malformed commit ID stops the step before anything is initialised.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

from .test_container_scripts import _jobs

ROOT = Path(__file__).resolve().parents[1]
REPO = "owner/inventree-mcp"
TAG = "v1.0.0"

#: (workflow, job, step name) for every checkout step.
CHECKOUT_STEPS = [
    (".github/workflows/ci.yml", "tests", "Check out the exact commit"),
    (".github/workflows/ci.yml", "image", "Check out the exact commit"),
    (".github/workflows/release.yml", "quality", "Check out the exact commit"),
    (".github/workflows/release.yml", "release", "Check out the tagged commit and main"),
]

SH = shutil.which("sh")
GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(SH is None or GIT is None, reason="needs sh and git")


def step_script(workflow: str, job: str, name: str) -> str:
    """The dedented ``run: |`` block of the named step (text only, no YAML dependency)."""
    lines = _jobs(workflow)[job].splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == f"- name: {name}")
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    indent = len(lines[run]) - len(lines[run].lstrip())
    body: list[str] = []
    for line in lines[run + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        body.append(line)
    return textwrap.dedent("\n".join(body)) + "\n"


def git_env(home: Path) -> dict[str, str]:
    """No user or system git configuration; ``--global`` writes go to the temporary home."""
    env = {
        key: value for key, value in os.environ.items() if not key.startswith(("GIT_", "GITHUB_"))
    }
    env.update(
        HOME=str(home),
        GIT_CONFIG_GLOBAL=str(home / ".gitconfig"),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
    )
    return env


def git(*args: str, cwd: Path, env: dict[str, str]) -> str:
    completed = subprocess.run(  # noqa: S603 - git with fixed arguments
        [str(GIT), *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    )
    return completed.stdout.strip()


def make_remote(base: Path, object_format: str, env: dict[str, str]) -> tuple[str, str, str]:
    """A bare ``<base>/owner/inventree-mcp.git`` with two commits on main and an annotated tag
    on the newest. Returns (server URL, older commit, newest commit)."""
    probe = subprocess.run(  # noqa: S603
        [str(GIT), "init", "-q", f"--object-format={object_format}", str(base / "probe")],
        env=env,
        capture_output=True,
        check=False,
    )
    if probe.returncode != 0:
        pytest.skip(f"git does not support the {object_format} object format")
    work = base / "work"
    git(
        "init", "-q", f"--object-format={object_format}", "-b", "main", str(work), cwd=base, env=env
    )
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.test"]
    commits = []
    for n in (1, 2):
        (work / "file.txt").write_text(f"{n}\n", encoding="utf-8")
        git("add", "file.txt", cwd=work, env=env)
        git(*identity, "commit", "-q", "-m", f"commit {n}", cwd=work, env=env)
        commits.append(git("rev-parse", "HEAD", cwd=work, env=env))
    git(*identity, "tag", "-a", TAG, "-m", TAG, cwd=work, env=env)
    bare = base / "server" / f"{REPO}.git"
    bare.parent.mkdir(parents=True)
    git("init", "-q", "--bare", f"--object-format={object_format}", str(bare), cwd=base, env=env)
    # Like GitHub: any reachable commit can be fetched by its ID.
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=bare, env=env)
    git("push", "-q", str(bare), "main", TAG, cwd=work, env=env)
    return (base / "server").as_uri(), commits[0], commits[1]


def run_step(script: str, workdir: Path, env: dict[str, str], **values: str) -> int:
    workdir.mkdir()
    step_env = {**env, "TOKEN": "synthetic-token", "REPO": REPO, "TAG": TAG, **values}
    step_env["RUNNER_TEMP"] = str(workdir.parent)
    completed = subprocess.run(  # noqa: S603 - sh running a workflow step from this repository
        [str(SH), "-c", script], cwd=workdir, env=step_env, capture_output=True, text=True
    )
    return completed.returncode


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
@pytest.mark.parametrize(("workflow", "job", "name"), CHECKOUT_STEPS)
def test_checkout_matches_the_remote_object_format(
    tmp_path: Path, object_format: str, workflow: str, job: str, name: str
) -> None:
    env = git_env(tmp_path)
    server, _, newest = make_remote(tmp_path, object_format, env)
    assert len(newest) == (40 if object_format == "sha1" else 64)
    workdir = tmp_path / "checkout"
    script = step_script(workflow, job, name)
    status = run_step(script, workdir, env, SERVER=server, SHA=newest, REF="refs/heads/main")
    assert status == 0
    assert git("rev-parse", "HEAD", cwd=workdir, env=env) == newest
    assert git("rev-parse", "--show-object-format", cwd=workdir, env=env) == object_format
    # The run's token is never persisted in the checkout's configuration.
    assert "synthetic-token" not in (workdir / ".git" / "config").read_text(encoding="utf-8")


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_development_checkout_fetches_an_older_commit_by_id(
    tmp_path: Path, object_format: str
) -> None:
    # The branch has moved on since the run started: the ref fetch gives another commit, so
    # the step fetches the run's commit by its ID.
    env = git_env(tmp_path)
    server, older, _ = make_remote(tmp_path, object_format, env)
    workdir = tmp_path / "checkout"
    script = step_script(".github/workflows/ci.yml", "tests", "Check out the exact commit")
    assert run_step(script, workdir, env, SERVER=server, SHA=older, REF="refs/heads/main") == 0
    assert git("rev-parse", "HEAD", cwd=workdir, env=env) == older


@pytest.mark.parametrize(
    "sha",
    [
        "",
        "0" * 39,
        "0" * 41,
        "0" * 63,
        "0" * 65,
        "A" * 40,  # not lowercase
        "g" * 64,  # not hex
        "0" * 40 + "; touch injected",
    ],
)
@pytest.mark.parametrize(("workflow", "job", "name"), CHECKOUT_STEPS)
def test_malformed_commit_ids_stop_before_init(
    tmp_path: Path, sha: str, workflow: str, job: str, name: str
) -> None:
    env = git_env(tmp_path)
    workdir = tmp_path / "checkout"
    script = step_script(workflow, job, name)
    status = run_step(
        script, workdir, env, SERVER=(tmp_path / "none").as_uri(), SHA=sha, REF="refs/x"
    )
    assert status != 0
    assert not (workdir / ".git").exists()
    assert not (workdir / "injected").exists()


def test_every_checkout_step_is_covered() -> None:
    for workflow in (".github/workflows/ci.yml", ".github/workflows/release.yml"):
        for job, spec in _jobs(workflow).items():
            for line in spec.splitlines():
                if line.strip().startswith("- name: Check out"):
                    name = line.strip().removeprefix("- name: ")
                    assert (workflow, job, name) in CHECKOUT_STEPS
            # A plain `git init` would create a SHA-1 repository whatever the remote uses.
            assert "git init -q .\n" not in spec
