# ADR-0004: Configuration

- **Status:** Accepted. Implemented in `config.py`. The decisions refined during
  implementation are listed under "Implementation decisions".

## Context

All environment-specific settings must be external and validated at startup, and must never
leak credentials. The server's own settings must not collide with those of other MCP servers
launched by the same client.

## Decision

- Use `pydantic-settings` (`>=2.16,<3`; 2.16.4 is locked).
- Upstream settings use the prefix `INVENTREE_`: `INVENTREE_BASE_URL`, `INVENTREE_API_TOKEN`
  or `INVENTREE_API_TOKEN_FILE`, `INVENTREE_REQUEST_TIMEOUT`, `INVENTREE_VERIFY_TLS`,
  `INVENTREE_CA_BUNDLE`.
- Server settings use the prefix `INVENTREE_MCP_`, for example `INVENTREE_MCP_LOG_LEVEL`.
- `.env` files are supported for local development and are git-ignored. `.env.example`
  documents every setting with placeholder values.
- There is no read-only flag and no transport setting yet (see ADR-0005 and ADR-0008).

## Credential handling requirements

- The token is held as `SecretStr`. `SecretStr` alone is **not** considered sufficient:
  validation errors must be produced so that the input value is never echoed. Concretely, use
  a custom error message and no `input` in the rendered error, and test this.
- No credential may appear in logs, exception messages or `repr`.
- Turning off TLS verification must be explicit and must log a warning on every start.

## Implementation decisions

- **Credential sources.** Exactly one of `INVENTREE_API_TOKEN` or
  `INVENTREE_API_TOKEN_FILE` must be set.
  - Neither set, or both set (an empty value counts as set), is a configuration error.
  - Tokens must be 1–4096 printable ASCII characters with no whitespace.
  - A token file must be a readable UTF-8 file of at most 64 KiB. Exactly one trailing
    `\n` or `\r\n` is removed. Any other whitespace is rejected, not trimmed.
- **No implicit `.env`.** Settings never read a dotenv file unless one is passed explicitly
  (`load_settings(env_file=...)`, or `inventree-mcp --env-file PATH`). In that
  case environment variables take precedence over the file. A missing `--env-file` path is a
  usage error (exit status 2); pydantic-settings would otherwise ignore it silently. No other
  file is searched for, in the working directory or any parent. This keeps tests and
  MCP-client launches independent of the
  working directory.
- **Base URL.**
  - Must be `https://host[:port][/]`. `http://` is allowed only for `localhost`, `127.0.0.1`
    and `::1`.
  - A sub-path is not supported.
  - Userinfo, query, fragment, `%`, `\`, whitespace, non-ASCII characters, trailing-dot
    hosts, non-canonical IPv4 forms and port 0 are rejected.
  - The URL is normalised to lower case, without a trailing slash and without a default port.
- **`INVENTREE_VERIFY_TLS=false`** is accepted **only for loopback hosts** (deviation: stricter
  than originally proposed). Private CAs use `INVENTREE_CA_BUNDLE`, which cannot be combined
  with disabled verification.
- **`INVENTREE_REQUEST_TIMEOUT`** must be greater than 0 and at most 300 seconds (finite).
- **Error safety.**
  - `hide_input_in_errors=True`.
  - `load_settings()` re-raises as `ConfigurationError` with only variable names and fixed
    messages, and suppresses exception chaining.
  - Tested with a sentinel token in messages, `repr`, tracebacks and logs.

## Alternatives considered

- Plain `os.environ` parsing. Rejected as more code with weaker validation.
- A generic `MCP_*` prefix. Rejected because of the collision risk.

## Consequences

- Secret-file support is designed in from the start, for Docker secrets in the container image.
