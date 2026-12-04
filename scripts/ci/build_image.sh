#!/bin/sh
# Build the image for the checked-out commit with its OCI labels.
# Usage: scripts/ci/build_image.sh LOCAL_TAG VERSION
# No build arguments carry secrets; the build context is restricted by .dockerignore.
set -eu

tag="${1:?local image tag required}"
version="${2:?version label required}"
revision="$(git rev-parse HEAD)"
# The commit time, not the build time, so that rebuilding a commit gives the same label.
created="$(git show -s --format=%cI HEAD)"
source_url="${IMAGE_SOURCE_URL:-https://github.com/eiaro/inventree-mcp}"

docker build \
  --pull \
  --label "org.opencontainers.image.title=inventree-mcp" \
  --label "org.opencontainers.image.description=MCP server for InvenTree (stdio and authenticated Streamable HTTP)" \
  --label "org.opencontainers.image.version=${version}" \
  --label "org.opencontainers.image.revision=${revision}" \
  --label "org.opencontainers.image.created=${created}" \
  --label "org.opencontainers.image.source=${source_url}" \
  --tag "$tag" \
  .
