# Remote access

`inventree-mcp --transport http` serves the same tools as stdio over authenticated,
stateless Streamable HTTP. It is intended for clients that cannot start a local process,
such as claude.ai connectors. There is no unauthenticated remote mode.

## Architecture

```text
MCP client ──HTTPS──▶ reverse proxy (TLS) ──HTTP──▶ inventree-mcp :8000 ──HTTPS──▶ InvenTree
   │                                                  │ validates the JWT locally (JWKS)
   └──OAuth 2.1 + PKCE──▶ authorization server ◀──────┘ JWKS fetch
```

- **Same tools and logic.** Remote HTTP exposes the same tools, schemas, API compatibility
  check, endpoint allowlists and per-call operation budgets as stdio. Write tools appear
  only with `INVENTREE_MCP_WRITE_ENABLED=true`, and plans are isolated per authenticated
  client ([security.md](security.md#11-mutation-boundary)).
- **Resource server only.** The server validates bearer tokens. It never issues or forwards
  tokens, and the InvenTree service token never leaves it.
- **Provider-neutral.** The server knows only an issuer, a JWKS URL, an audience, a scope
  and allowed subjects. Any OAuth 2.1 authorization server that issues signed JWT access
  tokens can be used; Keycloak is a tested example.
- **Same InvenTree account.** Every remote user acts through the server's single InvenTree
  service account. Allow only subjects that may use that account's permissions, and enable
  write mode only when every allowed subject may change inventory.

## Request handling

| Step | Control | Failure |
|---|---|---|
| 1 | `GET /healthz` is answered without authentication with only `{"status":"ok"}`, for the container health check. Do not publish it through the proxy. | — |
| 2 | Per-client rate limit per minute. The client address is the TCP peer, or `X-Forwarded-For` only from `INVENTREE_MCP_HTTP_TRUSTED_PROXIES`. | 429 |
| 3 | Global concurrency limit | 503 |
| 4 | `Host` must equal the public host. A present `Origin` must be allowlisted (DNS-rebinding protection). | 421/400, 403 |
| 5 | Request body at most 256 KiB | 413 |
| 6 | Bearer JWT: allowed asymmetric `alg`; `kid` in the issuer's JWKS; signature; exact `iss`; `aud` (string or array) contains the audience exactly; `exp`, `nbf` and `iat` with 30 s leeway; `sub` on the allowlist | 401 with `WWW-Authenticate: Bearer resource_metadata="…"` |
| 7 | Required scope (default `inventree:read`) as an exact member of `scope` or `scp` | 403 `insufficient_scope` |
| 8 | MCP request: tool input validation, then the API compatibility check, then InvenTree | fixed-text tool errors |

- **Nothing reaches InvenTree** before step 8.
- **Logging.** Rejections are logged as fixed categories, such as "wrong audience".
  Requests are logged as method, path and status only. Tokens, headers and bodies are
  never logged.
- **JWKS.** Keys are fetched over HTTPS from the configured URL, never from the token.
  They are refreshed every 10 minutes; an unknown `kid` triggers at most one refetch per
  30 seconds; stale keys are dropped after one hour. Responses are capped at 256 KiB, with
  no redirects and no proxy variables.
- **Metadata.** RFC 9728 protected-resource metadata is served at
  `/.well-known/oauth-protected-resource/mcp`. `resource` is the public MCP URL, and
  `scopes_supported` contains the required scope.

## Configuration

All settings in [configuration.md](configuration.md#settings) apply as well. Missing or
invalid settings stop the server at start with exit status 3.

| Variable | Required | Meaning |
|---|---|---|
| `INVENTREE_MCP_TRANSPORT` | — | `http`, or pass `--transport http` |
| `INVENTREE_MCP_PUBLIC_URL` | yes | The canonical MCP URL, for example `https://mcp.example.com/mcp`. It is the RFC 8707 resource, the default audience and the expected `Host`. |
| `INVENTREE_MCP_OAUTH_ISSUER` | yes | Exact `iss`, for example `https://auth.example.com/realms/example` |
| `INVENTREE_MCP_OAUTH_JWKS_URL` | yes | On the issuer's host. For Keycloak: `<issuer>/protocol/openid-connect/certs` |
| `INVENTREE_MCP_OAUTH_ALLOWED_SUBJECTS` | yes | Comma-separated `sub` values allowed to use the server |
| `INVENTREE_MCP_OAUTH_REQUIRED_SCOPE` | — | Default `inventree:read` |
| `INVENTREE_MCP_OAUTH_AUDIENCE` | — | Default: the public URL |
| `INVENTREE_MCP_OAUTH_ALGORITHMS` | — | Default `RS256,PS256,ES256`; asymmetric only |
| `INVENTREE_MCP_OAUTH_CA_BUNDLE` | — | A private CA for the JWKS endpoint |
| `INVENTREE_MCP_HTTP_HOST` / `INVENTREE_MCP_HTTP_PORT` | — | Default `127.0.0.1:8000`. Use `0.0.0.0` in a container, without a published port. |
| `INVENTREE_MCP_HTTP_ALLOWED_ORIGINS` | — | Browser origins allowed to call the endpoint. Default none; server-to-server clients send no `Origin`. |
| `INVENTREE_MCP_HTTP_TRUSTED_PROXIES` | — | IPs or CIDRs whose `X-Forwarded-For` is trusted |
| `INVENTREE_MCP_HTTP_MAX_CONCURRENT_REQUESTS` | — | Default 8 |
| `INVENTREE_MCP_HTTP_RATE_LIMIT_PER_MINUTE` | — | Default 120 per client address |

The deployment files are in [deployment.md](deployment.md#running-it-as-an-http-service).

## Authorization server setup

The example uses Keycloak; other providers need the equivalent settings.

1. **Scope and audience.** Create a client scope, for example `inventree:read`, with an
   audience mapper that adds the public MCP URL to `aud`. Keycloak ignores the RFC 8707
   `resource` parameter, so the mapper provides the audience.
2. **Client.** Pre-register an OAuth client for each MCP client, with PKCE method S256, the
   standard authorization-code flow only, and the client's exact redirect URI (see below).
3. **Registration policy.** If the provider advertises dynamic client registration, keep
   anonymous registration restricted.
4. **Subjects.** Put each permitted user's `sub` (in Keycloak, the user ID) into
   `INVENTREE_MCP_OAUTH_ALLOWED_SUBJECTS`.
5. **Proxy.** Forward only `/mcp` and the protected-resource metadata, and set
   `INVENTREE_MCP_HTTP_TRUSTED_PROXIES` to the proxy's address.

The MCP server needs no client secret: it validates tokens with the public JWKS.

## Clients

| Client | Registration | Redirect URI | Notes |
|---|---|---|---|
| claude.ai, Claude Desktop and mobile connectors | Your own OAuth client (client ID and secret entered in the connector dialog), CIMD or DCR | `https://claude.ai/api/mcp/auth_callback` | Connections come from Anthropic's cloud, so the server must be reachable publicly on port 443. |
| Claude Code | `--client-id` and `--client-secret` with a fixed `--callback-port`, CIMD or DCR | `http://localhost:<port>/callback` | Can also use the local stdio server. |
| ChatGPT | Static client credentials, CIMD or DCR | `https://chatgpt.com/connector_platform_oauth_redirect` | Custom MCP connectors depend on the ChatGPT plan; check OpenAI's current availability. Not tested with this server. |
| MCP Inspector and SDK clients | Pre-registered client, DCR or CIMD | the local callback | Useful for verification. |

The server implements the requirements these clients share: RFC 9728 metadata, a 401 with
`resource_metadata`, a 403 `insufficient_scope`, audience validation, `Origin` validation
and stateless Streamable HTTP.
