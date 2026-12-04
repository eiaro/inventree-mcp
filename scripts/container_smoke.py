"""Verify a built container image before publication. Standard library only.

Usage (on a host with the Docker CLI and the image present locally):

    python3 scripts/container_smoke.py --image IMAGE[:TAG] --expect-version 0.1.0rc1 \
        [--expect-revision <full commit SHA>]

Checks, all with synthetic configuration and without network access to anything real:

1. Image configuration: non-root ``User``, the expected entry point, no exposed ports, no
   ``INVENTREE_*`` environment baked in, the OCI labels present (and matching, when given).
2. ``--version`` prints the expected version and exits 0, with nothing on stderr.
3. The runtime identity is uid 10001, not root.
4. Missing configuration: exit status 3, empty stdout, a diagnostic on stderr.
5. An invalid token value: exit status 3, and the value is not echoed. The HTTP transport
   without its OAuth settings: exit status 3 (fail closed).
6. The in-image MCP self-test (``scripts/container_selftest.py``) under ``--network none``,
   a read-only root filesystem, no capabilities and ``no-new-privileges``: protocol
   negotiation, the expected default and write-mode local tools, ``get_server_info``
   against a synthetic HTTPS InvenTree on the container's loopback, clean exit on stdin
   EOF, stdout carrying JSON-RPC only.
7. Filesystem inspection: no development tools, no uv, no tests, no Git metadata, no dotenv,
   token or key files.

Prints one JSON summary and exits 0 only if every check passed.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

EXPECTED_USER: Final = "10001:10001"
EXPECTED_UID: Final = "10001"
EXPECTED_ENTRYPOINT: Final = ["inventree-mcp"]
EXIT_CONFIGURATION: Final = 3
REQUIRED_LABELS: Final = (
    "org.opencontainers.image.version",
    "org.opencontainers.image.source",
    "org.opencontainers.image.revision",
    "org.opencontainers.image.created",
)
INVALID_TOKEN_FRAGMENT: Final = "SMOKE9e1f4c7a2b"  # noqa: S105 - synthetic
SELFTEST: Final = Path(__file__).with_name("container_selftest.py")
HARDENED: Final = (
    "--network",
    "none",
    "--read-only",
    "--tmpfs",
    "/tmp:rw,nosuid,nodev,size=16m",  # noqa: S108 - the container's own tmpfs
    "--cap-drop",
    "ALL",
    "--security-opt",
    "no-new-privileges",
)
FILESYSTEM_CHECK: Final = r"""
import importlib.util, json, os, shutil
found = []
for module in ("pytest", "ruff", "mypy", "pip_audit", "coverage", "pip"):
    if importlib.util.find_spec(module) is not None:
        found.append("module:" + module)
for tool in ("uv", "uvx", "git", "pip", "pip3"):
    if shutil.which(tool):
        found.append("tool:" + tool)
for path in ("/src", "/tests", "/opt/venv/tests", "/.git", "/root/.cache"):
    if os.path.exists(path):
        found.append("path:" + path)
names = {".env", ".git", "uv.lock", "cert.pem", "key.pem"}
suffixes = (".token", ".key")
for root in ("/opt", "/home", "/root", "/etc/inventree-mcp", "/run", "/srv", "/app"):
    for current, dirs, files in os.walk(root):
        for name in files + dirs:
            if name in names or name.startswith(".env.") or name.endswith(suffixes):
                found.append("file:" + os.path.join(current, name))
