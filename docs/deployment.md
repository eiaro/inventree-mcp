# Deployment

One container image supports both ways of running the server:

- **stdio:** an MCP client starts a container for each session. There is no network
  listener.
- **Authenticated Streamable HTTP:** a long-running service behind a TLS reverse proxy,
  for remote clients. Authentication is described in [remote-access.md](remote-access.md).

## Image

The image is published to the GitHub Container Registry as `ghcr.io/eiaro/inventree-mcp`.
Pulling needs no login. To build it yourself instead, run `docker build -t inventree-mcp .`
in a checkout.

| Tag | Meaning |
|---|---|
| `X.Y.Z` | A release. Never overwritten. |
| `latest` | The newest regular release. |
| `main`, `sha-<commit>` | Development builds. Do not use them in production. |

Pin a release, preferably by the digest given in its release notes:

```text
ghcr.io/eiaro/inventree-mcp:1.0.0
ghcr.io/eiaro/inventree-mcp@sha256:<digest from the release notes>
```

The image runs as uid 10001 with entry point `inventree-mcp`, exposes no ports by default
and contains no configuration or credentials.

## Configuration

In a container, configuration comes only from environment variables; the image never
searches for a dotenv file. The variables are listed in
[configuration.md](configuration.md#settings).

Pass the token as a read-only mounted file with `INVENTREE_API_TOKEN_FILE`:

- the file must be readable by uid 10001, for example `chown 10001:10001` and mode `0400`;
- never bake the token into an image or pass it as a build argument.

## Running it from an MCP client

The client starts a fresh container for each session and talks over stdin and stdout. Use
`-i` and `--rm`; do not use `-t`.

```json
{
  "mcpServers": {
    "inventree": {
      "command": "docker",
      "args": [
        "run", "--rm", "-i",
        "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "-e", "INVENTREE_BASE_URL=https://inventree.example.com",
        "-e", "INVENTREE_API_TOKEN_FILE=/run/secrets/inventree_api_token",
        "-v", "/srv/inventree-mcp/inventree_api_token:/run/secrets/inventree_api_token:ro",
        "ghcr.io/eiaro/inventree-mcp@sha256:<digest>"
      ]
    }
  }
}
```

Add `"-e", "INVENTREE_MCP_WRITE_ENABLED=true"` to enable [write mode](configuration.md#write-mode).

To keep the configuration in a Compose file, define a service that is started per session
and never left running:

```yaml
services:
  inventree-mcp:
    image: ghcr.io/eiaro/inventree-mcp@sha256:<digest>
    stdin_open: true
    tty: false
    read_only: true
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    environment:
      INVENTREE_BASE_URL: https://inventree.example.com
      INVENTREE_API_TOKEN_FILE: /run/secrets/inventree_api_token
    volumes:
      - ./inventree_api_token:/run/secrets/inventree_api_token:ro
    profiles: ["manual"]   # never started by a plain `docker compose up`
```

The client then runs `docker compose -f /srv/inventree-mcp/compose.yaml run --rm -T inventree-mcp`.

## Running it as an HTTP service

1. **Configure authentication** as described in [remote-access.md](remote-access.md).
2. **Define the service.** [`deploy/examples/compose.yaml`](../deploy/examples/compose.yaml)
   runs the server with a pinned image, the token as a secret file, a health check and no
   published port.
3. **Configure the reverse proxy.** [`deploy/examples/Caddyfile`](../deploy/examples/Caddyfile)
   terminates TLS and forwards only `/mcp` and the protected-resource metadata. `/healthz`
   stays internal.
4. **Start it** with `docker compose up -d inventree-mcp`.
   - `docker compose ps` shows the service as healthy.
   - The log shows `serving Streamable HTTP on 0.0.0.0:8000 for <public URL>`.
   - A missing or invalid setting stops the container with exit status 3, and the log
     names the variable.
5. **Disable remote access quickly** with `docker compose stop inventree-mcp`. Local stdio
   use is unaffected.

## Updating

1. Read the release notes for the new version: changes, limitations and digest.
2. Pull the image by digest and check its version:

   ```sh
   docker pull ghcr.io/eiaro/inventree-mcp@sha256:<new digest>
   docker run --rm ghcr.io/eiaro/inventree-mcp@sha256:<new digest> --version
   ```

3. Replace the digest in the client configuration or `compose.yaml`, and keep the previous
   digest for rollback. For the HTTP service, run `docker compose up -d inventree-mcp`.
4. Call `get_server_info` and expect `compatibility_status: "verified"` and
   `ordinary_operations_allowed: true`.

## Rollback

Inventory data stays in InvenTree, so there is nothing to migrate. Restore the previous
digest in the client configuration or `compose.yaml`; for the HTTP service, run
`docker compose up -d inventree-mcp`. Release tags are never overwritten or deleted
automatically, so earlier digests remain pullable. Unapplied plans are held in memory and
are lost on restart.
