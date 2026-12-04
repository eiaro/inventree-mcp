"""Bounded limit/offset pagination with explicit completeness (ADR-0006).

The engine is independent of HTTP: it calls an injected ``fetch(offset, limit)`` and validates
what comes back. Production code passes a fetch built on
:meth:`inventree_mcp.operations.ProtectedOperations.get_json`; tests pass synthetic fetches.

Rules:

* Every page request carries an explicit ``limit``. Offsets are computed locally as
  ``offset + len(results)``. ``next``/``previous`` URLs are type-checked and then ignored:
  they are never requested.
* The caller must declare whether the ordering is guaranteed: a documented ordering that
  ends with a unique key. If it is not, a result is ``complete`` only when one single page
  covered the whole collection (one consistent query); otherwise it carries
  ``ordering_not_guaranteed``.
* A retrieval may start at a caller-chosen offset. Such a window is reported with the
  user-requested reason ``requested_offset``, never as complete.
* Envelopes are validated strictly: an object with exactly the DRF ``LimitOffsetPagination``
  keys ``count``, ``next``, ``previous`` and ``results``; ``count`` a non-negative ``int``;
  ``results`` a list of objects, no longer than the requested limit; each item carrying a
  positive ``int`` identifier, and no identifier repeated within a page. A violation is a
  **failure** (:class:`UnexpectedResponseError`), never a partial result.
* Bounded by the page cap, the item cap, the shared request budget and the shared deadline.
* Consistency signals stop the retrieval and mark it incomplete: a changed ``count``, an
  identifier already seen on an earlier page (the duplicate is dropped and counted), a page
  with no new identifiers or identical to the previous one, an empty page before ``count``,
  or a short page before ``count``.
* Failures are not turned into partial results. Only budget exhaustion (deadline or request
  cap) ends a retrieval as an *incomplete result*. Every other error propagates, and the
  items fetched so far are discarded: authentication, permission, access-gate, security-
  policy, compatibility, transport, upstream and malformed-response failures.

Limitation: offset pagination is not a snapshot. Even with a unique ordering and an unchanged
``count``, concurrent inserts and deletes can shift items between pages, so items can be
missed or seen twice without any detectable signal. ``complete`` means "every page was
fetched and no inconsistency was detected", not "an atomic snapshot of the collection".
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import JsonValue
from inventree_mcp.errors import (
    ConfigurationError,
    OperationDeadlineError,
    RequestBudgetExhaustedError,
    UnexpectedResponseError,
)

__all__ = [
    "IncompleteReason",
    "PagedResult",
    "PaginationLimits",
    "paginate",
]

_ENVELOPE_KEYS: Final = frozenset({"count", "next", "previous", "results"})
_MAX_COUNT: Final = 10**9

type Item = dict[str, JsonValue]
type Fetch = Callable[[int, int], Awaitable[JsonValue]]


class IncompleteReason(StrEnum):
    #: The caller asked for at most N items (a normal, user-requested limit).
    REQUESTED_LIMIT = "requested_limit"
    #: The caller asked for a window starting after the first item (normal, user-requested).
    REQUESTED_OFFSET = "requested_offset"
    ITEM_CAP = "item_cap"
    PAGE_CAP = "page_cap"
    REQUEST_CAP = "request_cap"
    DEADLINE = "deadline"
    ORDERING_NOT_GUARANTEED = "ordering_not_guaranteed"
    COUNT_CHANGED = "count_changed"
    DUPLICATES_DETECTED = "duplicates_detected"
    REPEATED_PAGE = "repeated_page"
    NON_PROGRESSING = "non_progressing"


_REQUESTED: Final = frozenset({IncompleteReason.REQUESTED_LIMIT, IncompleteReason.REQUESTED_OFFSET})

#: Reasons that say the *collection* could not be retrieved consistently, as opposed to a
#: limit that stopped the retrieval early.
CONSISTENCY_REASONS: Final = frozenset(
    {
        IncompleteReason.ORDERING_NOT_GUARANTEED,
        IncompleteReason.COUNT_CHANGED,
        IncompleteReason.DUPLICATES_DETECTED,
        IncompleteReason.REPEATED_PAGE,
        IncompleteReason.NON_PROGRESSING,
    }
)


@dataclass(frozen=True, slots=True)
class PaginationLimits:
    page_size: int = 100
    max_pages: int = 20
    max_items: int = 1000

    def __post_init__(self) -> None:
        for name, value, upper in (
            ("page_size", self.page_size, 1000),
            ("max_pages", self.max_pages, 100),
            ("max_items", self.max_items, 100_000),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= upper:
                raise ConfigurationError(f"{name} must be between 1 and {upper}")


@dataclass(frozen=True, slots=True)
class PagedResult:
    """Outcome of one paginated retrieval. Internal model; not an MCP output schema."""

    items: tuple[Item, ...]
    returned: int
    total_reported: int | None  # upstream ``count`` from the first page
    pages_fetched: int
    requests_consumed: int  # all upstream requests charged during the retrieval
    complete: bool
    incomplete_reasons: tuple[IncompleteReason, ...]
    consistency_warnings: tuple[str, ...]  # fixed texts
    next_offset: int | None  # where a continuation would start; None when complete

    @property
    def limited_by_request(self) -> bool:
        """True when only the caller's own window (limit and/or offset) made it partial."""
        return bool(self.incomplete_reasons) and set(self.incomplete_reasons) <= _REQUESTED

    @property
    def has_more(self) -> bool:
        """More items are reported after this window."""
        return (
            self.total_reported is not None
            and self.next_offset is not None
            and self.next_offset < self.total_reported
        )

    @property
    def consistent(self) -> bool:
        """False when any signal says the pages may not form a consistent collection."""
        return not CONSISTENCY_REASONS.intersection(self.incomplete_reasons)


