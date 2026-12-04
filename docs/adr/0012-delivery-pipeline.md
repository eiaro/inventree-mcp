# ADR-0012: Delivery pipeline (GitHub Actions, container image, releases)

- **Status:** Accepted (2026-12-04), amended for the GitHub migration (see below).

> **Amendment: GitHub migration (2026-12-04).** The pipeline was first implemented on a
> self-hosted Gitea instance (Gitea Actions, its container registry and Gitea Releases),
> where it was operationally verified by main-branch image publication and two
> pre-releases. For the public repository it moved to GitHub Actions on GitHub-hosted
> runners, the GitHub Container Registry and GitHub Releases. The gates, the publication
> rules and the fail-closed behaviour are unchanged.

> **Amendment (2026-12-04).** Development CI runs pytest on Python 3.14 only. The full
> Python 3.13 and 3.14 quality gates run for `v*` tags and for manual dispatches of the
> release workflow before tagging. The server supports stdio and authenticated Streamable
> HTTP (ADR-0009); the image exposes no port, and HTTP mode listens only when configured.

## Context

The project needs repeatable Linux verification, traceable container images and versioned
releases. The public repository is hosted on GitHub
(<https://github.com/eiaro/inventree-mcp>).

## Decision

1. **CI platform.** GitHub Actions on GitHub-hosted runners (`ubuntu-latest`). Workflows
   live in `.github/workflows/`. There are no third-party actions: checkout is plain git with
   the run's token, and the gates are plain shell (`scripts/ci/quality.sh`). That avoids
   the supply chain of external actions. Any action added later must be pinned to a full
   commit SHA.
2. **Quality gates.** All jobs run on Linux; the test and quality jobs run in uv job
   containers pinned by digest.
   - Development CI (pushes and pull requests) runs pytest on Python 3.14.
   - Release quality gates run on Python 3.13 and 3.14 for `v*` tags, and for manual
     dispatches of the release workflow before tagging: lock check, locked installation,
     Ruff format and lint, mypy, pytest, pytest under `-O`, coverage reporting and the
     dependency audit (`scripts/ci/quality.sh`). Coverage is informational.
3. **Privilege separation.**
   - Workflows default to `permissions: contents: read`.
   - Pull requests and branch pushes run only the unprivileged `tests` job.
   - Image build and publication run only for `main` and for `v*` tags whose commit is on
     `main`. Only these jobs receive `packages: write`, and only the release job receives
     `contents: write`.
   - The only credential is the run's `GITHUB_TOKEN`; no long-lived token or repository
     secret is used.
4. **Image.**
   - A multi-stage Dockerfile: uv-built, locked runtime dependencies in `/opt/venv`, on a
     digest-pinned `python:3.14-slim-trixie`, referenced in literal `FROM` lines so that
     Dependabot can propose updates.
   - Non-root (uid 10001), no pip, no exposed port, and configuration only from the
     environment. The default stdio mode has no network listener; HTTP mode
     (`--transport http`) listens on its configured address and requires authentication
     settings, or it refuses to start.
   - An allowlist `.dockerignore`.
5. **Verification before publication.** The real image is run: configuration, identity,
   exit statuses, refusal of HTTP mode without authentication settings, and an in-image MCP
   self-test of the read-only and write-mode tool catalogs against a synthetic HTTPS
   InvenTree with `--network none`.
6. **Registry and tags.** Images are published to `ghcr.io/eiaro/inventree-mcp`.
   - `sha-<full SHA>` and `main` for main commits.
   - Version tags from releases.
   - `latest` only for the newest regular release.
   - Version and commit tags are never overwritten. A tag that already exists is reused
     only when its revision label matches.
7. **Versioning.**
   - SemVer Git tags (`v0.1.0-rc.1`) map to PEP 440 package versions (`0.1.0rc1`) and to
     container tags (`0.1.0-rc.1`).
   - One authoritative version, in `pyproject.toml`; the server identity reads the package
     metadata.
8. **Releases.** A tag-triggered workflow re-runs every gate for the tagged commit, then:
   1. refuses to continue if a GitHub Release for the tag already exists, or if that cannot
      be determined;
   2. publishes and verifies the image;
   3. moves `latest` (newest regular release only);
   4. creates the GitHub Release (GitHub Releases API), with notes from the CHANGELOG and
      the digest, marked as the latest release only when `latest` moved.

   Any failure stops the workflow before the Release exists.
9. **Deployment** is manual, by digest. Rollback restores the previous digest.
10. **Dependency updates.** Dependabot checks the uv, GitHub Actions and Docker ecosystems
    weekly; minor and patch updates are grouped, major updates are separate.

## Alternatives considered

- **Self-hosted runners.** Not needed: GitHub-hosted runners provide Docker and are
  ephemeral, which removes the shared-daemon risk of the earlier self-hosted setup.
- **Third-party actions** (checkout, docker/login, docker/build-push). Rejected: plain
  commands suffice, and external code would join the supply chain.
- **A personal access token for the registry or releases.** Rejected: the run's
  `GITHUB_TOKEN` with job-level permissions is sufficient and expires with the run.
- **Registry-side tag immutability.** Not relied on. Overwrite protection uses existence
  checks, revision labels, protected tags and `main`, job-scoped package permission, and
  workflow concurrency (`docs/releasing.md`, guarantees).

## Consequences

- Branch and tag protection, and the restriction of write access, are part of the security
  model: anyone who can push to `main` or create a `v*` tag can publish.
- Images are traceable (labels, digests in the notes), but not bit-for-bit reproducible.
- A failed release never leaves a GitHub Release behind. Recovery is re-running the
  workflow, with the reuse rule above.
- Routine development verification relies on CI; the Python 3.13 and 3.14 matrix runs at
  release qualification.
