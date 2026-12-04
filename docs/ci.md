# Continuous integration

CI runs on GitHub Actions with GitHub-hosted runners and publishes images to the GitHub
Container Registry (`ghcr.io/eiaro/inventree-mcp`). Releases are described in
[releasing.md](releasing.md).

## Runners and actions

| Job | Runner | Environment |
|---|---|---|
| `tests` (development), `quality` (release and manual pre-tag runs) | `ubuntu-latest` | a digest-pinned uv job container with git and the required interpreter |
| `image` (main), `release` (tags) | `ubuntu-latest` | the runner itself: git, `python3` and the Docker CLI |

- **No third-party actions.** The checkout is plain git with the run's own token, passed
  through git configuration environment variables and never persisted. The local
  repository is initialised with the remote's object format (SHA-1 or SHA-256, derived from
  the length of the run's commit ID); any other commit ID stops the job. If an action is
  ever added, pin it to a full commit SHA; Dependabot then proposes updates.
- **Ephemeral runners.** Each job gets a fresh virtual machine, so no images or credentials
  survive a run. The image jobs log out of the registry when they finish.

## Permissions and runner security

- **Least privilege.** Both workflows set `permissions: contents: read` at the top level.
  Only the trusted publication jobs widen it:
  - `image` (`ci.yml`): `packages: write`;
  - `release` (`release.yml`): `packages: write` and `contents: write` (GitHub Release).
- **Restricted triggers.** The image job runs only for pushes to `main`. The release job
  runs only for `v*` tags whose commit is on `main`.
- **No elevated token for untrusted code.** Pull requests and other branches run only
  `tests`, with a read-only token. Pull requests from forks never receive write
  permission or secrets.
- **No secrets.** The workflows use only the run's `GITHUB_TOKEN`. No repository secret is
  required.
- **Contained runs.** Image verification runs the built image with `--network none`,
  `--read-only`, `--cap-drop ALL` and `no-new-privileges`, with no bind mounts.
- **No InvenTree access.** No job has InvenTree credentials, and the test suite blocks
  real network access.
- **No credentials in images.** Published images are publicly pullable, so image
  verification checks that they contain no credentials, configuration or inventory data.

Anyone who can push a branch can edit a workflow on it, so the real protection is who can
push. Keep repository write access restricted, protect `main` and `v*` tags with rulesets,
and review workflow changes in pull requests.

## Workflows

| File | Trigger | Jobs |
|---|---|---|
| `.github/workflows/ci.yml` | push to any branch; pull request | `tests` (Python 3.14) → `image` (main only: build, smoke-test and publish `sha-<full SHA>` and `main`) |
| `.github/workflows/release.yml` | push of a tag matching `v*` | `quality` (Python 3.13 and 3.14) → `release` (metadata checks, build, smoke-test and publish; update `latest` for the newest regular release; create the GitHub Release) |
| `.github/workflows/release.yml` | manual dispatch (`workflow_dispatch`) on the intended branch or ref | `quality` (Python 3.13 and 3.14) only |

### Development tests and release quality gates

Development CI runs `uv run --locked pytest` using Python 3.14. Main then builds and
smoke-tests the image before publishing.

Tag-triggered and manual release quality jobs both run `scripts/ci/quality.sh` in the
pinned Python 3.13 and 3.14 containers:

| Gate | Command | Blocking |
|---|---|---|
| Lock file current | `uv lock --check` | yes |
| Locked installation | `uv sync --locked` | yes |
| Format | `uv run ruff format --check` | yes |
| Lint | `uv run ruff check` | yes |
| Types | `uv run mypy` | yes |
| Tests | `uv run pytest` | yes |
| Tests under `-O` | `uv run python -O -m pytest -W ignore::pytest.PytestConfigWarning` | yes |
| Branch coverage | `uv run coverage run -m pytest -q` and `uv run coverage report` | yes, with no coverage threshold |
| Dependency audit | `uv export … -o .audit-requirements.txt` and `uv run pip-audit --strict --require-hashes --disable-pip -r .audit-requirements.txt` | yes (runtime dependencies) |

Before tagging, manually run the **release** workflow (Actions → *release* → *Run
workflow*) on the branch containing the intended commit. Both matrix jobs must pass. The
manual run performs no image builds or publication. The tag push repeats the gates for the
tagged commit.

