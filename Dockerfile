# inventree-mcp container image. Serves MCP over stdio by default (no network listener); with
# --transport http it serves authenticated Streamable HTTP on its configured address. No port
# is exposed by default (docs/deployment.md, docs/remote-access.md).
#
# Build (CI passes the OCI labels with --label; see scripts/ci/build_image.sh):
#   docker build -t inventree-mcp:local .
# Run (configuration only from the environment and a mounted token file; see docs/deployment.md):
#   docker run --rm -i --read-only --cap-drop ALL --security-opt no-new-privileges \
#     -e INVENTREE_BASE_URL=https://inventree.example.com \
#     -e INVENTREE_API_TOKEN_FILE=/run/secrets/inventree_api_token \
#     -v /path/to/token:/run/secrets/inventree_api_token:ro inventree-mcp:local
#
# Base images are pinned by digest in literal FROM lines (so that Dependabot can update them).
# The build and runtime stages must use the same Python image. Updating them is a reviewed
# change (docs/ci.md, "Base image and build-tool updates"). The builder uses only classic
# Dockerfile features, so it works with or without BuildKit.

FROM ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb AS uv

# ---------------------------------------------------------------- build stage
FROM docker.io/library/python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
# Dependencies first (locked, runtime only), so source changes do not invalidate that layer.
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --no-editable \
    && /opt/venv/bin/inventree-mcp --version

# ---------------------------------------------------------------- runtime stage
FROM docker.io/library/python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604 AS runtime
# The base image's pip is a package installer the server never needs at run time.
RUN if python3 -m pip --version >/dev/null 2>&1; then \
        python3 -m pip uninstall --yes --no-cache-dir --root-user-action=ignore pip; \
    fi \
    && groupadd --system --gid 10001 inventree-mcp \
    && useradd --system --uid 10001 --gid 10001 --no-create-home \
       --home-dir /nonexistent --shell /usr/sbin/nologin inventree-mcp
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /
USER 10001:10001
ENTRYPOINT ["inventree-mcp"]
