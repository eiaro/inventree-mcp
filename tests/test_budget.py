"""Shared operation budget and deadline enforcement.

Deadline tests that need a real wait use the real monotonic clock with short deadlines and
upstream handlers that block, so the deadline must cancel a wait that is in progress (not
merely be checked between steps).
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from inventree_mcp.access import CompatibilityCheck
from inventree_mcp.budget import OperationBudget, current_budget, operation_budget
from inventree_mcp.client import Endpoint, InvenTreeClient
from inventree_mcp.config import Settings
from inventree_mcp.errors import (
    BudgetExhaustedError,
    ConfigurationError,
    ErrorCategory,
    OperationDeadlineError,
    RequestBudgetExhaustedError,
    SecurityPolicyError,
)

from .helpers import RecordingTransport, json_response
from .inventree_fixtures import encode, info_payload

MakeSettings = Callable[..., Settings]
pytestmark = pytest.mark.anyio


class FakeClock:
    def __init__(self) -> None:
        self.now = 500.0

    def __call__(self) -> float:
        return self.now


def serving(delay_on: set[bytes] | None = None, delay: float = 3600.0) -> Any:
    """Async handler for the API version endpoint; optionally blocks on some paths."""

    async def handler(request: httpx2.Request) -> httpx2.Response:
        if delay_on and request.url.raw_path in delay_on:
            await asyncio.sleep(delay)
        if request.url.raw_path == b"/api/":
            return json_response(encode(info_payload()))
        raise AssertionError("unexpected diagnostic request")

    return handler


# ------------------------------------------------------------------------ accounting


def test_remaining_time_and_requests() -> None:
    clock = FakeClock()
    budget = OperationBudget(timeout=60, max_requests=3, clock=clock)
    assert budget.remaining_time() == 60
    assert budget.remaining_requests() == 3
    budget.consume_request()
    clock.now += 10
    assert budget.remaining_time() == 50
    assert budget.remaining_requests() == 2
    assert budget.requests_consumed == 1


def test_request_budget_exhaustion_is_explicit() -> None:
    budget = OperationBudget(max_requests=2, clock=FakeClock())
    budget.consume_request()
    budget.consume_request()
    with pytest.raises(RequestBudgetExhaustedError) as info:
        budget.consume_request()
    assert info.value.category is ErrorCategory.BUDGET_EXHAUSTED
    assert info.value.retryable is False
    assert budget.requests_consumed == 2


def test_deadline_before_first_request() -> None:
    clock = FakeClock()
    budget = OperationBudget(timeout=1, clock=clock)
    clock.now += 1
    with pytest.raises(OperationDeadlineError) as info:
        budget.consume_request()
    assert info.value.category is ErrorCategory.DEADLINE_EXCEEDED
    assert budget.requests_consumed == 0


@pytest.mark.parametrize("timeout", [0, -1, math.nan, math.inf, 601, True, "60"])
def test_invalid_timeout_rejected(timeout: Any) -> None:
    with pytest.raises(ConfigurationError):
        OperationBudget(timeout=timeout)


@pytest.mark.parametrize("max_requests", [0, -1, 1001, 2.5, True, "30"])
def test_invalid_request_cap_rejected(max_requests: Any) -> None:
    with pytest.raises(ConfigurationError):
        OperationBudget(max_requests=max_requests)


# --------------------------------------------------------------------------- nesting


def test_nested_budgets_share_the_counter() -> None:
    clock = FakeClock()
    parent = OperationBudget(timeout=60, max_requests=5, clock=clock)
    child = parent.child(timeout=60, max_requests=30)
    assert child.remaining_requests() == 5  # never more than the parent has left
    for _ in range(3):
        child.consume_request()
    assert parent.requests_consumed == 3
    assert parent.remaining_requests() == 2
    parent.consume_request()
    parent.consume_request()
    with pytest.raises(RequestBudgetExhaustedError):
        child.consume_request()


def test_child_cannot_extend_or_reset_the_deadline() -> None:
    clock = FakeClock()
    parent = OperationBudget(timeout=10, clock=clock)
    clock.now += 8
    child = parent.child(timeout=60)  # asks for 60 s, gets the parent's remaining 2 s
    assert child.deadline == parent.deadline
    assert child.remaining_time() == 2
    shorter = parent.child(timeout=1)
    assert shorter.deadline < parent.deadline


def test_operation_budget_context_nests_instead_of_resetting() -> None:
    clock = FakeClock()
    assert current_budget() is None
    with operation_budget(timeout=10, max_requests=4, clock=clock) as outer:
        assert current_budget() is outer
        clock.now += 5
        with operation_budget(timeout=60, max_requests=30) as inner:
            assert current_budget() is inner
            assert inner.deadline == outer.deadline
            inner.consume_request()
            assert inner.remaining_requests() == 3
        assert current_budget() is outer
        assert outer.requests_consumed == 1
    assert current_budget() is None


async def test_concurrent_tasks_do_not_share_a_budget_implicitly() -> None:
    seen: list[OperationBudget | None] = []

    async def other_task() -> None:
        seen.append(current_budget())

    task = asyncio.ensure_future(other_task())  # created outside the operation context
    with operation_budget(clock=FakeClock()):
        await task
    assert seen == [None]


# ----------------------------------------------------------------- client accounting


async def test_client_charges_every_request_to_the_budget(make_settings: MakeSettings) -> None:
    transport = RecordingTransport(serving())
    budget = OperationBudget(max_requests=5)
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        await client.get_json(Endpoint.API_ROOT, budget=budget)
        await client.get_json(Endpoint.API_ROOT, budget=budget)
    assert budget.requests_consumed == len(transport.requests) == 2


async def test_client_uses_the_active_operation_budget(make_settings: MakeSettings) -> None:
    transport = RecordingTransport(serving())
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        with operation_budget(max_requests=1) as budget:
            await client.get_json(Endpoint.API_ROOT)
            with pytest.raises(RequestBudgetExhaustedError):
                await client.get_json(Endpoint.API_ROOT)
    assert budget.requests_consumed == 1
    assert len(transport.requests) == 1  # the refused request was never sent


async def test_compatibility_requests_are_charged(make_settings: MakeSettings) -> None:
    transport = RecordingTransport(serving())
    budget = OperationBudget(max_requests=5)
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        await CompatibilityCheck(client).require_verified(budget=budget)
    assert budget.requests_consumed == 1 == len(transport.requests)


# ------------------------------------------------------------------ deadline in flight


async def test_deadline_during_a_request_cancels_it(make_settings: MakeSettings) -> None:
    transport = RecordingTransport(serving({b"/api/"}))
    budget = OperationBudget(timeout=0.05)
    loop = asyncio.get_running_loop()
    started = loop.time()
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        with pytest.raises(OperationDeadlineError) as info:
            await client.get_json(Endpoint.API_ROOT, budget=budget)
    assert loop.time() - started < 5  # the 3600 s upstream wait was cut off
    assert info.value.__cause__ is None
    assert info.value.__context__ is None
    assert "authorization" not in transport.originals[0].headers


async def test_deadline_during_revalidation(make_settings: MakeSettings) -> None:
    transport = RecordingTransport(serving({b"/api/"}))
    budget = OperationBudget(timeout=0.05)
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        gate = CompatibilityCheck(client)
        with pytest.raises(OperationDeadlineError):
            await gate.require_verified(budget=budget)
    assert budget.requests_consumed == 1


async def test_deadline_while_waiting_for_the_validation_lock(
    make_settings: MakeSettings,
) -> None:
    release = asyncio.Event()

    async def handler(request: httpx2.Request) -> httpx2.Response:
        await release.wait()
        response: httpx2.Response = await serving()(request)
        return response

    async with InvenTreeClient(make_settings(), transport=httpx2.MockTransport(handler)) as client:
        gate = CompatibilityCheck(client)
        holder = asyncio.ensure_future(gate.require_verified(budget=OperationBudget(timeout=30)))
        await asyncio.sleep(0.01)  # the holder now owns the lock and waits upstream
        waiter_budget = OperationBudget(timeout=0.05)
        with pytest.raises(OperationDeadlineError):
            await gate.require_verified(budget=waiter_budget)
        assert waiter_budget.requests_consumed == 0  # it never got past the lock
        release.set()
        await holder  # the holder is unaffected and completes its validation
        await gate.require_verified(budget=OperationBudget())


async def test_budget_sleep_refuses_a_wait_beyond_the_deadline() -> None:
    clock = FakeClock()
    budget = OperationBudget(timeout=5, clock=clock)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    with pytest.raises(OperationDeadlineError):
        await budget.sleep(5, sleep=fake_sleep)
    await budget.sleep(4.9, sleep=fake_sleep)
    assert slept == [4.9]


async def test_run_does_not_start_a_step_after_the_deadline() -> None:
    clock = FakeClock()
    budget = OperationBudget(timeout=1, clock=clock)
    clock.now += 2
    started: list[bool] = []

    async def step() -> None:
        started.append(True)

    with pytest.raises(OperationDeadlineError):
        await budget.run(step)
    assert started == []


# ----------------------------------------------------------------------- cancellation


async def test_external_cancellation_propagates_unchanged(make_settings: MakeSettings) -> None:
    transport = RecordingTransport(serving({b"/api/"}))
    budget = OperationBudget(timeout=60)
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        task = asyncio.ensure_future(client.get_json(Endpoint.API_ROOT, budget=budget))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert "authorization" not in transport.originals[0].headers


async def test_inner_timeout_error_is_not_mistaken_for_the_deadline() -> None:
    budget = OperationBudget(timeout=60)

    async def step() -> None:
        raise TimeoutError("raised by the step itself")

    with pytest.raises(TimeoutError, match="raised by the step itself"):
        await budget.run(step)


def test_budget_errors_share_a_base_class() -> None:
    assert issubclass(OperationDeadlineError, BudgetExhaustedError)
    assert issubclass(RequestBudgetExhaustedError, BudgetExhaustedError)


async def test_exhausted_budget_stops_validation_before_any_request(
    make_settings: MakeSettings,
) -> None:
    transport = RecordingTransport(serving())
    budget = OperationBudget(max_requests=1)
    budget.consume_request()  # used up by earlier work in the same operation
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        gate = CompatibilityCheck(client)
        with pytest.raises(RequestBudgetExhaustedError):
            await gate.require_verified(budget=budget)
    assert transport.requests == []


def test_budget_repr_has_no_sensitive_content() -> None:
    assert repr(OperationBudget(timeout=5, max_requests=2, clock=lambda: 0.0)) == (
        "OperationBudget(remaining_time=5.000, requests=0/2)"
    )


async def test_validate_reports_the_budget_error_itself(make_settings: MakeSettings) -> None:
    """Outside a protected operation (diagnostics), exhaustion is reported as such."""
    transport = RecordingTransport(serving())
    budget = OperationBudget(max_requests=1)
    budget.consume_request()
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        gate = CompatibilityCheck(client)
        with pytest.raises(RequestBudgetExhaustedError):
            await gate.validate(budget=budget)


# ------------------------------------------------------------- no budget substitution


async def test_unrelated_budget_is_refused_while_an_operation_is_active(
    make_settings: MakeSettings,
) -> None:
    transport = RecordingTransport(serving())
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        gate = CompatibilityCheck(client)
        with operation_budget(max_requests=1) as active:
            unrelated = OperationBudget(max_requests=30)
            with pytest.raises(SecurityPolicyError, match="must belong to the active operation"):
                await client.get_json(Endpoint.API_ROOT, budget=unrelated)
            with pytest.raises(SecurityPolicyError):
                await gate.require_verified(budget=unrelated)
            with pytest.raises(SecurityPolicyError):
                await gate.validate(budget=unrelated)
            assert active.requests_consumed == 0
            assert unrelated.requests_consumed == 0
    assert transport.requests == []


async def test_an_ancestor_cannot_skip_the_active_childs_limits(
    make_settings: MakeSettings,
) -> None:
    transport = RecordingTransport(serving())
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        with (
            operation_budget(max_requests=30) as outer,
            operation_budget(max_requests=1),
            pytest.raises(SecurityPolicyError),
        ):
            await client.get_json(Endpoint.API_ROOT, budget=outer)
    assert transport.requests == []


async def test_a_valid_child_budget_is_accepted_and_charges_the_parent(
    make_settings: MakeSettings,
) -> None:
    transport = RecordingTransport(serving())
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        with operation_budget(max_requests=5) as active:
            child = active.child(max_requests=2)
            await client.get_json(Endpoint.API_ROOT, budget=child)
            await client.get_json(Endpoint.API_ROOT, budget=active)
            assert (child.requests_consumed, active.requests_consumed) == (1, 2)


async def test_a_child_asking_for_more_requests_gets_no_more_than_the_parent(
    make_settings: MakeSettings,
) -> None:
    transport = RecordingTransport(serving())
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        with operation_budget(max_requests=1) as active:
            generous = active.child(max_requests=30)
            await client.get_json(Endpoint.API_ROOT, budget=generous)
            with pytest.raises(RequestBudgetExhaustedError):
                await client.get_json(Endpoint.API_ROOT, budget=generous)
    assert len(transport.requests) == 1


async def test_a_child_asking_for_a_later_deadline_keeps_the_parents(
    make_settings: MakeSettings,
) -> None:
    transport = RecordingTransport(serving({b"/api/"}))
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        with operation_budget(timeout=0.05) as active:
            later = active.child(timeout=600)
            assert later.deadline == active.deadline
            with pytest.raises(OperationDeadlineError):
                await client.get_json(Endpoint.API_ROOT, budget=later)


async def test_explicit_budget_passes_through_compatibility_and_operations(
    make_settings: MakeSettings,
) -> None:
    from inventree_mcp.operations import ProtectedOperations

    transport = RecordingTransport(serving())
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        ops = ProtectedOperations(client, CompatibilityCheck(client))
        with operation_budget(max_requests=10) as active:
            await ops.get_json(Endpoint.API_ROOT, budget=active.child(max_requests=5))
            assert active.requests_consumed == 2  # 1 validation + 1 request
            with pytest.raises(SecurityPolicyError):
                await ops.get_json(Endpoint.API_ROOT, budget=OperationBudget())
    assert len(transport.requests) == 2


async def test_concurrent_requests_share_one_budget_exactly(make_settings: MakeSettings) -> None:
    transport = RecordingTransport(serving())
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        with operation_budget(max_requests=3) as active:
            results = await asyncio.gather(
                *(client.get_json(Endpoint.API_ROOT) for _ in range(6)), return_exceptions=True
            )
    refused = [r for r in results if isinstance(r, RequestBudgetExhaustedError)]
    assert len(refused) == 3
    assert active.requests_consumed == 3 == len(transport.requests)


def test_explicit_budget_without_an_active_operation_is_used() -> None:
    from inventree_mcp.budget import resolve_budget

    explicit = OperationBudget()
    assert resolve_budget(explicit) is explicit
    assert resolve_budget(None) is None
