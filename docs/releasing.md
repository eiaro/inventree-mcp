# Releasing

Releases are cut from **approved Git tags only**. The tag-triggered workflow
(`.github/workflows/release.yml`) does the rest:

1. run every gate again for the tagged commit;
2. build and verify the image;
3. publish the image;
4. create the GitHub Release.

Only maintainers approve versions, changelogs and tags.

The image is published to `ghcr.io/eiaro/inventree-mcp` and the GitHub Release is created with
the run's own `GITHUB_TOKEN` (`contents: write` and `packages: write`, granted to the release
job only). No personal access token or repository secret is needed.

## Version policy

- **Project versions** follow [Semantic Versioning](https://semver.org/). The Python
  package uses the PEP 440 form of the same version.
- **Single source.** The version is declared **once**, in `pyproject.toml`
  (`[project] version`). `inventree_mcp.__version__` is read from the installed
  distribution's metadata, so `--version` and the MCP server identity (`serverInfo.version`)
  always match it.
- **Between releases** the version is a development version, for example `0.1.0.dev0`.
  Development builds are never released.

### Canonical mapping

| Purpose | Regular release | Release candidate |
|---|---|---|
| Git tag | `v0.1.0` | `v0.1.0-rc.1` |
| Python package (`pyproject.toml`) | `0.1.0` | `0.1.0rc1` |
| MCP server identity, `--version` | `0.1.0` | `0.1.0rc1` |
| Container tag | `0.1.0` | `0.1.0-rc.1` |
| GitHub Release | `v0.1.0` | `v0.1.0-rc.1`, marked **pre-release** |
| CHANGELOG heading | `## [0.1.0] - YYYY-MM-DD` | `## [0.1.0-rc.1] - YYYY-MM-DD` |
| OCI label `org.opencontainers.image.version` | `0.1.0` | `0.1.0rc1` (the Python form, as `--version` prints it) |

- **Other pre-releases** map the same way: `-alpha.N` → `aN`, `-beta.N` → `bN`.
- **Not releases:** dev, post and local versions, build metadata, and any other tag shape.
  The workflow stops on them.

`scripts/release_tools.py` implements the mapping, and the release workflow checks it:

- `describe` gives the mapping;
- `check` requires `pyproject.toml` and a dated CHANGELOG section to match the tag;
- the image verification checks `--version` and `serverInfo.version`.

### Image tags

| Tag | Moves? | Set by |
|---|---|---|
| `sha-<full commit ID>` | no | `ci.yml`, every verified main commit |
| `main` | yes | `ci.yml`, the latest verified main commit (development) |
| `X.Y.Z`, `X.Y.Z-rc.N` | **no** | `release.yml` |
| `latest` | yes | `release.yml`, **regular releases only**, and only if no higher regular release tag exists |

- **Development and pre-release builds never update `latest`.**
- **An older release never replaces a newer `latest`.** The decision compares the
  release's version with every `v*` tag in the repository, and prefers the tag history to
  the registry.

## Preparing a release (contributor, then maintainer)

1. **Branch.** On a feature branch, set `pyproject.toml` to the release version, for
   example `0.1.0rc1`, and run `uv lock`. The lock records the project version.
2. **Changelog.** In `CHANGELOG.md`, rename the reviewed `[Unreleased]` content to
   `## [0.1.0-rc.1] - YYYY-MM-DD`, and open a new empty `[Unreleased]` section.
   - **Include:** the changes, the verification status and the known limitations.
   - **Exclude:** inventory data.
   - The section becomes the release notes.
3. **Checks.** Run the local gates, and the metadata check:
   `uv run python scripts/release_tools.py check v0.1.0-rc.1`.
4. **Maintainer approval** of the version and the changelog. Merge to `main`, push, and
   wait for a green `ci` run.
5. **Maintainer approval of the tag.** A maintainer creates and pushes an
   annotated tag on that main commit:

   ```powershell
   git tag -a v0.1.0-rc.1 -m "inventree-mcp v0.1.0-rc.1"
   ```

   ```powershell
   git push origin v0.1.0-rc.1
   ```

6. **The workflow runs.** It succeeds, or fails before any GitHub Release exists ([recovery](#failed-release-recovery)).
7. **Verify** the published release ([verification](#verifying-a-release)).
8. **Back to development.** Set the version to the next dev version (for example
   `0.1.0.dev1` or `0.2.0.dev0`) on a new branch.


## What the release workflow enforces

Before tagging, manually dispatch the **release** workflow (Actions → *release* → *Run
workflow*) for the intended commit's branch. The manual run executes the full quality matrix without
publishing. A tag push then runs the following steps:

1. **Full quality gates** on Linux with Python 3.13 and 3.14, for the **tagged commit
   itself**. Every command must pass, including coverage reporting. See
   [the release quality gate commands](ci.md#development-tests-and-release-quality-gates).
2. **Tag integrity.**
   - The tag resolves to the run's commit, and that commit is on `main`.
   - The tag shape is valid.
   - `pyproject.toml` matches the tag.
   - A dated CHANGELOG section exists.
3. **No existing GitHub Release** for the tag. Otherwise the run stops ([recovery](#failed-release-recovery)).
4. **Build** with the OCI labels: version, source, revision (the full SHA), and created
   (the commit time).
5. **Image verification** (`scripts/container_smoke.py`): non-root user, version, exit
   statuses, the MCP self-test with the expected tool catalog, and filesystem inspection.
6. **Publish the version tag**, unless it already exists:
   - if it exists from the same commit, it is reused;
   - if it exists from another commit, the run stops.

   The version tag is never overwritten.
7. **Verify the digest:** pull `image@digest` back, and compare the revision label with the
   commit.
8. **Move `latest`**, for regular releases that are the newest regular version only.
9. **Create the GitHub Release.**
   - It is marked pre-release for `-alpha`, `-beta` and `-rc` tags.
   - It is marked as the repository's latest release only when the image `latest` tag moved
     too (`make_latest`), so an older patch release never becomes the latest release.
   - The notes include the release type, the Python version, the supported InvenTree API,
     a transport statement, the image reference, digest and pinned reference, the
     source commit, a pointer to `docs/deployment.md`, and the CHANGELOG section.

## Failed-release recovery

**Principles:**

- Never overwrite a published version tag.
- Never delete images or releases automatically.
- Re-running the workflow is the recovery tool, because the checks make a re-run safe.

| Failure | State left behind | Recovery |
|---|---|---|
| Gates, metadata, build or image verification fail | nothing published | fix on `main`. A tag cannot be moved, so release a **new** version (for example `-rc.2`). Delete the failed tag only with maintainer approval, and only if nothing was published. |
| Registry authentication fails | nothing published | check the job's `packages: write` permission and the package's Actions access (package settings → *Manage Actions access*), then re-run the workflow (run → *Re-run all jobs*) |
| Image push fails or is interrupted | maybe a partial upload, but no tag | re-run. An absent tag is pushed normally. |
| Push succeeded, then digest verification fails | a version tag that cannot be verified | **stop**. Do not overwrite. Investigate the registry, and report it. Release a new version if the image cannot be trusted. |
| Image published, `latest` or GitHub Release step fails | a verified version tag, no release | re-run. The existing tag is accepted only if its revision label equals the tagged commit. The digest is reused, then `latest` and the release are completed. |
| Workflow interrupted at any point | one of the above | re-run; the same rules apply |
| The version tag exists from **another** commit | conflict | the run stops. Investigate manually and report it. Never overwrite. |
| A GitHub Release already exists | release done, or created by hand | the run stops before publishing. If the release lacks the digest, edit its notes by hand from the run's log. Never re-create it. |
| Concurrent release attempts | — | `concurrency: release` queues them ([guarantees](#guarantees-and-their-limits)). Push one tag at a time. |

To check a published release by hand:

```powershell
docker buildx imagetools inspect ghcr.io/eiaro/inventree-mcp:1.0.0
```

```powershell
docker pull ghcr.io/eiaro/inventree-mcp@sha256:<digest>
```

```powershell
docker image inspect --format '{{json .Config.Labels}}' ghcr.io/eiaro/inventree-mcp@sha256:<digest>
```

## Verifying a release

**GitHub Release:**

- marked pre-release where it should be;
- the notes show the digest;
- the digest matches `docker buildx imagetools inspect`.

**Image:**

- `docker run --rm ghcr.io/eiaro/inventree-mcp:<tag> --version` prints the Python
  version;
- the revision label is the tagged commit;
- `latest` is unchanged for a pre-release.

**MCP client check:** run a local session with an MCP client against the image (see
[deployment.md](deployment.md)) and `get_server_info` against InvenTree, as a final live check.

## Guarantees and their limits

- **Overwrite protection.** The container registry does not enforce immutable tags: anyone
  with package write access can push any tag. The protection is procedural:
  - the existence check before every push;
  - the revision-label comparison;
  - publication only from protected `main` and protected `v*` tags;
  - package write permission only in the trusted publication jobs (`GITHUB_TOKEN`);
  - workflow `concurrency`.

  The remaining race (two runs checking at the same moment) is documented, not eliminated.
- **Reproducibility.** The dependency graph is locked with hashes (`uv.lock`). The base
  images and uv are pinned by digest, and the `created` label is the commit time.
  **Bit-for-bit identical images are not guaranteed.** Three things vary between builds:
  - layer timestamps and file metadata;
  - compiled bytecode (`.pyc`);
  - the build backend `uv_build`, which is resolved within `>=0.13,<0.14` at build time.

  Rebuilding a commit therefore gives the same software, but not necessarily the same
  digest. **The digest recorded in the release notes is authoritative.**
- **`latest`** depends on the repository's tags. A release tag whose release failed still
  counts as a higher version.
