"""Release metadata tooling: version mapping, consistency, latest, notes."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release_tools.py"
DIGEST = "sha256:" + "ab" * 32
COMMIT = "0123456789abcdef0123456789abcdef01234567"
#: A SHA-256 repository's commit ID (64 hex characters).
COMMIT_SHA256 = "0123456789abcdef" * 4
IMAGE = "registry.example.test/owner/inventree-mcp"
ENV = {
    "GITHUB_API_URL": "https://api.example.test",
    "GITHUB_REPOSITORY": "owner/inventree-mcp",
    "RELEASE_TOKEN": "synthetic-release-token-9f2c",
}


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("release_tools", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["release_tools"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def rt() -> ModuleType:
    return load()


def project(tmp_path: Path, version: str, changelog: str) -> Path:
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "inventree-mcp"\nversion = "{version}"\n', encoding="utf-8"
    )
    (tmp_path / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    return tmp_path


CHANGELOG = """# Changelog

## [Unreleased]

### Added

- Not yet released.

## [0.1.0-rc.1] - 2026-12-01

### Added

- First release candidate.

### Known limitations

- Live verification pending.

## [0.0.9] - 2026-01-01

- Older.
"""


# ------------------------------------------------------------------ mapping


@pytest.mark.parametrize(
    ("tag", "python", "container", "prerelease"),
    [
        ("v0.1.0", "0.1.0", "0.1.0", False),
        ("v0.1.0-rc.1", "0.1.0rc1", "0.1.0-rc.1", True),
        ("v1.2.3-beta.4", "1.2.3b4", "1.2.3-beta.4", True),
        ("v10.0.12-alpha.2", "10.0.12a2", "10.0.12-alpha.2", True),
    ],
)
def test_canonical_mapping(
    rt: ModuleType, tag: str, python: str, container: str, prerelease: bool
) -> None:
    version = rt.Version.from_tag(tag)
    assert version.tag == tag
    assert version.python == python
    assert version.container_tag == container
    assert version.prerelease is prerelease
    assert rt.describe(version)["prerelease"] == ("true" if prerelease else "false")


@pytest.mark.parametrize(
    "tag",
    [
        "0.1.0",
        "v0.1",
        "v0.1.0rc1",
        "v0.1.0-rc1",
        "v0.1.0-rc.0",
        "v01.1.0",
        "v0.1.0-dev.1",
        "v0.1.0+build.5",
        "v0.1.0-rc.1\n",
        "main",
    ],
)
def test_other_tags_are_not_releases(rt: ModuleType, tag: str) -> None:
    with pytest.raises(rt.ReleaseError):
        rt.Version.from_tag(tag)


def test_ordering(rt: ModuleType) -> None:
    ordered = ["v0.1.0-alpha.1", "v0.1.0-beta.1", "v0.1.0-rc.1", "v0.1.0-rc.2", "v0.1.0", "v0.2.0"]
    keys = [rt.Version.from_tag(tag).sort_key() for tag in ordered]
    assert keys == sorted(keys)


# ------------------------------------------------------------------ consistency


def test_check_accepts_consistent_metadata(rt: ModuleType, tmp_path: Path) -> None:
    rt.check(rt.Version.from_tag("v0.1.0-rc.1"), project(tmp_path, "0.1.0rc1", CHANGELOG))


@pytest.mark.parametrize(
    ("version", "changelog", "message"),
    [
        ("0.1.0", CHANGELOG, "does not match"),
        ("0.1.0.dev0", CHANGELOG, "does not match"),
        ("0.1.0rc1", CHANGELOG.replace("[0.1.0-rc.1] - 2026-12-01", "[0.1.0-rc.2]"), "no section"),
        ("0.1.0rc1", CHANGELOG.replace(" - 2026-12-01", ""), "no ' - YYYY-MM-DD' date"),
        (
            "0.1.0rc1",
            "## [0.1.0-rc.1] - 2026-12-01\n\n## [0.0.9] - 2026-01-01\n",
            "is empty",
        ),
    ],
)
def test_check_refuses_inconsistent_metadata(
    rt: ModuleType, tmp_path: Path, version: str, changelog: str, message: str
) -> None:
    with pytest.raises(rt.ReleaseError, match=message):
        rt.check(rt.Version.from_tag("v0.1.0-rc.1"), project(tmp_path, version, changelog))


def test_repository_changelog_and_version_are_parseable(rt: ModuleType) -> None:
    # The working tree is not a release, so only the structure is checked here.
    assert rt.pyproject_version(ROOT / "pyproject.toml")
    assert "## [Unreleased]" in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


# ------------------------------------------------------------------ latest


@pytest.mark.parametrize(
    ("tag", "existing", "expected"),
    [
        ("v0.1.0", ["v0.1.0-rc.1", "v0.1.0"], True),
        ("v0.1.0", ["v0.1.0", "v0.2.0-rc.1"], True),  # a newer pre-release does not block
        ("v0.1.1", ["v0.1.0", "v0.2.0", "v0.1.1"], False),  # an older release never takes latest
        ("v0.1.0-rc.1", ["v0.1.0-rc.1"], False),  # pre-releases never take latest
        ("v1.0.0", ["v1.0.0", "not-a-version", "", "v0.9.9"], True),
    ],
)
def test_latest_moves_only_forward_and_only_for_regular_releases(
    rt: ModuleType, tag: str, existing: list[str], expected: bool
) -> None:
    assert rt.is_latest(rt.Version.from_tag(tag), existing) is expected


# ------------------------------------------------------------------ notes


def test_notes_contain_the_required_facts(rt: ModuleType, tmp_path: Path) -> None:
    root = project(tmp_path, "0.1.0rc1", CHANGELOG)
    text = rt.notes(
        rt.Version.from_tag("v0.1.0-rc.1"), root, image=IMAGE, digest=DIGEST, commit=COMMIT
    )
    for fact in (
        "v0.1.0-rc.1",
        "Pre-release",
        "0.1.0rc1",
        "API 570",
        f"{IMAGE}:0.1.0-rc.1",
        f"{IMAGE}@{DIGEST}",
        COMMIT,
        "docs/deployment.md",
        "First release candidate.",
        "Live verification pending.",
        "InvenTree 1.7.4 and 1.7.5",
        "local stdio and authenticated Streamable HTTP",
        "50 read-only tools",
        "Opt-in write mode adds 8",
    ):
        assert fact in text
    assert "stdio only" not in text
    assert "read-only tools only" not in text
    assert "Older." not in text
    assert "Not yet released." not in text


@pytest.mark.parametrize(
    ("image", "digest", "commit"),
    [
        ("not an image", DIGEST, COMMIT),
        (IMAGE, "sha256:short", COMMIT),
        (IMAGE, DIGEST, "abc123"),
        (IMAGE, DIGEST, "0" * 39),
        (IMAGE, DIGEST, "0" * 41),
        (IMAGE, DIGEST, "0" * 63),
        (IMAGE, DIGEST, "0" * 65),
        (IMAGE, DIGEST, COMMIT.upper()),
    ],
)
def test_notes_refuse_malformed_references(
    rt: ModuleType, tmp_path: Path, image: str, digest: str, commit: str
) -> None:
    root = project(tmp_path, "0.1.0rc1", CHANGELOG)
    with pytest.raises(rt.ReleaseError):
        rt.notes(
            rt.Version.from_tag("v0.1.0-rc.1"), root, image=image, digest=digest, commit=commit
        )


def test_cli_describe_and_errors(rt: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    assert rt.main(["describe", "v0.1.0-rc.1"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "python_version=0.1.0rc1" in lines
    assert "container_tag=0.1.0-rc.1" in lines
    assert rt.main(["describe", "v0.1"]) == 1
    assert "not a release tag" in capsys.readouterr().err


# ------------------------------------------------------------------ GitHub Releases API


class FakeResponse(io.BytesIO):
    status = 201

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class FakeOpener:
    def __init__(self, outcome: int | BaseException) -> None:
        self.outcome = outcome
        self.requests: list[urllib.request.Request] = []

    def open(self, request: urllib.request.Request, timeout: float) -> FakeResponse:
        self.requests.append(request)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        if self.outcome >= 400:
            raise urllib.error.HTTPError(request.full_url, self.outcome, "x", {}, io.BytesIO())  # type: ignore[arg-type]
        response = FakeResponse(b"{}")
        response.status = self.outcome
        return response


@pytest.fixture
def opener(monkeypatch: pytest.MonkeyPatch) -> dict[str, FakeOpener]:
    holder: dict[str, FakeOpener] = {}

    def build_opener(*handlers: Any) -> FakeOpener:
        return holder["opener"]

    monkeypatch.setattr(urllib.request, "build_opener", build_opener)
    return holder


@pytest.mark.parametrize(("status", "expected"), [(200, 0), (404, 1), (500, 2), (401, 2)])
def test_release_exists(
    rt: ModuleType, opener: dict[str, FakeOpener], status: int, expected: int
) -> None:
    opener["opener"] = FakeOpener(status)
    assert rt.release_exists(rt.Version.from_tag("v0.1.0-rc.1"), ENV) == expected
    request = opener["opener"].requests[0]
    assert request.full_url == (
        "https://api.example.test/repos/owner/inventree-mcp/releases/tags/v0.1.0-rc.1"
    )
    assert request.get_method() == "GET"
    assert request.get_header("Authorization") == "Bearer synthetic-release-token-9f2c"
    assert request.get_header("Accept") == "application/vnd.github+json"
    assert request.get_header("X-github-api-version") == "2022-11-28"


def test_create_release_payload(rt: ModuleType, opener: dict[str, FakeOpener]) -> None:
    opener["opener"] = FakeOpener(201)
    rt.create_release(rt.Version.from_tag("v0.1.0-rc.1"), "notes", ENV, latest=False)
    request = opener["opener"].requests[0]
    assert request.get_method() == "POST"
    assert request.full_url.endswith("/repos/owner/inventree-mcp/releases")
    assert isinstance(request.data, bytes)
    assert json.loads(request.data) == {
        "tag_name": "v0.1.0-rc.1",
        "name": "v0.1.0-rc.1",
        "body": "notes",
        "draft": False,
        "prerelease": True,
        "make_latest": "false",
    }


@pytest.mark.parametrize(("latest", "expected"), [(True, "true"), (False, "false")])
def test_create_release_marks_latest_only_when_asked(
    rt: ModuleType, opener: dict[str, FakeOpener], latest: bool, expected: str
) -> None:
    opener["opener"] = FakeOpener(201)
    rt.create_release(rt.Version.from_tag("v1.0.0"), "notes", ENV, latest=latest)
    data = opener["opener"].requests[0].data
    assert isinstance(data, bytes)
    assert json.loads(data)["make_latest"] == expected
    assert json.loads(data)["prerelease"] is False


def test_a_prerelease_is_never_marked_latest(rt: ModuleType, opener: dict[str, FakeOpener]) -> None:
    opener["opener"] = FakeOpener(201)
    with pytest.raises(rt.ReleaseError):
        rt.create_release(rt.Version.from_tag("v1.0.0-rc.1"), "notes", ENV, latest=True)
    assert opener["opener"].requests == []


@pytest.mark.parametrize("outcome", [409, 403, urllib.error.URLError("down")])
def test_create_release_failure_is_reported_without_the_token(
    rt: ModuleType, opener: dict[str, FakeOpener], outcome: int | BaseException
) -> None:
    opener["opener"] = FakeOpener(outcome)
    with pytest.raises(rt.ReleaseError) as caught:
        rt.create_release(rt.Version.from_tag("v0.1.0"), "notes", ENV, latest=False)
    assert "synthetic-release-token" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"GITHUB_API_URL": "http://api.example.test"},
        {"GITHUB_API_URL": "https://api.example.test/sub"},
        {"GITHUB_API_URL": ""},
        {"GITHUB_REPOSITORY": "owner/repo/extra"},
        {"RELEASE_TOKEN": ""},
    ],
)
def test_api_configuration_is_validated(
    rt: ModuleType, opener: dict[str, FakeOpener], overrides: dict[str, str]
) -> None:
    opener["opener"] = FakeOpener(201)
    with pytest.raises(rt.ReleaseError):
        rt.create_release(
            rt.Version.from_tag("v0.1.0"), "notes", {**ENV, **overrides}, latest=False
        )
    assert opener["opener"].requests == []


def test_cli_notes_are_utf8_whatever_the_locale(tmp_path: Path) -> None:
    root = project(tmp_path, "0.1.0rc1", CHANGELOG.replace("First release", "First ≤ release"))
    completed = subprocess.run(  # noqa: S603 - this interpreter, a repository script
        [
            sys.executable,
            str(SCRIPT),
            "--root",
            str(root),
            "notes",
            "v0.1.0-rc.1",
            "--image",
            IMAGE,
            "--digest",
            DIGEST,
            "--commit",
            COMMIT,
        ],
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "ascii"},
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "First ≤ release" in completed.stdout.decode("utf-8")


@pytest.mark.parametrize("commit", [COMMIT, COMMIT_SHA256])
def test_notes_accept_sha1_and_sha256_commit_ids(
    rt: ModuleType, tmp_path: Path, commit: str
) -> None:
    root = project(tmp_path, "0.1.0rc1", CHANGELOG)
    text = rt.notes(
        rt.Version.from_tag("v0.1.0-rc.1"), root, image=IMAGE, digest=DIGEST, commit=commit
    )
    assert f"**Source commit:** `{commit}`" in text
