#!/bin/sh
# Push LOCAL to REMOTE_REF, then verify the published digest by pulling it back and checking
# its revision label. Prints the digest (sha256:...) on stdout.
# Usage: scripts/ci/push_verified.sh LOCAL_TAG REMOTE_REF EXPECTED_REVISION
set -eu
local_tag="${1:?}"; remote="${2:?}"; revision="${3:?}"
repository="${remote%:*}"

docker tag "$local_tag" "$remote"
docker push --quiet "$remote" >&2
digest="$(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$remote" \
  | grep "^${repository}@" | head -n 1 | cut -d@ -f2)"
case "$digest" in
  sha256:????????????????????????????????????????????????????????????????) ;;
  *) echo "could not determine the pushed digest for $remote" >&2; exit 1 ;;
esac
docker pull --quiet "${repository}@${digest}" >&2
published="$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "${repository}@${digest}")"
if [ "$published" != "$revision" ]; then
  echo "published image ${repository}@${digest} has revision $published, expected $revision" >&2
  exit 1
fi
echo "$digest"
