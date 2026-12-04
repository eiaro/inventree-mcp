# Security controls

This page describes the server's security controls and how they are verified. The code is in
`src/inventree_mcp/`, and the tests are in `tests/`.

Automated tests use synthetic fixtures derived from the InvenTree 1.7.4 source.

## 1. Configuration and credentials

| Variable | Default | Rules |
|---|---|---|
| `INVENTREE_BASE_URL` | required | `https://host[:port][/]`; `http://` only for `localhost`, `127.0.0.1`, `::1`. No path (sub-path deployments are not supported), userinfo, query, fragment, `%`, `\`, whitespace, control or non-ASCII characters. No trailing-dot host, no non-canonical IPv4 (`127.1`, `0x7f.0.0.1`), no port 0. Normalised to lower case with no trailing slash and no default port. |
| `INVENTREE_API_TOKEN` | — | Exactly one of the token variables must be set. 1–4096 printable ASCII characters, no whitespace. |
| `INVENTREE_API_TOKEN_FILE` | — | A readable UTF-8 file of at most 64 KiB. Exactly one trailing `\n` or `\r\n` is removed; any other whitespace is rejected. |
| `INVENTREE_REQUEST_TIMEOUT` | `30` | Seconds; greater than 0, at most 300, finite. |
| `INVENTREE_VERIFY_TLS` | `true` | `false` is accepted **only for loopback hosts** and logs a WARNING whenever a client is built. |
| `INVENTREE_CA_BUNDLE` | — | A PEM file. It must exist, and cannot be combined with `INVENTREE_VERIFY_TLS=false`. |
| `INVENTREE_MCP_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. |

**Credential-source policy.**

- Neither token variable set: configuration error.
- Both set: configuration error, even if one of them is empty.
- An empty token, an empty file path, or a missing, unreadable, oversized or non-UTF-8 file:
  configuration error.

**No implicit dotenv.** A `.env` file is read only when one is passed explicitly to
`load_settings(env_file=...)`. The working directory therefore never changes the target.

**Credential-safe errors.**

- `Settings` uses `hide_input_in_errors=True`.
- `load_settings()` converts validation errors into a `ConfigurationError` that contains only
  variable names and fixed messages. It is raised **outside** the `except` block, so it has
  no `__cause__` and no `__context__` (§7). `from None` alone would not be enough: it
  only hides the pydantic `ValidationError` from traceback printing, and that error's
  `errors()` keeps the raw input.
- The token is a `SecretStr` and appears masked in `repr` and dumps.
- Tests use a sentinel token and assert it never appears in messages, `repr`, `args`,
  formatted tracebacks or log output. This includes URLs with embedded credentials and
  unreadable token files.

Configuration validation never touches the network.

## 2. HTTP client controls

| Control | Mechanism |
|---|---|
| Method allowlists | The read path only accepts GET. The opt-in mutation path accepts only allowlisted methods, endpoints and request models. |
| Endpoint allowlist | Callers pass an `Endpoint` member. Anything else (a string, a URL, `None`) is refused. Allowlist: the diagnostic `/api/` (no query parameters) and the inventory endpoints, each with an explicit query-parameter set (§16; `docs/inventree-categories-parameters.md`, `docs/inventree-parts-stock.md`). The part list additionally admits the native parameter-filter names `parameter_<id>[_op]`, matched by a fully anchored pattern. |
| Protected endpoints | Every `EndpointSpec` is *protected* unless it is explicitly marked `diagnostic=True` (deny by default). Only the two endpoints above are diagnostic. `get_json` refuses a protected endpoint unless it is given a current `OperationPermit` (§6). |
| Destination check before the token | `check_destination()` runs on the exact `httpx2.Request.url` **before** the `Authorization` header is attached. It requires: the scheme equals the configured one; the host equals the configured one (lower-case, IPv6 unbracketed); the **effective** port (explicit port or scheme default) equals the configured one; no userinfo; no fragment; and the **raw**, still percent-encoded path equals the endpoint path exactly. Encoded traversal (`%2e%2e`), `..`, `//`, `;params`, case variants and extra suffixes therefore never match. |
| Token handling | The header is exactly `Authorization: Token <token>`. It is never a client-wide default header, never placed in a URL, and never logged. It is removed from the request object as soon as the exchange ends (§7). |
| Redirects | `follow_redirects=False`. Any 3xx raises `RedirectNotAllowedError`. The `Location` header is neither followed nor reported. |
| Response links | The client never requests a URL taken from a response (`next`, `previous`, links). |
| Cookies | Server cookies are discarded after every response, and any `Cookie` header is removed before sending. Only the token authenticates. |
| HTTP environment | `trust_env=False` on the client **and** an explicitly constructed `AsyncHTTPTransport(trust_env=False, retries=0)`. `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` (and their lower-case forms, as well as Windows registry proxies read through `urllib.getproxies`) are ignored, as are `SSL_CERT_FILE` and `SSL_CERT_DIR`. Proxy support does not exist. Adding it requires an explicit setting and an ADR. |
| TLS | Verification is on by default and uses the operating-system trust store (`truststore` on Windows and macOS; OpenSSL default paths on Linux), via `httpx2.create_ssl_context(verify=True, trust_env=False)`. With `INVENTREE_CA_BUNDLE`, the context is `ssl.create_default_context(cafile=...)`: `CERT_REQUIRED` and hostname checking. **That bundle replaces the OS store for this client**, so it must contain every CA needed to validate the server. |
| Timeouts | connect = min(10 s, timeout); read = timeout; write = timeout; pool = min(10 s, timeout). There is no unbounded wait. An absolute per-operation deadline bounds every request, retry wait and lock wait (§10.1). |
| Connection pool | At most 4 connections, HTTP/1.1 only, no transport-level retries. |

## 3. Response handling

- **Status.** Only `200` is accepted as success.
- **Content type.** `Content-Type` must be `application/json`, with an optional
  `charset=utf-8`.
- **Size limit.** The default is 5 MiB (`DEFAULT_MAX_RESPONSE_BYTES`), set per client.
  - A declared `Content-Length` above the limit is rejected **before any body byte is read**.
  - Raw bytes are counted while streaming (`aiter_raw`); reading stops at the first chunk past
    the limit.
  - A body that is longer or shorter than its declared `Content-Length`, a non-numeric
    length, or conflicting `Content-Length` headers is rejected.
  - **Compression.** The client sends `Accept-Encoding: identity`. If the server compresses
    anyway, only `gzip` and `deflate` (zlib) are accepted, and they are decoded by the client
    incrementally with `zlib`'s `max_length`. Decoded output can therefore never grow beyond
    `limit + 1` bytes; a decompression bomb is rejected on decoded size. Truncated streams,
    corrupt streams and trailing data are rejected. Other codings (`br`, `zstd`, stacked
    codings) are rejected.
  - The response stream is closed on every path: success, error status, oversize and parse
    failure. Error-status bodies are never read.
