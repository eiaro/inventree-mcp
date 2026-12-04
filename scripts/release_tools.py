"""Release metadata tooling for CI. Standard library only.

Canonical version mapping (docs/releasing.md):

=================  ==============  =========
Purpose            Release         Candidate
=================  ==============  =========
Git tag            ``v0.1.0``      ``v0.1.0-rc.1``
Python package     ``0.1.0``       ``0.1.0rc1``
MCP server         ``0.1.0``       ``0.1.0rc1``
Container tag      ``0.1.0``       ``0.1.0-rc.1``
GitHub release     ``v0.1.0``      ``v0.1.0-rc.1``
CHANGELOG heading  ``[0.1.0]``     ``[0.1.0-rc.1]``
=================  ==============  =========

Pre-release kinds: ``alpha`` → ``a``, ``beta`` → ``b``, ``rc`` → ``rc``. Nothing else is a
release (no dev, post or local versions, no build metadata).

Subcommands:

* ``describe TAG``: print ``key=value`` lines for ``$GITHUB_OUTPUT``.
* ``check TAG``: require ``pyproject.toml`` and a dated CHANGELOG section to match the tag.
* ``latest TAG``: print ``true`` only for a regular release that is the highest regular
  version among the given Git tags (read from stdin, one per line).
* ``notes TAG --image REF --digest DIGEST --commit SHA``: print the release notes, built from
  the CHANGELOG section.
* ``release-exists TAG``: exit 0 if the GitHub release exists, 1 if not, 2 if unknown.
* ``create-release TAG --notes-file FILE --latest true|false``: create the GitHub release
  (pre-release flag from the tag; ``--latest`` marks it as the repository's latest release).
  The token is read from ``RELEASE_TOKEN``, never from the command line.

The MCP server identity needs no separate check: ``inventree_mcp.__version__`` is read from
the installed distribution metadata, so it always equals ``pyproject.toml``. The container
verification compares ``inventree-mcp --version`` with the expected Python version.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from http.client import HTTPMessage
from pathlib import Path
from typing import IO, Final

TAG_PATTERN: Final = re.compile(
    r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-(alpha|beta|rc)\.([1-9][0-9]*))?"
)
_PEP440_SUFFIX: Final = {"alpha": "a", "beta": "b", "rc": "rc"}
_PRE_ORDER: Final = {"alpha": 0, "beta": 1, "rc": 2}
_HEADING: Final = re.compile(r"^## \[(?P<version>[^\]]+)\](?P<rest>.*)$")
_DATED: Final = re.compile(r"^ - \d{4}-\d{2}-\d{2}$")
SUPPORTED_API: Final = "InvenTree 1.7.4 and 1.7.5, API 570 (ADR-0011)"
DEPLOYMENT_DOC: Final = "docs/deployment.md"


class ReleaseError(Exception):
    """A release precondition is not met. The message is safe to print."""


@dataclass(frozen=True, slots=True)
class Version:
    major: int
    minor: int
    patch: int
    pre_kind: str | None = None
    pre_number: int | None = None

    @classmethod
    def from_tag(cls, tag: str) -> Version:
        match = TAG_PATTERN.fullmatch(tag)
        if match is None:
            raise ReleaseError(
                f"tag {tag!r} is not a release tag (vX.Y.Z or vX.Y.Z-alpha|beta|rc.N)"
            )
        major, minor, patch, kind, number = match.groups()
        return cls(int(major), int(minor), int(patch), kind, int(number) if number else None)

    @property
    def prerelease(self) -> bool:
        return self.pre_kind is not None

    @property
    def semver(self) -> str:
        core = f"{self.major}.{self.minor}.{self.patch}"
        return core if self.pre_kind is None else f"{core}-{self.pre_kind}.{self.pre_number}"

    @property
    def tag(self) -> str:
        return f"v{self.semver}"

    @property
    def python(self) -> str:
        core = f"{self.major}.{self.minor}.{self.patch}"
        if self.pre_kind is None:
            return core
        return f"{core}{_PEP440_SUFFIX[self.pre_kind]}{self.pre_number}"

    @property
    def container_tag(self) -> str:
        return self.semver

    def sort_key(self) -> tuple[int, int, int, int, int]:
        if self.pre_kind is None:
            return (self.major, self.minor, self.patch, 3, 0)
        return (
            self.major,
            self.minor,
            self.patch,
            _PRE_ORDER[self.pre_kind],
            self.pre_number or 0,
        )


def describe(version: Version) -> dict[str, str]:
    return {
        "tag": version.tag,
        "python_version": version.python,
        "container_tag": version.container_tag,
        "prerelease": "true" if version.prerelease else "false",
        "release_name": version.tag,
    }


def pyproject_version(path: Path) -> str:
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    value = data.get("project", {}).get("version")
    if not isinstance(value, str):
        raise ReleaseError("pyproject.toml has no [project] version")
    return value


def changelog_section(text: str, version: Version) -> str:
    """Return the body of ``## [<semver>] - YYYY-MM-DD``; refuse a missing or undated one."""
    lines = text.splitlines()
    start: int | None = None
    for index, line in enumerate(lines):
        heading = _HEADING.match(line)
        if heading is None:
            continue
        if start is not None:
            return "\n".join(lines[start:index]).strip()
        if heading.group("version") == version.semver:
            if not _DATED.match(heading.group("rest")):
                raise ReleaseError(
                    f"CHANGELOG.md section [{version.semver}] has no ' - YYYY-MM-DD' date"
                )
            start = index + 1
    if start is None:
        raise ReleaseError(f"CHANGELOG.md has no section [{version.semver}]")
    return "\n".join(lines[start:]).strip()


