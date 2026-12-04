# ADR-0006: Pagination safety

- **Status:** Accepted (2026-11-29). Implemented in `budget.py`, `retry.py`, `pagination.py` and `operations.py`.

## Context

InvenTree uses DRF `LimitOffsetPagination` with no default page size and no maximum. When
`limit` is omitted it returns the entire result set unpaginated. The `next` URLs it returns are
built from the request's host. Inventory can change while a multi-page read is in progress.

## Decision

1. Always send `limit`. The upstream page size is 100.
2. Do not follow `next` or `previous` URLs. Compute the next offset as
   `offset + len(results)`.
3. **Deterministic ordering.** Every paginated request sends an explicit `ordering` that ends
   with a unique tie-breaker, the primary key, wherever the endpoint supports ordering by it.
   The supported ordering fields per endpoint come from the OpenAPI schema (v570). Where no
   unique ordering key is available, the result is marked `ordering_guaranteed: false`, and
   any aggregate built from it is reported as potentially incomplete.
4. **Duplicate detection.** Track the primary keys already seen. Drop duplicates, count them,
   and report them.
5. **Repeated page detection.** If a page contains no new keys, or is identical to the
   previous page, stop and mark the result incomplete.
6. **Bounds.**
   - A maximum of 20 HTTP requests per operation, **including retries**.
   - A per-operation item cap that is tool-specific.
   - An absolute per-operation deadline (proposed: 60 s) that covers every request, retry and
     backoff wait. A retry that cannot finish before the deadline is not started.
7. **Explicit completeness.** Every multi-page result carries:
   - `complete: bool`;
   - `incomplete_reasons`, a list drawn from `item_cap`, `request_cap`, `deadline`,
     `repeated_page`, `count_changed`, `duplicates_detected` and `ordering_not_guaranteed`;
   - `fetched` and the upstream `count`.
8. **Aggregates.** Any total computed from paginated data is emitted with a completeness
   qualifier. A total from an incomplete fetch is never presented as the total; it is labelled
   as a partial sum. A changing upstream `count` is treated as *one* indication of concurrent
   modification, not the only one.

## Alternatives considered

- **Following `next` with URL validation.** Rejected because it adds an SSRF and host-mismatch
  surface for no benefit.
- **Cursor pagination.** Not offered by these InvenTree endpoints.

## Consequences

- Large inventories may yield explicitly partial results. Tools must offer filters that narrow
  the query instead of raising the caps.

## Implementation notes

These notes record how the decision is implemented, and where implementation refined it.

- **Bounds.** These are:
  - 60 s absolute deadline, monotonic;
  - **30** upstream requests per operation;
  - 20 pages per retrieval;
  - 3 attempts per request.

  The request cap now also counts the account gate's revalidation requests, which is why it
  is above the 20 in point 6. It still includes retries. Nested operations share one budget
  and can only tighten it.
- **Deadline on waits.** Requests, backoff sleeps and lock waits run under `asyncio.timeout`.
  A wait in progress is cancelled at the deadline.
- **Retries.** As in `docs/security.md` §10.2:
  - 429 is retried only with a valid `Retry-After` of at most 20 s;
  - backoff is exponential (0.5 s base, 4 s cap) with equal jitter;
  - no retry starts that the budget cannot afford.
- **Duplicates (point 4).** An identifier seen on an earlier page is dropped, counted and
  reported as `duplicates_detected`. An identifier repeated *within* one page, and any
  malformed envelope, is a failure (`UnexpectedResponseError`), not a partial result.
- **Reasons.** `incomplete_reasons` uses the names in point 7. `item_cap` and `request_cap`
  are named as there. Further reasons are `requested_limit` (a normal, user-requested limit,
  kept apart from an incomplete aggregate), `page_cap` and `non_progressing`.
- **Failures vs partial results.** Only budget exhaustion yields a partial result. Every
  other error, in particular authentication, permission, access-gate and security-policy
  failures, ends the operation as a failure, and the items fetched so far are discarded.
- **No snapshot.** `complete` means that all pages were fetched without a detected
  inconsistency. Offset pagination is not a snapshot (`docs/security.md` §10.3).

## Implementation notes

- **Offset windows.** A retrieval may start at a caller's offset. Such a window carries the
  user-requested reason `requested_offset`, alongside `requested_limit`, and is never
  reported as complete.
- **Unordered endpoints.** For an endpoint without a unique ordering, a result is `complete`
  only when one single page covered the whole collection. That is one consistent query.
  Otherwise it carries `ordering_not_guaranteed`. This applies to
  `/api/part/category/parameters/`, which supports no ordering; the tool uses 250-item pages.
- **Unique orderings used.** Categories use `tree_id,lft` (unique in the MPTT tree), and
  templates use `name` (unique).
- **An empty window beyond the end** is not a consistency problem.

## Implementation notes

- **Unique orderings:** parts use `name,id`, part parameters `template` (unique per part),
  locations `tree_id,lft`.
- **The stock list has no unique ordering**, so a multi-page result is marked
  `ordering_not_guaranteed`.
- **The reverse template lookup** scans the assignment collection in pages of 1000 (up to
  3000). A single page covering the whole collection is complete.

## Open points for re-review

- Which endpoints support `ordering=pk` (or `id`) as a tie-breaker. The category and parameter
  endpoints are tabulated in `docs/inventree-categories-parameters.md`.