- **JSON.**
  - Strict UTF-8 with no byte-order mark.
  - Fractional numbers become `Decimal`, integers stay `int`. No `float` is ever produced.
  - `NaN`, `Infinity` and `-Infinity`, duplicate keys, empty bodies, scalar top-level values
    and pathological nesting are all rejected.

## 4. Error model

`errors.py` defines one base class, `InvenTreeMCPError`, with `category`, `status_code`,
`endpoint` (the *template*, never a URL with query values) and `retryable`, which the retry
policy uses (§10.2). `str()`, `repr()` and `args` contain only the fixed safe message. Upstream bodies,
including DRF `detail` texts, are treated as untrusted and are never included.

| Condition | Error | Retryable |
|---|---|---|
| Invalid configuration | `ConfigurationError` | no |
| DNS or TCP failure, connection reset | `InvenTreeConnectionError` | yes |
| Connection closed mid-response | `InvenTreeConnectionError` | yes |
| Non-certificate TLS failure | `InvenTreeConnectionError` | no |
| Certificate validation failure | `TLSValidationError` | **no** |
| Connect, read, write or pool timeout | `RequestTimeoutError` | yes |
| 3xx | `RedirectNotAllowedError` (a `SecurityPolicyError`) | no |
| 400 | `InvalidInputError` | no |
| 401 | `AuthenticationError` | no |
| 403 | `PermissionDeniedError` | no |
| 404 | `NotFoundError` | no |
| 429 | `RateLimitedError` (`retry_after` from delta-seconds or HTTP-date; ≤ 24 h) | yes |
| 500, 501, other 5xx | `UpstreamError` | no |
| 502, 503, 504 | `UpstreamError` | yes |
| Other unexpected status (for example 204 or 405) | `UpstreamError` | no |
| Bad content type, encoding, length or JSON | `UnexpectedResponseError` | no |
| Body over the limit | `ResponseTooLargeError` (an `UnexpectedResponseError`) | no |
| Method, endpoint or origin violation; other local restrictions | `SecurityPolicyError` | no |
| Account gate refuses ordinary operations | `AccessDeniedError` (`access_denied`, carries fixed-text `reasons`) | no |
| Account acceptable, API version not verified | `IncompatibleVersionError` (`incompatible_version`, an `AccessDeniedError`) | no |
| Operation deadline reached | `OperationDeadlineError` (`deadline_exceeded`, a `BudgetExhaustedError`) | no |
| Operation request budget used up | `RequestBudgetExhaustedError` (`budget_exhausted`) | no |

Transport errors are mapped and raised without `__cause__`/`__context__`.

**TLS classification, verified.** On `httpx2` 2.16.2 a failed certificate check raises
`httpx2.ConnectError` chained to `ssl.SSLCertVerificationError`. The client walks
`__cause__`, `__context__` and exception-group members to find it. A test against a real
loopback HTTPS server with a self-signed certificate confirms:

- the default configuration raises `TLSValidationError`, and the token never reaches the
  server;
- the same server is accepted with `INVENTREE_CA_BUNDLE`.

## 5. Diagnostic endpoint contract (InvenTree 1.7.4, API 570)

`GET /api/` reports the InvenTree release and API versions. The parser validates the
server identifier and version fields and drops other fields. A reachable error response
can be reported without exposing upstream response text.

## 6. InvenTree authorization and API compatibility

InvenTree is the permission authority. Users manage the service account's permissions
in InvenTree. The MCP client handles upstream HTTP 401 and 403 as authentication and
permission errors respectively. Neither is retried. An upstream mutation denial is a
`denied` plan step.

The MCP server uses the existing API compatibility check before inventory operations.
Only API 570 is verified. A successful probe is reused for up to 60 seconds on a
monotonic clock. The probe and lock wait are charged to the operation's request and
time limits as applicable. `get_server_info` performs a fresh probe.

## 7. Credential safety beyond messages

Investigated with a sentinel token, by walking the object graph that is reachable from
exposed exceptions (`tests/test_credential_safety.py`).

| Channel | Original finding | Now |
|---|---|---|
| `ConfigurationError.__context__` | `raise … from None` left the pydantic `ValidationError` reachable. Its `errors()` keeps the raw input, which includes the token when the token itself is invalid. | Raised outside the `except` block: no `__cause__`, no `__context__`. Tested for invalid-token, invalid-timeout and credential-in-URL cases. |
| Client error `__cause__` | Mapped errors were `raise … from exc`. The httpx error's `.request` carried the `Authorization` header. | Mapped errors are raised outside the `except` block, with no chain. The `Authorization` header is removed from the request object as soon as the exchange ends (success, error status or transport failure), so httpx errors and responses that still reference it hold no token. |
| `ExceptionGroup` | TLS mapping walks group members. | Unchanged. A group nested in a transport error is never exposed. |
| HTTP request representations | `repr(Request)` shows no headers; `repr(Headers)` masks `authorization` (httpx2 2.16.2). | Tested. |
| `Settings`, client `repr`/`str`, `model_dump()` | Token masked (`SecretStr`). | Tested. |
| Our logging | Never logs the token or headers. | Tested at DEBUG, with `exc_info=True`, across the gate and client paths. |
| httpx2/httpcore DEBUG logging | Not verified before. | Tested over a real loopback TLS connection at root DEBUG level: httpcore records are emitted, and none contains the token in its message or arguments. |
| Traceback frame locals | Reachable through `exc.__traceback__`. | Request objects in our frames no longer hold the header. The client object (`self`) necessarily holds the credential as a `SecretStr`. **Residual:** reaching it requires frame introspection (a debugger, or a crash reporter that captures locals). Such tools must not be enabled in production. Protection against unrestricted process-memory or debugger access is out of scope. |

## 8. Test isolation

`tests/conftest.py` applies two protections to every test:

- **Environment isolation.**
  - Every `INVENTREE_*`, proxy and `SSL_CERT_*` variable is removed.
  - The working directory is an empty temporary directory, so the real `.env` can never be
    read.
- **Network blocking.** DNS resolution (`socket.getaddrinfo`), `socket.connect`/`connect_ex`
  and `asyncio` `create_connection` raise `NetworkBlockedError`.
  - Only tests marked `loopback` may reach `127.0.0.1`, `::1` or `localhost`. That marker is
    used for the local TLS server.
  - The Windows `socketpair` emulation used by asyncio's own self-pipe is allowed.
  - Self-tests prove the guard stops both raw sockets and real client requests.

All client tests use `httpx2.MockTransport` and a synthetic token. No test contacts any
InvenTree instance. Further isolation tests check that the allowlist contains only
approved endpoints, that fixtures contain no credential or real host name, and that
a `.env` in the working directory is not read.

## 9. Python optimisation (`-O`)