def check(version: Version, root: Path) -> None:
    declared = pyproject_version(root / "pyproject.toml")
    if declared != version.python:
        raise ReleaseError(
            f"pyproject.toml version {declared!r} does not match tag {version.tag!r} "
            f"(expected {version.python!r})"
        )
    body = changelog_section((root / "CHANGELOG.md").read_text(encoding="utf-8"), version)
    if not body:
        raise ReleaseError(f"CHANGELOG.md section [{version.semver}] is empty")


def is_latest(version: Version, tags: Iterable[str]) -> bool:
    """``latest`` moves only to a regular release that no other regular release exceeds."""
    if version.prerelease:
        return False
    for raw in tags:
        tag = raw.strip()
        if not tag or TAG_PATTERN.fullmatch(tag) is None:
            continue
        other = Version.from_tag(tag)
        if not other.prerelease and other.sort_key() > version.sort_key():
            return False
    return True


_IMAGE_REF: Final = re.compile(r"[a-z0-9.-]+(?::[0-9]+)?/[a-z0-9._/-]+")
_DIGEST: Final = re.compile(r"sha256:[0-9a-f]{64}")
#: A full commit object ID: SHA-1 (40 hex) or SHA-256 (64 hex) repositories.
_COMMIT: Final = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def notes(version: Version, root: Path, *, image: str, digest: str, commit: str) -> str:
    if _IMAGE_REF.fullmatch(image) is None:
        raise ReleaseError("image reference is malformed")
    if _DIGEST.fullmatch(digest) is None:
        raise ReleaseError("digest must be sha256:<64 hex>")
    if _COMMIT.fullmatch(commit) is None:
        raise ReleaseError("commit must be a full commit ID (40 or 64 hex characters)")
    body = changelog_section((root / "CHANGELOG.md").read_text(encoding="utf-8"), version)
    kind = "Pre-release (release candidate)" if version.prerelease else "Regular release"
    return "\n".join(
        [
            f"# inventree-mcp {version.tag}",
            "",
            f"- **Release type:** {kind}",
            f"- **Python package version:** `{version.python}`",
            f"- **Supported InvenTree API:** {SUPPORTED_API}",
            "- **Transports:** local stdio and authenticated Streamable HTTP (OAuth 2.1 bearer "
            "tokens). Both expose the same tools.",
            "- **Access:** 50 read-only tools by default. Opt-in write mode adds 8 plan/apply "
            "tools on both transports; remote plans are isolated per authenticated client.",
            f"- **Container image:** `{image}:{version.container_tag}`",
            f"- **Image digest:** `{digest}`",
            f"- **Pinned reference:** `{image}@{digest}`",
            f"- **Source commit:** `{commit}`",
            f"- **Deployment and rollback:** `{DEPLOYMENT_DOC}`",
            "",
            "## Changes, verification status and known limitations",
            "",
            body,
            "",
        ]
    )


# ------------------------------------------------------------------ GitHub Releases API
#
# Endpoints (GitHub REST API, version 2022-11-28):
#   GET  /repos/{owner}/{repo}/releases/tags/{tag}   (200 exists, 404 absent)
#   POST /repos/{owner}/{repo}/releases              (201 created)
# The base URL comes from GITHUB_API_URL (set by the runner), must be an https origin, and
# redirects are refused. The token comes from RELEASE_TOKEN and is sent only as a header.

API_VERSION: Final = "2022-11-28"
_REPOSITORY: Final = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
EXISTS: Final = 0
ABSENT: Final = 1
LOOKUP_FAILED: Final = 2


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> None:
        return None


