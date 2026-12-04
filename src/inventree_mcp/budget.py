"""Shared operation budget: absolute deadline and upstream-request cap.

One :class:`OperationBudget` covers one logical operation. Every upstream request made on its
behalf counts against it: inventory requests, pages, retries, and the account gate's
revalidation requests. Its deadline bounds every *wait* as well: requests in flight, backoff
sleeps and lock waits all run under :meth:`OperationBudget.run`, which cancels the wait when
the deadline passes (``asyncio.timeout``). The deadline is not only checked between steps.

Nesting cannot create an independent budget. :func:`operation_budget` reuses the budget that
is already active in the current task as a *child*. A child shares its parent's request
counter, its deadline is the earlier of the two, and its request cap is the smaller of its
own and the parent's remaining requests. An inner operation can therefore tighten the
limits, but never reset or extend them.

The deadline is measured on a monotonic clock, which is injectable for tests.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Final

from inventree_mcp.errors import (
    ConfigurationError,
    OperationDeadlineError,
    RequestBudgetExhaustedError,
    SecurityPolicyError,
)

__all__ = [
    "DEFAULT_MAX_REQUESTS",
    "DEFAULT_OPERATION_TIMEOUT_SECONDS",
    "OperationBudget",
    "current_budget",
    "operation_budget",
    "resolve_budget",
]

DEFAULT_OPERATION_TIMEOUT_SECONDS: Final = 60.0
DEFAULT_MAX_REQUESTS: Final = 30
_MAX_TIMEOUT_SECONDS: Final = 600.0
_MAX_REQUESTS_CAP: Final = 1000

_current: ContextVar[OperationBudget | None] = ContextVar("inventree_mcp_budget", default=None)


class OperationBudget:
    """Absolute deadline plus a cap on upstream requests, shared by everything in one operation."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_OPERATION_TIMEOUT_SECONDS,
        max_requests: int = DEFAULT_MAX_REQUESTS,
        clock: Callable[[], float] = time.monotonic,
        _parent: OperationBudget | None = None,
    ) -> None:
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, int | float)
            or not 0 < timeout <= _MAX_TIMEOUT_SECONDS
            or math.isnan(timeout)
        ):
            raise ConfigurationError(
                f"operation timeout must be greater than 0 and at most {_MAX_TIMEOUT_SECONDS:g}"
            )
        if (
            isinstance(max_requests, bool)
            or not isinstance(max_requests, int)
            or not 1 <= max_requests <= _MAX_REQUESTS_CAP
        ):
            raise ConfigurationError(f"max_requests must be between 1 and {_MAX_REQUESTS_CAP}")
        self._clock = clock
        self._parent = _parent
        deadline = clock() + float(timeout)
        if _parent is not None:
            deadline = min(deadline, _parent.deadline)
        self._deadline = deadline
        self._max_requests = max_requests
        self._consumed = 0

    def __repr__(self) -> str:
        return (
            f"OperationBudget(remaining_time={self.remaining_time():.3f}, "
            f"requests={self._consumed}/{self._max_requests})"
        )

    # ------------------------------------------------------------------- accounting

    @property
    def deadline(self) -> float:
        return self._deadline

    @property
    def requests_consumed(self) -> int:
        return self._consumed

    def remaining_time(self) -> float:
        return max(0.0, self._deadline - self._clock())

    def remaining_requests(self) -> int:
        own = self._max_requests - self._consumed
        if self._parent is not None:
            own = min(own, self._parent.remaining_requests())
        return max(0, own)

    def check(self) -> None:
        """Raise if the deadline has passed. Explicit check, holds under ``python -O``."""
        if self.remaining_time() <= 0:
            raise OperationDeadlineError("the operation deadline was reached")

    def consume_request(self) -> None:
        """Account for one upstream request, before it is sent. Raises when exhausted."""
        self.check()
        if self.remaining_requests() <= 0:
            raise RequestBudgetExhaustedError("the operation's upstream request budget is used up")
        self._count_one()

    def _count_one(self) -> None:
        self._consumed += 1
        if self._parent is not None:
            self._parent._count_one()  # noqa: SLF001 - same class, parent of this budget

    # ------------------------------------------------------------------- waiting

    async def run[T](self, step: Callable[[], Awaitable[T]]) -> T:
        """Await ``step()`` but no longer than the deadline allows.

        ``step`` is a factory, so nothing is started (no coroutine is created) when the
        deadline has already passed. External cancellation propagates unchanged; only the
        expiry of *this* deadline becomes :class:`OperationDeadlineError`.
        """
        self.check()
        try:
            async with asyncio.timeout(self.remaining_time()) as scope:
                return await step()
        except TimeoutError:
            if not scope.expired():
                raise
        # Only reached when this deadline expired. Raised outside the except block, so the
        # error carries no chained exception.
        raise OperationDeadlineError("the operation deadline was reached")

    async def sleep(
        self, seconds: float, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    ) -> None:
        """Sleep, unless the sleep would outlast the deadline (then raise without sleeping)."""
        if seconds >= self.remaining_time():
            raise OperationDeadlineError("the operation deadline would be reached while waiting")
        await self.run(lambda: sleep(seconds))

    # ------------------------------------------------------------------- nesting

    def is_within(self, other: OperationBudget) -> bool:
        """True if this budget is ``other`` or one of its descendants."""
        budget: OperationBudget | None = self
        while budget is not None:
            if budget is other:
                return True
            budget = budget._parent  # noqa: SLF001 - same class
        return False

    def child(
        self,
        *,
        timeout: float = DEFAULT_OPERATION_TIMEOUT_SECONDS,
        max_requests: int = DEFAULT_MAX_REQUESTS,
    ) -> OperationBudget:
        """A budget nested in this one: shared counter, never a later deadline."""
        return OperationBudget(
            timeout=timeout, max_requests=max_requests, clock=self._clock, _parent=self
        )


def current_budget() -> OperationBudget | None:
    """The budget of the operation running in the current task, if any."""
    return _current.get()


def resolve_budget(explicit: OperationBudget | None) -> OperationBudget | None:
    """The budget a step must be charged to.

    Without an explicit budget, it is the active one. An explicit budget is accepted only if
    no operation is active, or if it *is* the active budget or one of its descendants. An
    unrelated budget, or an ancestor that would skip the active budget's tighter limits, is
    refused. Explicit substitution can therefore never grant more requests or more time.
    """
    active = _current.get()
    if explicit is None:
        return active
    if active is not None and not explicit.is_within(active):
        raise SecurityPolicyError(
            "an explicit operation budget must belong to the active operation"
        )
    return explicit


@contextmanager
def operation_budget(
    *,
    timeout: float = DEFAULT_OPERATION_TIMEOUT_SECONDS,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[OperationBudget]:
    """Open the budget for an operation, or a child of the operation already running.

    ``clock`` is used only for a top-level budget; a child always uses its parent's clock.
    """
    parent = _current.get()
    if parent is not None:
        budget = parent.child(timeout=timeout, max_requests=max_requests)
    else:
        budget = OperationBudget(timeout=timeout, max_requests=max_requests, clock=clock)
    token = _current.set(budget)
    try:
        yield budget
    finally:
        _current.reset(token)