print(json.dumps({"unexpected": found}))
"""


def _docker() -> str:
    found = shutil.which("docker")
    if found is None:
        raise SystemExit("container_smoke: the docker CLI is not on PATH")
    return found


def _run(
    args: Sequence[str], *, stdin: str | None = "", timeout: float = 120
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - the docker CLI with fixed, non-shell arguments
        [_docker(), *args],
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )


def check_config(
    config: dict[str, Any], *, version: str, revision: str | None, failures: list[str]
) -> None:
    if config.get("User") != EXPECTED_USER:
        failures.append(f"image user is {config.get('User')!r}, expected {EXPECTED_USER!r}")
    if config.get("Entrypoint") != EXPECTED_ENTRYPOINT:
        failures.append("unexpected entry point")
    if config.get("ExposedPorts"):
        failures.append("the image exposes ports")
    if any(str(item).startswith("INVENTREE_") for item in config.get("Env") or []):
        failures.append("INVENTREE_* configuration is baked into the image")
    labels = config.get("Labels") or {}
    for label in REQUIRED_LABELS:
        if not labels.get(label):
            failures.append(f"missing OCI label {label}")
    if labels.get("org.opencontainers.image.version") not in (None, version):
        failures.append("OCI version label does not match the expected version")
    if revision is not None and labels.get("org.opencontainers.image.revision") != revision:
        failures.append("OCI revision label does not match the expected commit")


def smoke(image: str, *, version: str, revision: str | None) -> dict[str, Any]:
    failures: list[str] = []
    summary: dict[str, Any] = {"check": "container-smoke", "image": image, "failures": failures}

    inspected = _run(["image", "inspect", "--format", "{{json .Config}}", image])
    if inspected.returncode != 0:
        failures.append("image not found locally")
        summary["passed"] = False
        return summary
    check_config(
        json.loads(inspected.stdout), version=version, revision=revision, failures=failures
    )

    shown = _run(["run", "--rm", *HARDENED, image, "--version"])
    summary["version_output"] = shown.stdout.strip()
    if shown.returncode != 0 or shown.stdout.strip() != f"inventree-mcp {version}":
        failures.append("--version did not report the expected version")
    if shown.stderr.strip():
        failures.append("--version wrote to stderr")

    identity = _run(["run", "--rm", *HARDENED, "--entrypoint", "id", image, "-u"])
    summary["runtime_uid"] = identity.stdout.strip()
    if identity.stdout.strip() != EXPECTED_UID:
        failures.append("the container does not run as uid 10001")

    missing = _run(["run", "--rm", "-i", *HARDENED, image])
    summary["missing_config_exit"] = missing.returncode
    if missing.returncode != EXIT_CONFIGURATION:
        failures.append("missing configuration did not exit with status 3")
    if missing.stdout:
        failures.append("missing configuration wrote to stdout")
    if not missing.stderr.startswith("inventree-mcp: "):
        failures.append("missing configuration gave no diagnostic on stderr")

    bad_token = f"bad token {INVALID_TOKEN_FRAGMENT}"
    invalid = _run(
        [
            "run",
            "--rm",
            "-i",
            *HARDENED,
            "-e",
            "INVENTREE_BASE_URL=https://inventree.invalid",
            "-e",
            f"INVENTREE_API_TOKEN={bad_token}",
            image,
        ]
    )
    summary["invalid_config_exit"] = invalid.returncode
    if invalid.returncode != EXIT_CONFIGURATION:
        failures.append("an invalid token did not exit with status 3")
    if INVALID_TOKEN_FRAGMENT in invalid.stdout + invalid.stderr:
        failures.append("the invalid token value was echoed")

    # The HTTP transport must refuse to start without its authentication settings.
    unauthenticated = _run(
        [
            "run",
            "--rm",
            *HARDENED,
            "-e",
            "INVENTREE_MCP_TRANSPORT=http",
            "-e",
            "INVENTREE_BASE_URL=https://inventree.invalid",
            "-e",
            "INVENTREE_API_TOKEN=synthetic-smoke-token",
            image,
        ]
    )
    summary["http_without_auth_exit"] = unauthenticated.returncode
    if unauthenticated.returncode != EXIT_CONFIGURATION:
        failures.append("the HTTP transport started without authentication settings")

    selftest = _run(
        [
            "run",
            "--rm",
            "-i",
            *HARDENED,
            "--entrypoint",
            "python",
            image,
            "-c",
            SELFTEST.read_text(encoding="utf-8"),
        ],
        timeout=180,
    )
    try:
        result = json.loads(selftest.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        result = {"passed": False, "failures": ["self-test printed no summary"]}
    summary["selftest"] = result
    if selftest.returncode != 0 or result.get("passed") is not True:
        failures.append("the in-image MCP self-test failed")
    if result.get("server_version") != version:
        failures.append("the MCP server identity does not report the expected version")

    listing = _run(
        ["run", "--rm", *HARDENED, "--entrypoint", "python", image, "-c", FILESYSTEM_CHECK]
    )
    try:
        unexpected = json.loads(listing.stdout)["unexpected"]
    except (json.JSONDecodeError, KeyError):
        unexpected = ["filesystem check printed no result"]
    summary["unexpected_files"] = unexpected
    if listing.returncode != 0 or unexpected:
        failures.append("unexpected files or tools in the image")

    summary["passed"] = not failures
    return summary


#: A full commit object ID: SHA-1 (40 hex) or SHA-256 (64 hex) repositories.
_SHA: Final = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify a built inventree-mcp image.")
    parser.add_argument("--image", required=True)
    parser.add_argument("--expect-version", required=True)
    parser.add_argument("--expect-revision")
    args = parser.parse_args(argv)
    if args.expect_revision is not None and _SHA.fullmatch(args.expect_revision) is None:
        parser.error("--expect-revision must be a full commit ID (40 or 64 hex characters)")
    summary = smoke(args.image, version=args.expect_version, revision=args.expect_revision)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