- No security control uses `assert`.
- The whole suite also runs under `python -O`.
- In addition, a dedicated test starts a fresh `python -O` interpreter that first proves
  `assert` is disabled, then exercises: method refusal, the allowlist, the origin check (token
  not attached), endpoint-type refusal, redirect refusal, budget substitution, unsupported
  API versions and credential-source conflict. This check does not depend on pytest's
  assertion rewriting.

## 10. Bounded execution: budget, retries, pagination

Code: `budget.py`, `retry.py`, `pagination.py`, `operations.py`. Tests: `test_budget.py`,
`test_retry.py`, `test_pagination.py`, `test_operations.py`.

### 10.1 Shared operation budget

| Default | Value | Where |
|---|---|---|
| Operation deadline | 60 s (monotonic, absolute) | `DEFAULT_OPERATION_TIMEOUT_SECONDS` |
| Upstream requests per operation | 30 | `DEFAULT_MAX_REQUESTS` |
| Pages per retrieval | 20 | `PaginationLimits.max_pages` |
| Page size | 100 | `PaginationLimits.page_size` |
| Items per retrieval | 1,000 (tool-specific later) | `PaginationLimits.max_items` |
| Attempts per request | 3, including the first | `RetryPolicy.max_attempts` |

- **Request accounting.** `InvenTreeClient.get_json` is the single place where upstream
  requests are counted. It charges the budget it is given, or else the operation budget
  active in the task, *before* the request is sent. That covers inventory requests, pages,
  retries and the gate's revalidation requests. A refused request is never sent.
- **Deadline on real waits.** Each request, each backoff sleep and the wait for the gate's
  validation lock run under `OperationBudget.run()`. That uses `asyncio.timeout`, so a
  slow response, a sleep or a lock wait is cancelled when the deadline passes. The deadline
  is not merely checked between steps. A step is never started after the deadline. A sleep
  that would reach the deadline is refused without sleeping.
- **Nesting.** `operation_budget()` opens a child when a budget is already active. The child
  shares the parent's request counter, gets the earlier of the two deadlines, and gets the
  smaller of the two request caps. Nested code can tighten the limits, but never reset or
  extend them. The active budget is stored in a `ContextVar`, so it is per task.
- **Exhaustion** raises `OperationDeadlineError` (`deadline_exceeded`) or
  `RequestBudgetExhaustedError` (`budget_exhausted`). Neither is retried. Both are raised
  without a chained exception.
- **Cancellation.** External cancellation propagates unchanged (`CancelledError`). Only the
  expiry of the budget's own deadline is converted, and a `TimeoutError` raised by the step
  itself is not mistaken for it. Cleanup still runs on cancellation: the response is closed
  and the `Authorization` header is removed.

### 10.2 Retry policy (ADR-0006)

| Retried | Never retried |
|---|---|
| Connection failure or reset, request timeout, HTTP 502/503/504 | TLS certificate failure; other TLS and permanent connection errors |
| HTTP 429 **only** with a valid `Retry-After` ≤ 20 s | 429 without, or with an excessive, `Retry-After` |
| | 400, 401, 403, 404, 500, 501, other statuses |
| | Malformed or oversized responses |
| | Security-policy violations (method, endpoint, origin, redirect) |
| | Account-gate refusals, incompatible API versions |
| | Budget exhaustion; anything that is not an `InvenTreeMCPError`, including cancellation |

How retries are bounded:

- **Backoff.** Exponential from 0.5 s, capped at 4 s, with equal jitter (half fixed, half
  random): 0.25–0.5 s, then 0.5–1 s.
- **429.** Waits exactly the `Retry-After` value.
- **No retry starts** after the third attempt, without a remaining request, or when the wait
  would reach the deadline.
- **Injectable.** The random source and the sleep function are injectable, so tests are
  deterministic.
- **Logging.** Retries are logged at WARNING with the endpoint template and error category
  only.
- **Compatibility.** Inventory attempts use the existing API version check.

### 10.3 Pagination (ADR-0006)

How a retrieval runs:

- **Requests.** Every request sends an explicit `limit`. Offsets are computed locally as
  `offset + len(results)`. `next`/`previous` are type-checked, then ignored; they are never
  requested.
- **Ordering.** The caller states the ordering. `get_paginated(..., ordering="pk")` sends it,
  and it must be a documented ordering ending with a unique key. `ordering=None` declares
  that none exists, and the result can then never be `complete`.

**Strict envelope.** The response must be an object with exactly `count`, `next`,
`previous` and `results`:

- `count` is a non-negative `int`;
- `results` is a list of objects, no longer than the limit;
- each object has a positive `int` identifier (default `pk`);
- no identifier repeats within a page.

A violation is a **failure** (`UnexpectedResponseError`). The engine never falls back to an
unpaginated request.

**Bounds:** the page cap, the item cap, the shared request budget and the shared deadline.

**Consistency signals** stop retrieval and mark the result incomplete:

- `count_changed`: `count` differs from the first page, or more items arrived than reported;
- `duplicates_detected`: an identifier seen on an earlier page is dropped and reported;
- `repeated_page`: a page identical to the previous one, or with no new identifiers;
- `non_progressing`: an empty or short page before `count` is reached.

**Limitation: no snapshot.** Offset pagination over a changing collection can miss items or
return them twice without any detectable signal, even with a unique ordering and an
unchanged `count`. `complete: true` means every page was fetched and no inconsistency was
detected. It does not mean an atomic snapshot.

### 10.4 Partial-result semantics

`PagedResult` (internal model, not yet an MCP output schema):

| Field | Meaning |
|---|---|
| `items` | The objects retrieved |
| `returned` | Number of items |
| `total_reported` | Upstream `count` from the first page |
| `pages_fetched` | Pages received |
| `requests_consumed` | Upstream requests charged during the retrieval, including revalidation and retries |
| `complete` | True only when every page was fetched, `count` was reached, the ordering was guaranteed, and no reason applies |
| `incomplete_reasons` | Why the result is incomplete |
| `consistency_warnings` | Fixed texts explaining the reasons |
| `next_offset` | Where a continuation would start; `None` when complete |

The incomplete reasons fall into three groups:

- **User-requested limit:** `requested_limit`. The caller asked for at most N items, so this
  is normal. It is reported by `limited_by_request`.
- **Bounds:** `item_cap`, `page_cap`, `request_cap` and `deadline`. The aggregate is
  incomplete.
- **Consistency:** `ordering_not_guaranteed`, `count_changed`, `duplicates_detected`,
  `repeated_page` and `non_progressing`. These are reported by `consistent == False`.

A partial aggregate must never be presented as an exact inventory total (ADR-0006 §8).

**Failures are never partial successes.** Only budget exhaustion ends a retrieval with a
partial result. Every other error propagates, and the items fetched so far are discarded:

- authentication (401), permission (403), access-gate refusal and incompatible version;
- security policy, including an unlisted method or endpoint;
- transport, upstream and malformed responses.

### 10.5 Compatibility checks