def parse_page(
    payload: JsonValue, *, limit: int, id_field: str
) -> tuple[int, list[Item], list[int]]:
    """Validate one envelope strictly. Returns (count, results, identifiers)."""
    if not isinstance(payload, dict) or set(payload) != _ENVELOPE_KEYS:
        raise UnexpectedResponseError("the paginated response envelope is not as expected")
    count = payload["count"]
    if type(count) is not int or not 0 <= count <= _MAX_COUNT:
        raise UnexpectedResponseError("the paginated response has an invalid count")
    for link in (payload["next"], payload["previous"]):
        # Continuation links are validated for type only. They are never requested.
        if link is not None and type(link) is not str:
            raise UnexpectedResponseError("the paginated response has an invalid link field")
    results = payload["results"]
    if not isinstance(results, list) or len(results) > limit:
        raise UnexpectedResponseError("the paginated response has an invalid result list")
    items: list[Item] = []
    identifiers: list[int] = []
    for item in results:
        if not isinstance(item, dict):
            raise UnexpectedResponseError("a paginated result is not an object")
        identifier = item.get(id_field)
        if type(identifier) is not int or identifier < 1:
            raise UnexpectedResponseError("a paginated result has an invalid identifier")
        items.append(item)
        identifiers.append(identifier)
    if len(set(identifiers)) != len(identifiers):
        raise UnexpectedResponseError("a paginated page repeats an identifier")
    return count, items, identifiers


async def paginate(
    fetch: Fetch,
    *,
    budget: OperationBudget,
    ordering_guaranteed: bool,
    limits: PaginationLimits | None = None,
    requested_limit: int | None = None,
    id_field: str = "pk",
    start_offset: int = 0,
) -> PagedResult:
    """Fetch pages until the collection is complete or a bound or signal stops retrieval."""
    limits = limits or PaginationLimits()
    if requested_limit is not None and (
        isinstance(requested_limit, bool)
        or not isinstance(requested_limit, int)
        or requested_limit < 1
    ):
        raise ConfigurationError("requested_limit must be a positive integer")
    if isinstance(start_offset, bool) or not isinstance(start_offset, int) or start_offset < 0:
        raise ConfigurationError("start_offset must be a non-negative integer")
    if requested_limit is not None and requested_limit <= limits.max_items:
        cap, cap_reason = requested_limit, IncompleteReason.REQUESTED_LIMIT
    else:
        cap, cap_reason = limits.max_items, IncompleteReason.ITEM_CAP

    requests_at_start = budget.requests_consumed
    items: list[Item] = []
    seen: set[int] = set()
    reasons: list[IncompleteReason] = []
    warnings: list[str] = []
    if start_offset:
        reasons.append(IncompleteReason.REQUESTED_OFFSET)
    total: int | None = None
    offset = start_offset
    pages = 0
    previous_ids: list[int] | None = None

    def stop(reason: IncompleteReason, warning: str | None = None) -> None:
        if reason not in reasons:
            reasons.append(reason)
        if warning is not None and warning not in warnings:
            warnings.append(warning)

    while total is None or offset < total:
        if len(items) >= cap:
            stop(cap_reason)
            break
        if pages >= limits.max_pages:
            stop(IncompleteReason.PAGE_CAP)
            break
        limit = min(limits.page_size, cap - len(items))
        try:
            budget.check()
            payload = await fetch(offset, limit)
        except RequestBudgetExhaustedError:
            stop(IncompleteReason.REQUEST_CAP)
            break
        except OperationDeadlineError:
            stop(IncompleteReason.DEADLINE)
            break
        pages += 1
        count, page_items, ids = parse_page(payload, limit=limit, id_field=id_field)

        if total is None:
            total = count
        elif count != total:
            stop(IncompleteReason.COUNT_CHANGED, "the collection size changed during retrieval")
        if previous_ids is not None and ids and ids == previous_ids:
            stop(IncompleteReason.REPEATED_PAGE, "the server returned the same page twice")
            break

        new = [(i, item) for i, item in zip(ids, page_items, strict=True) if i not in seen]
        if page_items and not new:
            stop(IncompleteReason.REPEATED_PAGE, "a page contained no new items")
            break
        if len(new) != len(page_items):
            stop(
                IncompleteReason.DUPLICATES_DETECTED,
                "items already returned on an earlier page were returned again and dropped",
            )
        for identifier, item in new:
            seen.add(identifier)
            items.append(item)
        offset += len(page_items)
        previous_ids = ids

        if IncompleteReason.COUNT_CHANGED in reasons:
            break
        if offset > total and page_items:
            stop(IncompleteReason.COUNT_CHANGED, "more items were returned than reported")
            break
        if offset < total and len(page_items) < limit:
            stop(
                IncompleteReason.NON_PROGRESSING,
                "a page ended before the reported collection size was reached",
            )
            break

    whole_collection_in_one_page = (
        pages == 1 and start_offset == 0 and total is not None and offset >= total
    )
    if not ordering_guaranteed and not whole_collection_in_one_page:
        reasons.append(IncompleteReason.ORDERING_NOT_GUARANTEED)
    complete = not reasons and total is not None and len(items) == total
    return PagedResult(
        items=tuple(items),
        returned=len(items),
        total_reported=total,
        pages_fetched=pages,
        requests_consumed=budget.requests_consumed - requests_at_start,
        complete=complete,
        incomplete_reasons=tuple(reasons),
        consistency_warnings=tuple(warnings),
        next_offset=None if complete else offset,
    )
