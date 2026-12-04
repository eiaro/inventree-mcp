#!/bin/sh
# Exit 0 if IMAGE_REF exists in the registry, 1 if it does not, 2 on any other error.
# Usage: scripts/ci/image_exists.sh REGISTRY/OWNER/NAME:TAG
set -u
ref="${1:?image reference required}"
if output="$(docker manifest inspect "$ref" 2>&1)"; then
  exit 0
fi
case "$output" in
  *"no such manifest"*|*"manifest unknown"*|*"not found"*) exit 1 ;;
esac
echo "registry lookup failed for $ref" >&2
exit 2
