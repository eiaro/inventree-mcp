# ADR-0003: InvenTree HTTP client

- **Status:** Accepted

## Context

The server talks to InvenTree's REST API. The official `inventree` Python client:

- is synchronous;
- reads environment variables implicitly;
- connects as soon as it is constructed;
- returns `[]` when `list()` hits an HTTP error;
- requests unbounded lists.

(Source: inventree-python `base.py` and `api.py`.)

## Decision

Write a thin custom asynchronous client on top of `httpx2` (`>=2.16,<3`; 2.17.2 is locked).
`httpx2` is already a dependency of the MCP SDK. Use `httpx2.MockTransport` for HTTP mocking
in tests.

Verified against the installed `httpx2` 2.16.2:

- `AsyncClient(follow_redirects=...)` defaults to `False`.
- `httpx2.MockTransport` is exported.

## Alternatives considered

- **The official `inventree` client.** Rejected because it violates the error-handling and
  pagination requirements.
- **`httpx` + `respx`.** Rejected because it would be a second HTTP stack with the same
  responsibility.
- **`aiohttp`.** Rejected for the same reason.

## Consequences

- The project maintains roughly 400 lines of client code.
- `httpx2` verifies TLS against the operating-system trust store (`truststore`). Containers
  need a CA store, or `INVENTREE_CA_BUNDLE`.
- Verified against `httpx2` 2.16.2, using a local TLS server:
  - A certificate validation failure surfaces as `httpx2.ConnectError` chained (via
    `__cause__`/`__context__`) to `ssl.SSLCertVerificationError`. The client walks that chain
    and raises a non-retryable `TLSValidationError`.
  - `trust_env=False` disables the proxy variables and `SSL_CERT_FILE`/`SSL_CERT_DIR`, while
    OS trust-store verification stays active.
  - `Response.aiter_raw()` streams undecoded bytes, so the client counts and decodes them
    itself.

  See `docs/security.md`.
