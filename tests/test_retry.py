"""Bounded retry orchestration. Deterministic: fake clock, sleep and jitter."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from inventree_mcp.budget import OperationBudget
from inventree_mcp.errors import (
    AuthenticationError,
    IncompatibleVersionError,
    InvalidInputError,
    InvenTreeConnectionError,
    InvenTreeMCPError,
    NotFoundError,
    OperationDeadlineError,
    PermissionDeniedError,
    RateLimitedError,
    RedirectNotAllowedError,
    RequestBudgetExhaustedError,
    RequestTimeoutError,
    ResponseTooLargeError,
    SecurityPolicyError,
    TLSValidationError,
    UnexpectedResponseError,
    UpstreamError,
)
from inventree_mcp.retry import RetryPolicy, retry_delay, with_retries

from .conftest import SENTINEL_TOKEN

pytestmark = pytest.mark.anyio
POLICY = RetryPolicy()


class Harness:
    """A fake clock whose sleep advances time, and a scripted attempt function."""

    def __init__(self, outcomes: list[Any], *, timeout: float = 60, max_requests: int = 30) -> None:
        self.now = 0.0
        self.slept: list[float] = []
        self.outcomes = list(outcomes)
        self.calls = 0
        self.budget = OperationBudget(
            timeout=timeout, max_requests=max_requests, clock=lambda: self.now
        )

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    async def attempt(self) -> str:
        self.calls += 1
        self.budget.consume_request()  # as InvenTreeClient.get_json does
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return str(outcome)

    async def run(self, *, jitter: float = 0.5, policy: RetryPolicy = POLICY) -> str:
        return await with_retries(
            self.attempt,
            budget=self.budget,
            policy=policy,
            description="/api/synthetic/",
            random_fraction=lambda: jitter,
            sleep=self.sleep,
        )


def upstream(status: int) -> UpstreamError:
    return UpstreamError("upstream", status_code=status, retryable=status in {502, 503, 504})


# --------------------------------------------------------------------------- outcomes


async def test_immediate_success() -> None:
    h = Harness(["ok"])
    assert await h.run() == "ok"
    assert (h.calls, h.slept, h.budget.requests_consumed) == (1, [], 1)


async def test_transient_failure_then_success() -> None:
    h = Harness([upstream(503), "ok"])
    assert await h.run() == "ok"
    assert h.calls == 2
    assert h.budget.requests_consumed == 2


async def test_attempts_are_exhausted_after_three() -> None:
    h = Harness([upstream(502), upstream(503), upstream(504), "never"])
    with pytest.raises(UpstreamError) as info:
        await h.run()
    assert info.value.status_code == 504
    assert h.calls == 3
    assert len(h.slept) == 2


@pytest.mark.parametrize(
    "error",
    [
        InvenTreeConnectionError("reset"),
        RequestTimeoutError("slow"),
        upstream(502),
        upstream(503),
        upstream(504),
        RateLimitedError("busy", retry_after=2.0),
    ],
)
async def test_each_retryable_category_is_retried(error: InvenTreeMCPError) -> None:
    h = Harness([error, "ok"])
    assert await h.run() == "ok"
    assert h.calls == 2


@pytest.mark.parametrize(
    "error",
    [
        TLSValidationError("certificate"),
        InvenTreeConnectionError("ssl", retryable=False),  # permanent connection error
        AuthenticationError("401"),
        PermissionDeniedError("403"),
        InvalidInputError("400"),
        NotFoundError("404"),
        upstream(500),
        upstream(501),
        UnexpectedResponseError("malformed"),
        ResponseTooLargeError("too large"),
        SecurityPolicyError("endpoint"),
        RedirectNotAllowedError("redirect"),
        IncompatibleVersionError("version"),
        OperationDeadlineError("deadline"),
        RequestBudgetExhaustedError("budget"),
        RateLimitedError("no retry-after", retry_after=None),
    ],
)
async def test_non_retryable_errors_fail_at_once(error: InvenTreeMCPError) -> None:
    h = Harness([error, "never"])
    with pytest.raises(type(error)):
        await h.run()
    assert h.calls == 1
    assert h.slept == []


async def test_non_mcp_exceptions_propagate_without_retry() -> None:
    h = Harness([RuntimeError("bug"), "never"])
    with pytest.raises(RuntimeError):
        await h.run()
    assert h.calls == 1


# ------------------------------------------------------------------------ Retry-After


@pytest.mark.parametrize("retry_after", [0.0, 1.5, 20.0])
async def test_valid_retry_after_is_honoured_exactly(retry_after: float) -> None:
    h = Harness([RateLimitedError("busy", retry_after=retry_after), "ok"])
    assert await h.run() == "ok"
    assert h.slept == [retry_after]


async def test_excessive_retry_after_is_not_retried() -> None:
    h = Harness([RateLimitedError("busy", retry_after=20.01), "never"])
    with pytest.raises(RateLimitedError):
        await h.run()
    assert h.slept == []


async def test_retry_after_beyond_the_deadline_is_not_waited_for() -> None:
    h = Harness([RateLimitedError("busy", retry_after=10.0), "never"], timeout=10)
    with pytest.raises(RateLimitedError):
        await h.run()
    assert (h.calls, h.slept) == (1, [])


def test_invalid_retry_after_values_never_reach_the_policy() -> None:
    # The client's parse_retry_after yields None for invalid values; None means
    # "do not retry a 429".
    assert retry_delay(RateLimitedError("x", retry_after=None), 1, POLICY, 0.5) is None


# -------------------------------------------------------------- backoff and jitter


@pytest.mark.parametrize(
    ("retry", "fraction", "expected"),
    [
        (1, 0.0, 0.25),
        (1, 1.0, 0.5),
        (2, 0.0, 0.5),
        (2, 0.5, 0.75),
        (3, 1.0, 2.0),
        (5, 1.0, 4.0),  # capped at max_delay
        (9, 0.0, 2.0),
        (1, -3.0, 0.25),  # out-of-range randomness is clamped
        (1, 7.0, 0.5),
    ],
)
def test_backoff_is_exponential_capped_and_jittered(
    retry: int, fraction: float, expected: float
) -> None:
    assert POLICY.backoff(retry, fraction) == pytest.approx(expected)


async def test_backoff_sequence_is_deterministic() -> None:
    h = Harness([upstream(503), upstream(503), "ok"])
    await h.run(jitter=0.0)
    assert h.slept == [0.25, 0.5]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_attempts": 0},
        {"max_attempts": 6},
        {"max_attempts": True},
        {"base_delay": -1},
        {"max_delay": float("inf")},
        {"base_delay": 5, "max_delay": 1},
        {"max_retry_after": float("nan")},
    ],
)
def test_invalid_policies_are_rejected(kwargs: dict[str, Any]) -> None:
    from inventree_mcp.errors import ConfigurationError

    with pytest.raises(ConfigurationError):
        RetryPolicy(**kwargs)


# -------------------------------------------------------------------- budget limits


async def test_no_retry_without_a_remaining_request() -> None:
    h = Harness([upstream(503), "never"], max_requests=1)
    with pytest.raises(UpstreamError):
        await h.run()
    assert (h.calls, h.slept) == (1, [])


async def test_no_retry_when_the_backoff_would_reach_the_deadline() -> None:
    h = Harness([upstream(503), "never"], timeout=0.3)
    with pytest.raises(UpstreamError):
        await h.run(jitter=1.0)  # backoff 0.5 s >= 0.3 s left
    assert h.slept == []


async def test_retries_count_against_the_shared_request_budget() -> None:
    h = Harness([upstream(503), upstream(503), "ok"], max_requests=10)
    await h.run()
    assert h.budget.requests_consumed == 3


async def test_single_attempt_policy_never_retries() -> None:
    h = Harness([upstream(503), "never"])
    with pytest.raises(UpstreamError):
        await h.run(policy=RetryPolicy(max_attempts=1))
    assert h.calls == 1


# ---------------------------------------------------------------------- cancellation


async def test_cancellation_during_a_request_is_not_retried() -> None:
    started = asyncio.Event()
    calls = 0

    async def attempt() -> str:
        nonlocal calls
        calls += 1
        started.set()
        await asyncio.sleep(3600)
        return "never"

    budget = OperationBudget(timeout=60)
    task = asyncio.ensure_future(
        with_retries(attempt, budget=budget, policy=POLICY, description="/api/synthetic/")
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == 1


async def test_cancellation_during_backoff_stops_the_retry() -> None:
    sleeping = asyncio.Event()
    calls = 0

    async def attempt() -> str:
        nonlocal calls
        calls += 1
        raise UpstreamError("busy", status_code=503, retryable=True)

    async def slow_sleep(seconds: float) -> None:
        sleeping.set()
        await asyncio.sleep(3600)

    budget = OperationBudget(timeout=60)
    task = asyncio.ensure_future(
        with_retries(
            attempt, budget=budget, policy=POLICY, description="/api/synthetic/", sleep=slow_sleep
        )
    )
    await sleeping.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == 1


async def test_deadline_during_a_real_backoff_wait() -> None:
    policy = RetryPolicy(base_delay=0.2, max_delay=0.2)

    async def attempt() -> str:
        raise UpstreamError("busy", status_code=503, retryable=True)

    async def stalled_sleep(seconds: float) -> None:
        await asyncio.sleep(3600)  # a sleep that overruns; the deadline must cut it off

    budget = OperationBudget(timeout=0.15)  # real clock; backoff 0.1 s < 0.15 s, so it starts
    with pytest.raises(OperationDeadlineError):
        await asyncio.wait_for(
            with_retries(
                attempt,
                budget=budget,
                policy=policy,
                description="/api/synthetic/",
                random_fraction=lambda: 0.0,
                sleep=stalled_sleep,
            ),
            timeout=30,
        )


# --------------------------------------------------------------------------- logging


async def test_retries_are_logged_without_credentials(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    h = Harness([upstream(503), "ok"])
    await h.run()
    messages = [r.getMessage() for r in caplog.records if r.name == "inventree_mcp.retry"]
    assert messages == ["retrying /api/synthetic/ after upstream (attempt 2 of 3, waiting 0.38 s)"]
    assert all(SENTINEL_TOKEN not in m for m in messages)
