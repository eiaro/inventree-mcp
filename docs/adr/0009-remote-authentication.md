# ADR-0009: Remote access and authentication

- **Status:** **Accepted** (2026-11-30). Implemented as documented in
  `docs/remote-access.md`.
  - The reference deployment uses **Keycloak** with pre-registered clients, PKCE S256, a
    fixed audience, scope `inventree:read` and a subject allowlist.
  - The resource-server code is provider-neutral.
  - ChatGPT Plus has no custom MCP, so Claude custom connectors were the practical remote
    client at the time of the decision (`docs/remote-access.md`).

> **Design note.** Official OpenAI documentation did not establish custom MCP support on
> ChatGPT Plus. This is a product-access limitation, not a technical blocker for the server.
> Development stays provider-independent, targeting local stdio clients and MCP Inspector.
> Do not assume Secure MCP Tunnel bypasses subscription restrictions. Do not add
> provider-specific code to the inventory service or the HTTP client.

## Context

ChatGPT is a primary intended consumer. ChatGPT does not connect to local stdio servers.
Remote access is required for it, and the MCP authorization specification (2026-07-28)
constrains the design. Client requirements are summarised in `docs/remote-access.md`.

## Decision (direction)

1. **Transport.** Streamable HTTP, served by `MCPServer.streamable_http_app()` behind Caddy,
   with `transport_security` allowlisting the public host. No legacy SSE transport.
2. **Authentication.** The MCP server is an **OAuth 2.1 resource server**:
   - token verification through the SDK's `TokenVerifier`;
   - RFC 9728 protected-resource metadata;
   - audience (resource) validation.
3. **Authorization server.** A separate, standards-compliant authorization server issues the
   tokens. It must support everything ChatGPT requires:
   - authorization code with PKCE `S256`;
   - RFC 8414 or OIDC metadata;
   - Client ID Metadata Documents and/or Dynamic Client Registration;
   - echoing the `resource` parameter into the token audience.

   ChatGPT does **not** support static API keys, custom headers, client-credentials grants or
   customer mTLS. Caddy basic authentication or a static bearer key is therefore **not**
   viable for ChatGPT.
4. **Credential isolation.** The InvenTree service token never leaves the MCP server. Client
   tokens are never forwarded to InvenTree. The specification forbids token passthrough.
5. **Alternative to evaluate.** OpenAI's *Secure MCP Tunnel* lets ChatGPT reach a private MCP
   server, including a stdio one, without public exposure. Whether it removes the need for
   public OAuth infrastructure must be evaluated, including its security model and plan
   availability, before the remote-access design.

## Blockers and risks identified early

- **Plan availability.** Per OpenAI's help centre, full custom MCP support is available on
  ChatGPT Business and Enterprise/Edu (web only). Pro supports custom MCP servers with
  read/fetch permissions only. Plus and Free are not documented.
- **Choice of authorization server.** None is selected. Whether InvenTree's own OAuth2
  provider (django-oauth-toolkit) meets ChatGPT's requirements (CIMD or DCR, `resource`
  echoing, S256) is unverified. The alternative is a dedicated identity provider.
- None of the above requires a change to the local (stdio) architecture. Tools, client and
  configuration are transport-independent.

## Alternatives considered

- A static API key. Not supported by ChatGPT and insufficient under the MCP authorization
  specification.
- Caddy-only authentication. Same problem.
- Passing InvenTree tokens through. Prohibited.

## Consequences

- Remote access needs an authorization-server decision and its own threat-model update.