Each inventory attempt uses the compatibility check. A stale result is refreshed with
`GET /api/` within the same budget. A subsequent 401 or 403 is handled as an upstream
request error.

## 11. Mutation boundary

Local stdio and remote HTTP expose the same tools. Either transport permits
mutations only when the write switch is enabled, the method, endpoint and request body are
allowlisted, and the caller applies an approved plan. Deletions require explicit approval
covering those steps. InvenTree uses the same service account and token for reads and
mutations, whichever client calls.

Plans and pending verifications belong to the client that created them. Over HTTP the
owner is the authenticated principal (OAuth client ID, issuer and subject); another user,
or the same user through another OAuth client, cannot see, apply or verify the plan.
Each principal has its own plan quota, and at most 64 principals are tracked at once.
Plans stay in process memory and are lost on restart. Remote write access is granted by
the same scope and subject allowlist as remote reads; enable write mode on an HTTP server
only when every allowed subject may change inventory through the service account.

## 12. Endpoint-specific safety verification

Before an inventory endpoint is added to the allowlist, record the following in this
document or the applicable API contract document. The verification source must be the InvenTree source
at the target release, or the official schema for the API version.

| Item | Record |
|---|---|
| Endpoint path | Exact path template |
| HTTP method | Exact allowlisted verb |
| Query parameters | Each one, with its type and source; added to `allowed_params` |
| Permission checks | The view's `permission_classes` and the `role_required` or model used by `RolePermission` |
| Side effects | What the GET handler does besides reading, for example caching, stocktake, notifications, audit entries or plugin hooks |
| Pagination | Envelope, supported `ordering` fields, unique tie-breaker |
| Version-specific behaviour | `api_version.py` entries for the endpoint |
| Verification level | See §13 |