def _api(environ: Mapping[str, str]) -> tuple[str, str, str]:
    server = environ.get("GITHUB_API_URL", "")
    repository = environ.get("GITHUB_REPOSITORY", "")
    token = environ.get("RELEASE_TOKEN", "")
    parsed = urllib.parse.urlsplit(server)
    if parsed.scheme != "https" or not parsed.hostname or parsed.path not in ("", "/"):
        raise ReleaseError("GITHUB_API_URL must be an https origin")
    if _REPOSITORY.fullmatch(repository) is None:
        raise ReleaseError("GITHUB_REPOSITORY must be owner/name")
    if not token:
        raise ReleaseError("RELEASE_TOKEN is not set")
    return f"https://{parsed.netloc}/repos/{repository}", token, repository


def _request(
    url: str, token: str, *, method: str = "GET", body: bytes | None = None
) -> tuple[int, bytes]:
    request = urllib.request.Request(  # noqa: S310 - https origin checked in _api
        url, data=body, method=method
    )
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("X-GitHub-Api-Version", API_VERSION)
    request.add_header("User-Agent", "inventree-mcp-release-tools")
    if body is not None:
        request.add_header("Content-Type", "application/json")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=30) as response:
            return int(response.status), bytes(response.read(1_000_000))
    except urllib.error.HTTPError as error:
        status = int(error.code)
        error.close()
    except (urllib.error.URLError, TimeoutError, OSError):
        status = 0
    # Mapped outside the except block: no exception chain carries the request.
    return status, b""


def release_exists(version: Version, environ: Mapping[str, str]) -> int:
    base, token, _ = _api(environ)
    tag = urllib.parse.quote(version.tag, safe="")
    status, _ = _request(f"{base}/releases/tags/{tag}", token)
    if status == HTTPStatus.OK:
        return EXISTS
    if status == HTTPStatus.NOT_FOUND:
        return ABSENT
    return LOOKUP_FAILED


def create_release(
    version: Version, notes_text: str, environ: Mapping[str, str], *, latest: bool
) -> None:
    if latest and version.prerelease:
        raise ReleaseError("a pre-release is never the latest release")
    base, token, _ = _api(environ)
    payload = {
        "tag_name": version.tag,
        "name": version.tag,
        "body": notes_text,
        "draft": False,
        "prerelease": version.prerelease,
        "make_latest": "true" if latest else "false",
    }
    status, _ = _request(
        f"{base}/releases", token, method="POST", body=json.dumps(payload).encode("utf-8")
    )
    if status != HTTPStatus.CREATED:
        raise ReleaseError(f"creating the GitHub release failed (HTTP {status or 'no response'})")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Release metadata tooling.")
    parser.add_argument("--root", type=Path, default=Path())
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("describe", "check", "latest", "release-exists"):
        commands.add_parser(name).add_argument("tag")
    notes_parser = commands.add_parser("notes")
    notes_parser.add_argument("tag")
    notes_parser.add_argument("--image", required=True)
    notes_parser.add_argument("--digest", required=True)
    notes_parser.add_argument("--commit", required=True)
    create_parser = commands.add_parser("create-release")
    create_parser.add_argument("tag")
    create_parser.add_argument("--notes-file", type=Path, required=True)
    create_parser.add_argument("--latest", choices=("true", "false"), required=True)
    args = parser.parse_args(argv)
    try:
        version = Version.from_tag(args.tag)
        if args.command == "describe":
            print("\n".join(f"{key}={value}" for key, value in describe(version).items()))
        elif args.command == "check":
            check(version, args.root)
            print(f"release metadata consistent for {version.tag} ({version.python})")
        elif args.command == "latest":
            print("true" if is_latest(version, sys.stdin) else "false")
        elif args.command == "release-exists":
            return release_exists(version, os.environ)
        elif args.command == "create-release":
            create_release(
                version,
                args.notes_file.read_text(encoding="utf-8"),
                os.environ,
                latest=args.latest == "true",
            )
            print(f"created GitHub release {version.tag} (prerelease={version.prerelease})")
        else:
            text = notes(
                version, args.root, image=args.image, digest=args.digest, commit=args.commit
            )
            # Always UTF-8, whatever the job's locale: the CHANGELOG is UTF-8 text.
            sys.stdout.buffer.write(text.encode("utf-8"))
            sys.stdout.flush()
    except ReleaseError as exc:
        print(f"release_tools: {exc}", file=sys.stderr)
        return LOOKUP_FAILED if args.command == "release-exists" else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
