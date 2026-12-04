"""Pagination engine. Synthetic fetch functions only; no HTTP."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from inventree_mcp.budget import OperationBudget
from inventree_mcp.errors import (
    AuthenticationError,
    ConfigurationError,
    IncompatibleVersionError,
    OperationDeadlineError,
    PermissionDeniedError,
    SecurityPolicyError,
    UnexpectedResponseError,
    UpstreamError,
)
from inventree_mcp.pagination import IncompleteReason, PaginationLimits, paginate

pytestmark = pytest.mark.anyio
EVIL_NEXT = "https://evil.example/api/part/?limit=100&offset=100"


class Collection:
    """A DRF LimitOffsetPagination endpoint over ``ids``; records every (offset, limit)."""

    def __init__(self, ids: list[int], *, budget: OperationBudget | None = None) -> None:
        self.ids = ids
        self.calls: list[tuple[int, int]] = []
        self.budget = budget
        self.count_override: Callable[[int], int] | None = None
        self.page_override: Callable[[int, int], list[int]] | None = None

    async def fetch(self, offset: int, limit: int) -> Any:
        if self.budget is not None:
            self.budget.consume_request()  # as InvenTreeClient.get_json does
        self.calls.append((offset, limit))
        page = (
            self.page_override(offset, limit)
            if self.page_override
            else self.ids[offset : offset + limit]
        )
        count = self.count_override(len(self.calls)) if self.count_override else len(self.ids)
        return {
            "count": count,
            "next": EVIL_NEXT,
            "previous": "https://evil.example/previous",
            "results": [{"pk": i, "name": f"part {i}"} for i in page],
        }


def budget(**kwargs: Any) -> OperationBudget:
    return OperationBudget(**kwargs)


async def run(collection: Collection, **kwargs: Any) -> Any:
    kwargs.setdefault("ordering_guaranteed", True)
    kwargs.setdefault("budget", collection.budget or budget())
    return await paginate(collection.fetch, **kwargs)


SMALL = PaginationLimits(page_size=10, max_pages=20, max_items=1000)


# ------------------------------------------------------------------------- normal cases


async def test_empty_collection_is_complete() -> None:
    c = Collection([])
    result = await run(c, limits=SMALL)
    assert result.complete
    assert result.items == ()
    assert result.total_reported == 0
    assert result.pages_fetched == 1
    assert result.next_offset is None
    assert c.calls == [(0, 10)]  # an explicit limit is always sent


async def test_single_page() -> None:
    c = Collection(list(range(1, 8)))
    result = await run(c, limits=SMALL)
    assert result.complete
    assert [item["pk"] for item in result.items] == list(range(1, 8))
    assert (result.returned, result.pages_fetched) == (7, 1)


async def test_multiple_pages_with_a_final_short_page() -> None:
    c = Collection(list(range(1, 26)))
    result = await run(c, limits=SMALL)
    assert result.complete
    assert result.returned == 25
    assert c.calls == [(0, 10), (10, 10), (20, 10)]  # offsets computed locally


async def test_exact_multiple_of_the_page_size_needs_no_extra_request() -> None:
    c = Collection(list(range(1, 21)))
    result = await run(c, limits=SMALL)
    assert result.complete
    assert c.calls == [(0, 10), (10, 10)]


async def test_upstream_continuation_urls_are_never_requested() -> None:
    c = Collection(list(range(1, 31)))
    await run(c, limits=SMALL)
    assert all(isinstance(offset, int) for offset, _ in c.calls)
    assert c.calls == [(0, 10), (10, 10), (20, 10)]


async def test_requests_consumed_counts_the_charged_requests() -> None:
    b = budget(max_requests=30)
    result = await run(Collection(list(range(1, 26)), budget=b), limits=SMALL)
    assert result.requests_consumed == 3 == b.requests_consumed


# ------------------------------------------------------------------------- limits


async def test_requested_limit_is_reported_as_a_normal_limit() -> None:
    c = Collection(list(range(1, 51)))
    result = await run(c, limits=SMALL, requested_limit=15)
    assert not result.complete
    assert result.limited_by_request
    assert result.consistent
    assert result.incomplete_reasons == (IncompleteReason.REQUESTED_LIMIT,)
    assert result.returned == 15
    assert c.calls == [(0, 10), (10, 5)]  # never fetches beyond what is needed
    assert result.next_offset == 15


async def test_requested_limit_equal_to_the_collection_is_complete() -> None:
    result = await run(Collection(list(range(1, 16))), limits=SMALL, requested_limit=15)
    assert result.complete


async def test_item_cap_is_an_incomplete_aggregate() -> None:
    limits = PaginationLimits(page_size=10, max_pages=20, max_items=25)
    result = await run(Collection(list(range(1, 101))), limits=limits)
    assert not result.complete
    assert result.incomplete_reasons == (IncompleteReason.ITEM_CAP,)
    assert not result.limited_by_request
    assert result.returned == 25
    assert result.total_reported == 100


async def test_requested_limit_above_the_item_cap_uses_the_item_cap() -> None:
    limits = PaginationLimits(page_size=10, max_pages=20, max_items=25)
    result = await run(Collection(list(range(1, 101))), limits=limits, requested_limit=500)
    assert result.incomplete_reasons == (IncompleteReason.ITEM_CAP,)


async def test_page_cap() -> None:
    limits = PaginationLimits(page_size=10, max_pages=2, max_items=1000)
    c = Collection(list(range(1, 101)))
    result = await run(c, limits=limits)
    assert result.incomplete_reasons == (IncompleteReason.PAGE_CAP,)
    assert result.pages_fetched == 2
    assert len(c.calls) == 2
    assert result.next_offset == 20


async def test_request_cap_ends_with_an_incomplete_result() -> None:
    b = budget(max_requests=2)
    result = await run(Collection(list(range(1, 101)), budget=b), limits=SMALL)
    assert result.incomplete_reasons == (IncompleteReason.REQUEST_CAP,)
    assert result.returned == 20
    assert result.requests_consumed == 2


async def test_deadline_ends_with_an_incomplete_result() -> None:
    now = [0.0]
    b = OperationBudget(timeout=10, clock=lambda: now[0])
    c = Collection(list(range(1, 101)), budget=b)
    original = c.fetch

    async def slow_fetch(offset: int, limit: int) -> Any:
        payload = await original(offset, limit)
        now[0] += 6  # each page takes 6 s of the 10 s budget
        return payload

    result = await paginate(slow_fetch, budget=b, ordering_guaranteed=True, limits=SMALL)
    assert result.incomplete_reasons == (IncompleteReason.DEADLINE,)
    assert result.returned == 20


async def test_deadline_raised_inside_a_fetch_is_an_incomplete_result() -> None:
    calls = 0

    async def fetch(offset: int, limit: int) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OperationDeadlineError("deadline")
        return {"count": 30, "next": None, "previous": None,
                "results": [{"pk": i} for i in range(1, 11)]}  # fmt: skip

    result = await paginate(fetch, budget=budget(), ordering_guaranteed=True, limits=SMALL)
    assert result.incomplete_reasons == (IncompleteReason.DEADLINE,)
    assert result.returned == 10


async def test_unguaranteed_ordering_single_whole_page_is_complete() -> None:
    """One page covering the whole collection is one consistent query."""
    result = await run(Collection(list(range(1, 6))), limits=SMALL, ordering_guaranteed=False)
    assert result.complete
    assert result.incomplete_reasons == ()


async def test_unguaranteed_ordering_across_pages_is_never_complete() -> None:
    result = await run(Collection(list(range(1, 26))), limits=SMALL, ordering_guaranteed=False)
    assert not result.complete
    assert result.incomplete_reasons == (IncompleteReason.ORDERING_NOT_GUARANTEED,)
    assert not result.consistent
    assert result.returned == 25


async def test_unguaranteed_ordering_with_a_capped_single_page_is_flagged() -> None:
    result = await run(
        Collection(list(range(1, 26))), limits=SMALL, ordering_guaranteed=False, requested_limit=5
    )
    assert IncompleteReason.ORDERING_NOT_GUARANTEED in result.incomplete_reasons


async def test_window_starting_at_an_offset_is_user_requested() -> None:
    c = Collection(list(range(1, 51)))
    result = await run(c, limits=SMALL, start_offset=20, requested_limit=10)
    assert [item["pk"] for item in result.items] == list(range(21, 31))
    assert set(result.incomplete_reasons) == {
        IncompleteReason.REQUESTED_OFFSET,
        IncompleteReason.REQUESTED_LIMIT,
    }
    assert result.limited_by_request
    assert result.has_more
    assert result.next_offset == 30
    assert c.calls == [(20, 10)]


async def test_last_window_has_no_more() -> None:
    result = await run(Collection(list(range(1, 26))), limits=SMALL, start_offset=20)
    assert result.returned == 5
    assert result.incomplete_reasons == (IncompleteReason.REQUESTED_OFFSET,)
    assert not result.has_more


async def test_window_beyond_the_end_is_empty_not_inconsistent() -> None:
    result = await run(Collection(list(range(1, 11))), limits=SMALL, start_offset=50)
    assert result.returned == 0
    assert result.incomplete_reasons == (IncompleteReason.REQUESTED_OFFSET,)
    assert result.consistent
    assert not result.has_more


@pytest.mark.parametrize("value", [-1, True, 1.5])
async def test_invalid_start_offset(value: Any) -> None:
    with pytest.raises(ConfigurationError):
        await run(Collection([1]), start_offset=value)


# ------------------------------------------------------------------ consistency signals


async def test_duplicates_across_pages_are_dropped_and_reported() -> None:
    c = Collection(list(range(1, 31)))
    # Simulates an insert at the front between pages: page 2 repeats item 10.
    c.page_override = lambda offset, limit: (
        list(range(offset, offset + limit)) if offset else (list(range(1, 11)))
    )
    result = await run(c, limits=SMALL)
    assert IncompleteReason.DUPLICATES_DETECTED in result.incomplete_reasons
    pks = [item["pk"] for item in result.items]
    assert len(pks) == len(set(pks))
    assert not result.complete
    assert result.consistency_warnings


async def test_duplicate_identifier_within_a_page_is_a_failure() -> None:
    c = Collection([1, 2, 2, 3])
    with pytest.raises(UnexpectedResponseError, match="repeats an identifier"):
        await run(c, limits=SMALL)


async def test_repeated_identical_page_stops_retrieval() -> None:
    c = Collection(list(range(1, 31)))
    c.page_override = lambda offset, limit: list(range(1, 11))  # server ignores offset
    result = await run(c, limits=SMALL)
    assert result.incomplete_reasons == (IncompleteReason.REPEATED_PAGE,)
    assert result.returned == 10
    assert len(c.calls) == 2


async def test_page_without_new_items_stops_retrieval() -> None:
    c = Collection(list(range(1, 31)))
    c.page_override = lambda offset, limit: (
        [1, 2, 3, 4, 5, 6, 7, 8, 9, 10][::-1] if offset else (list(range(1, 11)))
    )
    result = await run(c, limits=SMALL)
    assert result.incomplete_reasons == (IncompleteReason.REPEATED_PAGE,)


async def test_empty_page_before_the_count_is_non_progressing() -> None:
    c = Collection(list(range(1, 31)))
    c.page_override = lambda offset, limit: [] if offset >= 10 else list(range(1, 11))
    result = await run(c, limits=SMALL)
    assert result.incomplete_reasons == (IncompleteReason.NON_PROGRESSING,)
    assert len(c.calls) == 2


async def test_short_page_before_the_count_is_non_progressing() -> None:
    c = Collection(list(range(1, 31)))
    c.page_override = lambda offset, limit: list(range(offset + 1, offset + 6))
    result = await run(c, limits=SMALL)
    assert result.incomplete_reasons == (IncompleteReason.NON_PROGRESSING,)


async def test_changing_count_stops_and_is_reported() -> None:
    c = Collection(list(range(1, 31)))
    c.count_override = lambda call: 30 if call == 1 else 31
    result = await run(c, limits=SMALL)
    assert IncompleteReason.COUNT_CHANGED in result.incomplete_reasons
    assert result.total_reported == 30
    assert not result.complete
    assert len(c.calls) == 2


async def test_more_items_than_reported_is_a_count_inconsistency() -> None:
    c = Collection(list(range(1, 11)))
    c.count_override = lambda call: 5  # 10 items returned for a reported count of 5
    result = await run(c, limits=SMALL)
    assert result.incomplete_reasons == (IncompleteReason.COUNT_CHANGED,)
    assert not result.complete
    assert "more items were returned than reported" in result.consistency_warnings


# ------------------------------------------------------------------ envelope validation


@pytest.mark.parametrize(
    "payload",
    [
        [],
        None,
        {"count": 1, "results": [{"pk": 1}]},  # missing next/previous
        {"count": 1, "next": None, "previous": None, "results": [{"pk": 1}], "extra": 1},
        {"count": "1", "next": None, "previous": None, "results": []},
        {"count": True, "next": None, "previous": None, "results": []},
        {"count": -1, "next": None, "previous": None, "results": []},
        {"count": 1.0, "next": None, "previous": None, "results": []},
        {"count": 1, "next": 5, "previous": None, "results": []},
        {"count": 1, "next": None, "previous": {}, "results": []},
        {"count": 1, "next": None, "previous": None, "results": {"pk": 1}},
        {"count": 1, "next": None, "previous": None, "results": ["1"]},
        {"count": 1, "next": None, "previous": None, "results": [{"id": 1}]},
        {"count": 1, "next": None, "previous": None, "results": [{"pk": "1"}]},
        {"count": 1, "next": None, "previous": None, "results": [{"pk": 0}]},
        {"count": 1, "next": None, "previous": None, "results": [{"pk": True}]},
        {"count": 1, "next": None, "previous": None, "results": [{"pk": None}]},
        {"count": 99, "next": None, "previous": None, "results": [{"pk": i} for i in range(1, 12)]},
    ],
)
async def test_malformed_envelopes_are_failures(payload: Any) -> None:
    async def fetch(offset: int, limit: int) -> Any:
        return payload

    with pytest.raises(UnexpectedResponseError):
        await paginate(fetch, budget=budget(), ordering_guaranteed=True, limits=SMALL)


async def test_custom_identifier_field() -> None:
    async def fetch(offset: int, limit: int) -> Any:
        return {"count": 2, "next": None, "previous": None, "results": [{"id": 1}, {"id": 2}]}

    result = await paginate(
        fetch, budget=budget(), ordering_guaranteed=True, limits=SMALL, id_field="id"
    )
    assert result.complete


# --------------------------------------------------------------- failures are not partial


@pytest.mark.parametrize(
    "error",
    [
        AuthenticationError("401"),
        PermissionDeniedError("403"),
        IncompatibleVersionError("API version"),
        SecurityPolicyError("permit"),
        UpstreamError("500"),
    ],
)
async def test_failure_after_partial_retrieval_discards_the_items(error: Exception) -> None:
    calls = 0

    async def fetch(offset: int, limit: int) -> Any:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise error
        return {"count": 50, "next": None, "previous": None,
                "results": [{"pk": offset + i} for i in range(1, 11)]}  # fmt: skip

    with pytest.raises(type(error)):
        await paginate(fetch, budget=budget(), ordering_guaranteed=True, limits=SMALL)


# --------------------------------------------------------------------------- arguments


@pytest.mark.parametrize("value", [0, -1, True, 2.5])
async def test_invalid_requested_limit(value: Any) -> None:
    with pytest.raises(ConfigurationError):
        await run(Collection([1]), requested_limit=value)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"page_size": 0},
        {"page_size": 1001},
        {"max_pages": 0},
        {"max_items": 0},
        {"page_size": True},
    ],
)
def test_invalid_limits(kwargs: dict[str, int]) -> None:
    with pytest.raises(ConfigurationError):
        PaginationLimits(**kwargs)