Every endpoint requires explicit verification and allowlisting. The `template` query
parameter on `GET /api/parameter/` is verified against the InvenTree 1.7.4 `ParameterFilter`
foreign-key filter. See [the parameter lookup contract](inventree-parts-stock.md#parameter-instance-lookup).

### 12.1 Structure endpoints (source-verified for 1.7.4 / API 570)

New protected reads and explicitly allowlisted mutations use the contracts below. The
tagged sources are [part views](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/part/api.py),
[part serializers](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/part/serializers.py),
[common views](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/common/api.py),
[common serializers](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/common/serializers.py)
and the [API 570 schema](https://github.com/inventree/schema/blob/main/export/570/api.yaml).

| Path | Methods and views | Serializer and permissions | Effects and query contract |
|---|---|---|---|
| `/api/part/category/` | POST `CategoryList` | `CategorySerializer`, default permissions for `part_partcategory`, add | Creates a tree node. |
| `/api/part/category/{id}/` | PATCH, DELETE `CategoryDetail` | `CategorySerializer` and `CategoryDeleteSerializer`, default permissions for `part_partcategory`, change or delete | Updates category fields including its parent. DELETE has both required flags fixed to false, keeping parts and child categories by reparenting them. The category's assignments are removed. |
| `/api/parameter/template/` | POST `ParameterTemplateList` | `ParameterTemplateSerializer`, `IsStaffOrReadOnlyScope` | Creates a parameter definition. |
| `/api/parameter/template/{id}/` | PATCH, DELETE `ParameterTemplateDetail` | Same serializer and staff restriction | Changes the definition or deletes it, cascading to linked parameter values and assignments. |
| `/api/part/category/parameters/` | POST `CategoryParameterList` | `CategoryParameterTemplateSerializer`, default permissions for `part_partcategoryparametertemplate`, add | Creates a direct assignment with an optional default. |
| `/api/part/category/parameters/{id}/` | GET, PATCH, DELETE `CategoryParameterDetail` | Same serializer, default permissions for `part_partcategoryparametertemplate`, view, change or delete | GET is a side-effect-free detail read. PATCH changes only the default. DELETE removes that assignment. No query parameters. |
| `/api/selection/` | GET, POST `SelectionListList` | `SelectionListSerializer`, `IsStaffOrReadOnlyScope` | POST creates a list. GET is side-effect-free, with integer `limit` and `offset` (DRF limit/offset envelope), `ordering=name` (unique name), and boolean `choices=false` (serializer's optional entries field). |
| `/api/selection/{id}/` | PATCH `SelectionListDetail` | Same serializer and staff restriction | Updates list metadata and flags. The serializer refuses edits to an already locked list. |
| `/api/selection/{list_id}/entry/` | POST `SelectionEntryList` | `SelectionEntrySerializer`, `IsStaffOrReadOnlyScope` | Creates an entry. Its body list ID must match the URL list ID. |
| `/api/selection/{list_id}/entry/{id}/` | PATCH, DELETE `SelectionEntryDetail` | Same serializer and staff restriction | Updates or deletes an entry scoped to the URL list. InvenTree guards locked lists. Removing the default entry clears the list's default reference. |

Mutation URLs accept no query parameters. Each identifier is a positive 32-bit integer.
Compare reads use the protected category, template, assignment and selection-list detail
endpoints. Entry comparisons require the list detail to include all entries and the
specified entry to belong to that list. The client accepts POST 201, PATCH 200 and DELETE 204
as success. Every mutation is sent at most once, and authorization, response-size and
operation-budget controls apply equally to these endpoints. Verification uses the pinned
release and network-free mocks.

### 12.2 Part and parameter-value mutations

These contracts were derived from the InvenTree 1.7.4 source and exercised with
network-free mocks and extensively in eight live inventory cleanup phases. Individual
operations may still lack endpoint-specific endpoint verification. The API-version
compatibility result does not verify these individual contracts.

| Path | Method and source contract | Expected success |
|---|---|---|
| `/api/part/` | POST, `PartList` and `PartSerializer`, part add permission | 201 |
| `/api/part/{id}/` | PATCH, `PartDetail` and `PartSerializer`, part change permission | 200 |
| `/api/part/{id}/` | DELETE, [`PartDetail`](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/part/api.py#L1005) and [`Part.delete`](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/part/models.py#L548-L566), part delete permission, no body | 204, verified by detail GET 404 |
| `/api/parameter/{id}/` | PATCH, `ParameterDetail`, linked-part change permission | 200 |
| `/api/parameter/{id}/` | DELETE, `ParameterDetail`, linked-part change permission | 204 |

Part deletion requires with explicit confirmation. Dependency reporting uses native
filtered counts, including [`variant_of`](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/part/api.py#L717-L723)
on the part list and [`part`](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/order/api.py#L913-L934)
on the sales order line list (`/api/order/so-line/`). Lookup failures yield unknown
counts. Native restrictions, cascades and reference clearing still apply. Part DELETE and
the new filters are source-verified against API 570 and await live acceptance.
Mutations are sent once, without automatic retry.

Company deletion requires with explicit confirmation: `DELETE /api/company/{id}/`
([`CompanyDetail`](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/company/api.py),
`RetrieveUpdateDestroyAPI`, no body, 204, verified by detail GET 404). The company model has
no delete guard. Contacts, addresses, manufacturer parts and supplier parts cascade;
purchase order suppliers, sales order customers and stock item customers are set to null.
Dependency counts use native filters, including the new `customer` filters on
`/api/order/so/` (`SalesOrderFilter`), `/api/order/ro/` (`ReturnOrderFilter`) and
`/api/stock/` (`StockFilter`). Role-limited filters are not queried for companies without
that role. Source-verified against 1.7.4; awaiting live acceptance.

Manufacturer-part deletion cascades to linked supplier parts; supplier-part deletion cascades
to price breaks and clears stock-item and purchase-order-line links. This follows the tagged
[company models](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/company/models.py),
[stock models](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/stock/models.py)
and [order models](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/order/models.py).
Other dependencies have not been comprehensively established.

### 12.3 Stock endpoints (InvenTree 1.7.4, API 570)

The pinned [stock routes and views](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/stock/api.py),
[stock serializers](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/stock/serializers.py),
[stock models](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/stock/models.py)
and [audit views](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/audit/api.py)
define these contracts. The checked-in API 570 components cover stock item and location views.
Stock tracking has used the audit endpoint since API 566.

| Path | Method and serializer | Permissions and behavior |
|---|---|---|
| `/api/stock/` | GET, POST via `StockList` and `StockItemSerializer` | Default permissions on `stock_stockitem`. GET additionally permits `search`, `category` (part subtree), `status`, `location`, `cascade` and `parent` (split source). GET is side-effect-free with the export flag excluded. POST creates one bulk stock item with explicit part, location and quantity. HTTP 201 returns an array. |
| `/api/stock/{id}/` | GET, PATCH, DELETE via `StockDetail` and `StockItemSerializer` | Same model permissions. GET with optional boolean `path_detail` has no side effects. PATCH accepts batch, packaging, expiry and depletion behavior. DELETE returns 204 with an empty body. `StockItem.delete()` refuses only serialized items, unless a global setting allows them, and does not call `can_delete()`. Allocations, test results, tracking and return order lines cascade, installed items cascade through `belongs_to`, and children are re-parented. MCP therefore refuses serialized, allocated, installed, parent and linked items at plan and apply time. Consumed items (`consumed_by`, a nullable FK to `build.Build`) are eligible, because nothing native blocks their deletion and `BuildLine.consumed` is a stored field that `StockItem.delete()` does not update. Pending live verification. |
| `/api/stock/location/` and `/api/stock/location/{id}/` | POST via `StockLocationList`, GET/PATCH/DELETE detail via `StockLocationDetail`, using `LocationSerializer` and `LocationDeleteSerializer` | Default permissions on `stock_stocklocation`. GET detail optionally includes `path_detail` and recursive counts. POST/PATCH change location metadata or tree structure. DELETE returns 204 and requires both cascade flags, which MCP sends as false. |
| `/api/stock/add/`, `/api/stock/remove/`, `/api/stock/count/` | POST via `StockAdd`, `StockRemove` and `StockCount` | Default permissions on `stock_stockitem`. The native adjustment serializers accept `items` with stock `pk` and decimal `quantity`, plus `notes`. The native operation records stock adjustments or the counted balance. |
| `/api/stock/transfer/` | POST via `StockTransfer` and `StockTransferSerializer` | Same model permissions. Adds required destination `location`; each item has `merge=false`. A partial transfer splits the source and returns the normal adjustment response, not the new ID. |
| `/api/stock/change_status/` | POST via `StockChangeStatus` and `StockChangeStatusSerializer` | Same model permissions. Body uses `items` as a list of IDs, `status` and `note`. InvenTree audits the change. |
| `/api/audit/` | GET via `AuditLogViewSet` and `AuditLogEntrySerializer` | `IsAuthenticatedOrReadScope`, with model-based entry filtering and reference redaction. MCP fixes `model_type=stock.stockitem`, requires numeric `model_id` and fixes `include_children=false`. It permits `event_type` plus DRF limit/offset pagination. Read-only; upstream default order is descending timestamp with no unique tie-breaker. |

Writes accept no query parameters. Native transactions return HTTP 201, and MCP verifies
actual stock quantities and locations separately. Stock list and audit pages use bounded
pagination and report the lack of a stable unique order across pages. Stock-location view
access is required for resolving destinations and confirming empty location deletes.
Stock location deletion plans inspect a bounded build-list window across all statuses for
references to the location as a build destination. InvenTree clears those references on
deletion. The plan marks the lookup incomplete if the window or response cannot establish
the full set of affected builds.

### 12.4 Purchasing endpoints (InvenTree 1.7.4, API 570)

Verified against the tagged [purchase views](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/order/api.py),
[serializers](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/order/serializers.py)
and [models](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/order/models.py).

| Path | Methods and effect |
|---|---|
| `/api/order/po/` | GET and POST via `PurchaseOrderViewSet` and `PurchaseOrderSerializer`. GET uses DRF limit/offset and permits search, supplier, status, internal part and ordering by unique reference. The export flag is excluded. POST creates a pending order. |
| `/api/order/po/{id}/` | GET, PATCH of header metadata, and DELETE via `PurchaseOrderViewSet`. The native destroy action has no order-status gate. DELETE requires the native purchase order delete permission and explicit MCP confirmation, sends no body, expects 204 and verifies absence through GET 404. |
| `/api/order/po-extra-line/` | GET via `PurchaseOrderExtraLineViewSet` with the native `order` filter. Used for bounded deletion previews only. |
| `/api/order/po-line/` | GET and POST via `PurchaseOrderLineItemViewSet` and `PurchaseOrderLineItemSerializer`. GET uses DRF limit/offset and order, base-part and received filters. Results have no guaranteed unique order. POST creates a separate line with merge and automatic pricing disabled. |
| `/api/settings/global/CURRENCY_CODES/` | GET via `GlobalSettingsDetail` and `GlobalSettingsSerializer` ([common views](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/common/api.py)). `GlobalSettingsPermissions` allows safe methods for any authenticated user; writes need staff. The fixed key has no interpolation. The value is checked on save by `validate_currency_codes`, which allows only unique ISO codes. MCP normalizes it like `common.currency.currency_codes()`, including the default list for an empty value. The `INVENTREE_CURRENCY_CODES` environment override is not visible through REST. Read-only. |
| `/api/currency/exchange/` | GET via `CurrencyViewSet.exchange` with `IsAuthenticatedOrReadScope`. Returns the default currency, every stored exchange rate and the last update time. Read-only. The refresh action is not allowlisted. |
| `/api/order/po-line/{id}/` | GET, PATCH and DELETE of one line. PATCH supports quantity, reference, target date, destination, `purchase_price` and `purchase_price_currency`. `InvenTreeMoneySerializer` builds `Money(price, currency)` before choice validation, so an unknown code causes HTTP 500. MCP therefore checks currencies against the live setting at plan and apply time. The API 570 serializer requires the existing order and supplier part on PATCH, so both IDs are sent from the checked snapshot. Validation diagnostics use allowlisted field names and fixed text. Deletion requires explicit approval and zero received quantity. |
| `/api/order/po/{id}/issue/`, `hold/`, `cancel/`, `complete/` | Native POST state transitions with HTTP 201. Completion requires all lines to be received. Issue and cancel may trigger InvenTree notifications. |
| `/api/order/po/{id}/receive/` | Native POST via `PurchaseOrderReceiveSerializer`, with one line, decimal supplier-pack quantity, destination and optional batch code. The server creates stock, increments the line's received quantity and may auto-complete the order. HTTP 201 returns created stock rows for readback. |
| `/api/audit/` | Read-only purchase order history via `AuditLogViewSet`. Fixed to model `order.purchaseorder`, a positive order ID and `include_children=false`. DRF limit/offset uses default timestamp order. The server filters audit entries by model access. |
| `/api/stock/` | Adds the native `purchase_order` filter to the protected stock list. GET is side-effect-free with the export flag excluded. |

Order and line mutations use InvenTree's default model permissions on
`order_purchaseorder` and `order_purchaseorderlineitem`. Supplier, location and stock
reads use their existing protected endpoints. Write URLs accept no query parameters.
Receipts and transitions are sent once, followed by readback within the operation budget.
Whole-order DELETE is also sent once. The tagged model cascades removal of
[item lines](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/order/models.py#L2240-L2246)
and [extra lines](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/order/models.py#L2357-L2363).
It clears the [stock purchase order reference](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/stock/models.py#L1208-L1215).
The bounded preview reports incomplete lookups and does not claim to cover indirect links.
Purchase order deletion is source-verified against API 570.

### 12.5 Sourcing dependency discovery (InvenTree 1.7.4, API 570)

Routes and filters are verified in the tagged [company views](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/company/api.py),
[order views](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/order/api.py),
[stock views](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/stock/api.py)
and [common views](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/common/api.py).

| GET path | Filters and behavior |
|---|---|
| `/api/order/po/` and `/api/order/po-line/` | Adds the native supplier-part FK filters `supplier_part` and `part` respectively. Existing purchase permissions apply. |
| `/api/stock/` | Adds FK filters `supplier_part`, `manufacturer_part` and `company`. The latter matches the supplier or the linked manufacturer through the supplier part. Existing stock permissions apply. |
| `/api/company/price-break/` | `SupplierPriceBreakList` and `SupplierPriceBreakSerializer`. Filters on the supplier part (`part`) or its company (`supplier`). Default model permissions apply to `company_supplierpricebreak`. |
| `/api/company/contact/`, `/api/company/address/` | `ContactList` and `AddressList` with their respective serializers and default contact/address view permissions. Filters on company FK. The report uses IDs only. |
| `/api/attachment/` | `AttachmentList` and `AttachmentSerializer`. Requires a fixed sourcing model label (`company`, `manufacturerpart` or `supplierpart`) and positive integer `model_id`. InvenTree filters visibility by parent model type. The report uses IDs only and never fetches attachment content or links. |
| `/api/instance-info/` | `InstanceInfoView` and `InstanceInfoSerializer`, with `IsAuthenticatedOrReadScope`. Requires the sourcing content type and ID, and is called after the object detail read succeeds. Returns attachment, note and parameter counts. The upstream note count is permission-filtered. |

These reads have no side effects with export excluded. Lists use DRF limit/offset pagination.
Only purchase orders have a verified unique ordering for these queries (reference).
Sourcing type and ID scoping are enforced for the generic attachment and instance routes.

Supplier price breaks are managed through `SupplierPriceBreakList`
(`ListCreateAPI`, POST 201) and `SupplierPriceBreakDetail` (`RetrieveUpdateDestroyAPI`:
GET, PATCH 200, DELETE 204) at `/api/company/price-break/` and
`/api/company/price-break/{id}/`, with `SupplierPriceBreakSerializer` (`part` = supplier
part, `quantity`, `price`, `price_currency`). The model requires a quantity of at least 1
(5 decimal places) and one price break per supplier part and quantity. Requests send only
these fields. Unknown currencies are refused against the live `CURRENCY_CODES` setting
before planning, because InvenTree builds the money value before validating the currency.
A price change without a currency carries the stored currency. The serializer calls
model validation on POST and PATCH, and the price field disallows blank values. MCP refuses
explicit null prices and six-place amounts that are ambiguous after native floating-point
serialization. Default model permissions
apply to `company_supplierpricebreak`. Pending live verification.

### 12.6 Build order endpoints (InvenTree 1.7.4, API 570)

Sources: the pinned [build routes and views](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/build/api.py),
[serializers](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/build/serializers.py)
and [models](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/build/models.py),
and the API v570 schema. Permissions are the default model permissions on the build models
(`build` role). Not live-verified.

| Path | Method | Contract |
|---|---|---|
| `/api/build/` | GET (allowlisted parameters only, no export), POST 201 | The `parent` filter identifies child builds for deletion previews. `BuildSerializer` requires a unique reference and positive integer quantity. |
| `/api/build/{id}/` | GET, PATCH 200, DELETE 204 | Part and status are read-only on PATCH. [`BuildDetail.destroy`](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/build/api.py#L383-L396) requires cancelled status. DELETE sends no body, requires explicit confirmation and verifies absence through GET 404. |
| `/api/build/line/`, `/api/build/item/` | GET | Required components with allocated, consumed and stock annotations; allocations. Read-only filters `build`, `build_line`, `part_detail`, `allocations`. BOM deletion planning uses the line endpoint's `bom_item` and `order_outstanding` filters (InvenTree 1.7.4 `BuildLineFilter` and `BuildLineSerializer`). |
| `/api/stock/` | GET | Additionally `build` (outputs) and `consumed_by`. |
| `/api/build/{id}/issue/`, `hold/` | POST 201, no body | Transitions pending or on hold to production; pending or production to on hold. |
| `/api/build/{id}/cancel/`, `finish/` | POST 201 | Cancellation (pending, production, on hold) and native completion (production only). Unless `accept_unallocated` is true, finish checks untracked, non-consumable lines for sufficient allocated and consumed quantities. Both actions may be deferred to the background worker. |
| `/api/build/{id}/allocate/`, `unallocate/` | POST 201 | Allocation items are `build_line`, `stock_item`, `quantity`; unallocation sends `build_line` only (never an unscoped request). |
| `/api/build/{id}/create-output/` | POST 201 | Returns a list of the created stock items. Creation is limited to the ordered quantity less completed and in-production quantities. Sent without serial numbers. |
| `/api/build/{id}/complete/` | POST 200 | Returns a `TaskDetail`. Completion is limited to the selected output quantity and the build's remaining uncompleted quantity. Runs in the background worker. |

Build order deletion cascades to build lines and allocations, and to stock whose
[`consumed_by`](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/stock/models.py#L1188-L1205)
references the build. InvenTree clears the build link on surviving outputs and nulls
references on child builds and external purchase order lines. Dependency lookups are bounded
and report incomplete information. The native DELETE and the added filter are source-verified
against API 570 and await live acceptance.

Not allowlisted: `delete-outputs/`, `scrap-outputs/`, `consume/`,
`auto-allocate/`, and the line and allocation write endpoints. Completion and cancellation are
reported by reading the build back, never by repeating the request.

### 12.7 Part pricing (InvenTree 1.7.4 / API 570)

Source-verified against [pricing views](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/pricing/api.py),
[serializers](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/pricing/serializers.py)
and [models](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/pricing/models.py).
Live acceptance is outstanding. API v562 introduced the `pricing` role and moved
these endpoints under `/api/pricing/`. The default model permissions determine
view, add, change and delete access through that role.

| Path | Allowed methods and views | Serializer and effects |
|---|---|---|
| `/api/pricing/part/{id}/` | GET `PartPricingDetail` | `PartPricingSerializer` and permissions for `PartPricing`. The ID selects the linked part. GET reads cached figures or serializes an unsaved pricing instance. No query parameters or refresh request. |
| `/api/pricing/internal-price/`, `/api/pricing/sale-price/` | GET and POST `PartInternalPriceList`, `PartSalePriceList` | `PartInternalPriceSerializer` and `PartSalePriceSerializer` with permissions for `PartInternalPriceBreak` and `PartSellPriceBreak`. GET has no side effects and accepts the integer DRF pagination parameters `limit` and `offset` and required MCP part filter `part` (foreign key). Uses the paginated envelope and native quantity ordering, unique within the selected part and kind. POST creates one price break and can schedule recalculation. |
| `/api/pricing/internal-price/{id}/`, `/api/pricing/sale-price/{id}/` | GET, PATCH and DELETE `PartInternalPriceDetail`, `PartSalePriceDetail` | Same serializers and permissions as their lists. No query parameters. GET only reads. PATCH updates quantity, price or currency. DELETE removes the price break and returns 204. Both mutations can schedule recalculation. |

Create and update validate enabled currencies with the existing
`CURRENCY_CODES` read. MCP preserves the API's returned decimal digits.
The native money serializer uses floating-point responses, so planning rejects
prices whose six-place values would be ambiguous on read-back.

### 12.8 Native part requirements (InvenTree 1.7.4 / API 570)

The protected `GET /api/part/{id}/requirements/` endpoint maps to
`PartRequirements` (`RetrieveAPI`) with the `Part` queryset, standard
part-model view permissions and `PartRequirementsSerializer`. It accepts
no query parameters and returns a single object without pagination. The
serializer reads stock, demand, allocations and purchasing and production
quantities from the part and related records. It performs no writes or task
scheduling. Source-verified at 1.7.4. Live acceptance is outstanding.
See the tagged [view](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/part/api.py#L479)
and [serializer](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/part/serializers.py#L1043).

### 12.9 Sales orders (InvenTree 1.7.4 / API 570)

Source-verified in the tagged [views](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/order/api.py),
[serializers](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/order/serializers.py)
and [models](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/order/models.py).
The sales model permissions apply to each view. Live acceptance is outstanding.

| Path | Allowed methods and views | Query parameters, serializer and effects |
|---|---|---|
| `/api/order/so/`, `/api/order/so/{id}/` | GET and POST `SalesOrderList`, GET/PATCH/DELETE `SalesOrderDetail` | `SalesOrderSerializer`. List supports integer `limit`, `offset`, `customer`, `status` and text `search`. Detail takes no query. Mutations create, edit or delete the order. Order deletion cascades to lines, extra lines, shipments and allocations. StockItem.sales_order is SET_NULL, so shipped stock and its customer reference remain. Plans enumerate affected IDs and compare them again before deleting. |
| `/api/order/so-line/`, `/api/order/so-line/{id}/` | GET and POST `SalesOrderLineItemList`, GET/PATCH/DELETE `SalesOrderLineItemDetail` | `SalesOrderLineItemSerializer`. List supports integer `limit`, `offset`, `order`, `part`. Line writes can recalculate the native total. |
| `/api/order/so/shipment/`, `/api/order/so/shipment/{id}/` | GET and POST `SalesOrderShipmentList`, GET/PATCH/DELETE `SalesOrderShipmentDetail` | `SalesOrderShipmentSerializer`. List supports integer `limit`, `offset`, `order`. Deleting a shipment would cascade allocations, so MCP requires it to be empty. |
| `/api/order/so-allocation/`, `/api/order/so-allocation/{id}/` | GET `SalesOrderAllocationList`; GET and DELETE `SalesOrderAllocationDetail` | `SalesOrderAllocationSerializer`. List supports integer `limit`, `offset`, `order`, `shipment`, `line`. Delete releases the reservation before shipping. |
| `/api/order/so/{id}/allocate/` | POST `SalesOrderAllocate` | `SalesOrderShipmentAllocationSerializer`. Creates a reservation with native stock locking and validation. |
| `/api/order/so/{id}/issue/`, `hold/`, `cancel/`, `complete/` | POST `SalesOrderIssue`, `SalesOrderHold`, `SalesOrderCancel`, `SalesOrderComplete` | Corresponding order adjustment serializers. Native transitions may send notifications or schedule price recalculation. Cancellation removes allocations. |
| `/api/order/so/shipment/{id}/ship/` | POST `SalesOrderShipmentComplete` | `SalesOrderShipmentCompleteSerializer`. Starts a task that marks the shipment shipped, splits stock as needed, assigns stock to the customer and updates shipped quantities. |
| `/api/order/so-extra-line/` | GET `SalesOrderExtraLineList` | `SalesOrderExtraLineSerializer` for deletion dependency checks. Integer `limit`, `offset`, `order`. |
| `/api/stock/` | Existing GET stock list | Adds integer `sales_order` from `StockItemFilter` for order deletion checks. |
| `/api/audit/` | GET `AuditLogViewSet` | Requires sales order model and ID and `include_children=false`. Also accepts integer `limit`, `offset` and native `ordering`. Audit permission filtering applies. |
| `/api/settings/global/SALESORDER_SHIPMENT_REQUIRES_CHECK/` | GET global setting detail | Fixed key with no query parameters. Used before shipping an unchecked shipment. |

All GETs are read-only. Lists use the native limit/offset envelope. MCP does not
assume unique ordering across multiple pages. Incomplete dependency reads block
destructive operations. POST, PATCH and DELETE requests take no query parameters.

### 12.10 Part variants (InvenTree 1.7.4 / API 570)

The existing protected part endpoints use `PartList`, `PartDetail` and
`PartSerializer` with standard part-model permissions. The GET list adds a
boolean `is_template` and integer `ancestor`. The latter selects all descendants
of the part and excludes the part itself. The existing integer `variant_of`
selects immediate children. List reads use bounded native pagination and the
existing name/ID ordering. The existing POST and PATCH allowlists add
`variant_of`, a nullable part ID whose target must be a template. Plans check
the parent chain before mutation and read the relationship back afterward.

The native `variant_of` foreign key is SET_NULL on template deletion. Native
BOM filtering reads rows owned by the requested assembly plus rows marked
`inherited` on its ancestors. MCP checks ownership against the part ancestry,
keeps original row IDs and performs no writes to inherited rows when linking a
variant. Parameter reads and writes use the exact part ID. Build allocation
continues through the existing protected allocate endpoint and checks native
`allow_variants` and compatible tracking before accepting a descendant.

Source-verified against the tagged [part views](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/part/api.py),
[serializer](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/part/serializers.py)
and [model](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/part/models.py).
Live acceptance remains outstanding.

## 13. Verification terminology

| Level | Meaning |
|---|---|
| **Source-verified contract** | Fields, types and behaviour read from the InvenTree source at the target release, or from the official API schema |
| **Mock-tested behaviour** | The implementation is tested against synthetic fixtures built from a source-verified contract |
| **Live-verified diagnostic contract** | The diagnostic endpoint's real response has been checked against the contract on a real installation |
| **Live-verified inventory endpoint** | An inventory endpoint's behaviour has been checked against a real installation |

The endpoint sections in §12 state where live verification is still outstanding.

A successful diagnostic verification does not establish compatibility with any other
endpoint of API 570.

## 14. MCP server boundary

### 14.1 Transport, startup and logging

- **Transport.** stdio by default: `python -m inventree_mcp` or `inventree-mcp`.
  `--transport http` serves the same tools over authenticated Streamable HTTP
  ([remote-access.md](remote-access.md)); there is no unauthenticated listener.
- **stdout.** Carries only MCP protocol messages. There is no banner and no print to
  stdout. The stdio subprocess test asserts that every stdout line is a JSON-RPC 2.0 message.
- **Logging.** All logging goes to **stderr**, at `INVENTREE_MCP_LOG_LEVEL`:
  - it is configured before `MCPServer` is constructed, so the SDK's own `basicConfig` is a
    no-op;
  - Python warnings are routed into logging;
  - the `httpx2`/`httpcore2` loggers are capped at WARNING, so request URLs (and future query
    values) are never logged;
  - logged events: startup, client ready and closed, tool start and finish with duration
    and safe statuses, failure categories, and the *type* of unexpected exceptions. No
    payloads, tokens, headers or exception locals.
- **Startup.** Configuration is validated before anything else. An invalid configuration
  prints `inventree-mcp: Invalid configuration: …` (variable names and fixed messages only)
  to stderr and exits with status 3, with no output on stdout. A missing `--env-file` exits
  with status 2. No network request happens at import or at startup. The first request is
  made by the first tool call.
- **Lifespan.** One `InvenTreeClient` and one `AccessGate` per server run, closed on
  shutdown. stdin EOF ends the server with status 0 (tested).

### 14.2 Tool errors

Application errors are mapped by category to fixed texts with a `[category]` prefix
(`tools/errors.py`); sourcing validation may instead use a fixed, allowlisted explanation.
A local validation failure (an `InvalidInputError` raised by this server, not for an HTTP 400)
shows its own message. These messages are written in the source and interpolate only
caller-supplied identifiers or local limits, never upstream text. An upstream HTTP 400 keeps the
fixed category text. An HTTP 400 from a native filter that rejects an unknown purchase order or
a company without the filtered role is diagnosed with one detail GET. A missing object is
reported as `[not_found]`, and a role mismatch as the sourcing refusal. An empty purchase order
history is confirmed against the order, so a nonexistent order is never reported as an empty
result.
Unexpected exceptions become `[internal_error]`. Their text never
reaches the client, because the SDK would otherwise include `str(exc)` (ADR-0007 note). See
`docs/tools.md` for when a result is a finding and when it is an error.

### 14.3 No budget substitution

An explicit `budget=` argument must not bypass an active operation budget. `resolve_budget()`
is used by the client, the gate and (through them) `ProtectedOperations`:

- An explicit budget is accepted only if no operation is active, or if it *is* the active
  budget or one of its descendants.
- An unrelated budget, or an ancestor that would skip the active child's tighter limits, is
  refused with `SecurityPolicyError` before any request is made.
- Children still cannot extend the deadline or the request allowance.
- Concurrent requests in one operation share one counter exactly: 6 concurrent requests
  under a cap of 3 send exactly 3.
- This is enforced with explicit checks, and is also exercised under `python -O`.

## 15. Strict tool input

Every tool's argument model is made strict (`tools/common.py`, `strict_tool`): pydantic
`extra="forbid"` and `strict=True`, installed through the SDK's public `Tool` fields.

- **Unknown arguments** are rejected, and the input schema advertises
  `additionalProperties: false`.
- **Identifiers** must be exact integers, 1 to 2³¹−1: `true`, `"5"` and `5.0` are refused.
- **Bounds.** `limit` and `offset` are bounded. Search strings are 1–100 characters, visible,
  with no control characters. `model_type` is an enum (the v570 `ModelTypeD42Enum`).
  Booleans must be JSON booleans.
- **Rejection happens before the tool body runs**, so no InvenTree request is made (tested
  per tool). The message is pydantic's and quotes only the client's own input.
- **Never tool arguments:** security settings such as URLs, endpoints, methods, budgets or
  tokens.
- **Combinations.** The tools have no conflicting filter combinations: every combination of
  `parent_id`, `include_descendants` and `search` has a defined scope.

## 16. Path-template allowlist

`EndpointSpec(takes_id=True)` marks a path with exactly one `{id}` placeholder. This is
checked when the allowlist is declared: a malformed template cannot be declared.

- `Endpoint.resolve(object_id)` accepts only an exact `int` from 1 to 2³¹−1. It is the only
  interpolation into paths; there is no string interpolation and no user URL.
- The final destination check, before the token is attached, requires the raw path to
  equal the resolved path **and** to fully match the template's strict pattern
  (`[1-9][0-9]{0,9}` in place of `{id}`). Leading zeros, encoded digits (`%35`), traversal,
  extra segments and a template path presented as another endpoint are all refused.
- Origin, method and query-parameter checks are unchanged. Every new endpoint is
  *protected*.
- These checks are explicit `if`/`raise`, and are also exercised in the `python -O` child.

The endpoint verification record for every new endpoint (path, method, view, serializer, permission and
role, parameters, pagination, ordering, side effects, version notes, source) is in
`docs/inventree-categories-parameters.md` §2. Notably, `export` is excluded everywhere,
because `DataExportViewMixin` creates an export on GET when it is present.