The job containers run as root. The POSIX token-file permission tests skip themselves
there, as designed. They can run during targeted verification on non-root Linux.

### Image build and verification

- `scripts/ci/build_image.sh` runs `docker build --pull` with the OCI labels.
  `created` is the **commit time**, not the build time. `source` is
  `https://github.com/eiaro/inventree-mcp`, which links the GHCR package to the repository.
- `scripts/container_smoke.py` checks the built image before anything is pushed:
  1. configuration: user `10001:10001`, the entry point, no exposed ports, no `INVENTREE_*`
     environment, the OCI labels and their values;
  2. `--version`;
  3. uid 10001;
  4. missing configuration: exit 3, empty stdout;
  5. an invalid token: exit 3, not echoed;
  6. the in-image MCP self-test (`scripts/container_selftest.py`), run under
     `--network none`, a read-only root filesystem, `--cap-drop ALL` and
     `no-new-privileges`: initialise, list exactly the expected read tools (and, in write
     mode, the write tools), call `get_server_info` against a synthetic HTTPS InvenTree,
     and exit cleanly on EOF with stdout carrying JSON-RPC only;
  7. a filesystem inspection: no dev tools, pip, uv, git, tests, dotenv, token or key files.

### Publication (main)

After Python 3.14 pytest, the Docker build and container smoke tests pass:

- **`sha-<full commit ID>`** (40 hex characters for SHA-1, 64 for SHA-256 repositories) is pushed. It is never overwritten: if it already exists, the
  job checks that its revision label matches the commit, and reuses it.
- **`main`** is moved. It is the moving development tag.
- **`latest` is never touched by `ci.yml`.**

`scripts/ci/image_exists.sh` distinguishes an absent tag from a failed lookup; any lookup
error stops the job (fail closed).

Releases are covered in [releasing.md](releasing.md).

## Credentials

| Name | Kind | Used by | Permission |
|---|---|---|---|
| `GITHUB_TOKEN` (`github.token`) | automatic, per run | checkout (all jobs); GHCR login as `github.actor` (`image`, `release`); GitHub Releases API (`release`) | `contents: read` by default; `packages: write` in `image` and `release`; `contents: write` in `release` |

The token is passed only through environment variables, never on a command line, in build
arguments or in logs. The InvenTree token never appears in CI.

## Dependency updates

`.github/dependabot.yml` checks weekly for:

- Python dependencies (`uv`: `pyproject.toml` and `uv.lock`);
- GitHub Actions (none are used today; any added later are tracked);
- the Dockerfile base images (`docker`).

Minor and patch updates are grouped into one pull request per ecosystem; major updates
arrive separately. Each update runs the normal CI and is reviewed like any other change.

## Base image and build-tool updates

Pinned by digest:

- **Runtime and build:** `docker.io/library/python:3.14.10-slim-trixie` in the `Dockerfile`
  (both stages use the same image).
- **uv binary:** `ghcr.io/astral-sh/uv:0.13.12` in the `Dockerfile`.
- **CI job images:** `ghcr.io/astral-sh/uv:0.13.12-python3.14-trixie` in both workflows
  and `ghcr.io/astral-sh/uv:0.13.12-python3.13-trixie` in the release workflow.

Dependabot proposes `Dockerfile` updates. The CI job images are not covered by Dependabot
and are updated by hand:

1. Resolve the new digest, for example `docker buildx imagetools inspect <image:tag>` or the
   registry's `HEAD /v2/<name>/manifests/<tag>`.
2. Replace the digest, and the tag text, in the workflows.
3. Let CI run the full gates and the image verification.

Debian security updates reach the image only through such an update, because the build
does not run `apt-get upgrade`.

## Local and platform verification

CI handles routine verification. Contributors run the relevant local checks
described in [AGENTS.md](../AGENTS.md#7-testing). The package still supports
Python 3.13. Use targeted compatibility checks when a change warrants them.

## Known limitations

- **Concurrency.** The workflows use `concurrency:` groups (`publish-main`, `release`).
  Version and commit tags are never overwritten, because an existence check runs before
  every push; push one release tag at a time to avoid two runs passing that check
  together.
- **Not bit-for-bit reproducible** ([releasing.md](releasing.md#guarantees-and-their-limits)).
