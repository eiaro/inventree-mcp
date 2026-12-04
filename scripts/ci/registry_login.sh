#!/bin/sh
# Log the Docker CLI in to the container registry (GHCR) without putting the token on a
# command line or in the log. Expects REGISTRY_HOST, REGISTRY_USERNAME and REGISTRY_TOKEN in
# the environment (in GitHub Actions: github.actor and the run's GITHUB_TOKEN, which needs
# the `packages: write` permission).
set -eu
: "${REGISTRY_HOST:?}" "${REGISTRY_USERNAME:?}" "${REGISTRY_TOKEN:?REGISTRY_TOKEN is not set}"
printf '%s' "$REGISTRY_TOKEN" | docker login "$REGISTRY_HOST" --username "$REGISTRY_USERNAME" --password-stdin >/dev/null
echo "logged in to $REGISTRY_HOST as $REGISTRY_USERNAME"
