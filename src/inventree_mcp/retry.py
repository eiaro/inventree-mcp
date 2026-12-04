"""Bounded retry orchestration (ADR-0006).

Only errors that the client explicitly classified as transient are retried. The
classification is the ``retryable`` flag that every :class:`InvenTreeMCPError` carries:

* retried: connection failures and resets, request timeouts, HTTP 502/503/504, and HTTP 429
  **only** with a valid ``Retry-After`` no longer than :attr:`RetryPolicy.max_retry_after`;
* never retried: TLS certificate failures, other TLS failures, permanent connection errors,
  401, 403, 400, 404, other statuses, malformed or oversized responses, security-policy
  violations (method, endpoint, origin, redirect, permit), account-gate refusals,
  incompatible API versions and budget exhaustion. Anything that is not an
  :class:`InvenTreeMCPError` (including cancellation) propagates at once.

Every retry is bounded three ways:

* the attempt count (at most :attr:`RetryPolicy.max_attempts`, the initial attempt included);
* the shared request budget (no retry starts without a remaining request);
* the shared deadline (no retry starts if its wait would reach the deadline; the wait itself
  runs under the deadline).

Backoff is exponential and capped, with "equal jitter": half of the backoff is fixed and half
is random. Both the random source and the sleep function are injectable, so tests are
deterministic.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from inventree_mcp.budget import OperationBudget
from inventree_mcp.errors import ConfigurationError, InvenTreeMCPError, RateLimitedError

__all__ = ["RetryPolicy", "retry_delay", "with_retries"]

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 4.0
    #: Longest server-requested wait (HTTP 429 ``Retry-After``) that is honoured.
    max_retry_after: float = 20.0

    def __post_init__(self) -> None:
        if isinstance(self.max_attempts, bool) or not 1 <= self.max_attempts <= 5:
            raise ConfigurationError("max_attempts must be between 1 and 5")
        for value in (self.base_delay, self.max_delay, self.max_retry_after):
            if not (isinstance(value, int | float) and math.isfinite(value) and value >= 0):
                raise ConfigurationError("retry delays must be finite and not negative")
        if self.base_delay > self.max_delay:
            raise ConfigurationError("base_delay must not exceed max_delay")

    def backoff(self, retry_number: int, random_fraction: float) -> float:
        """Delay before retry ``retry_number`` (1 = first retry), with equal jitter."""
        capped = min(self.max_delay, self.base_delay * float(2 ** (retry_number - 1)))
        fraction = min(1.0, max(0.0, random_fraction))
        return capped / 2 + fraction * capped / 2


def retry_delay(
    error: InvenTreeMCPError, retry_number: int, policy: RetryPolicy, random_fraction: float
) -> float | None:
    """The wait before retrying ``error``, or ``None`` if it must not be retried."""
    if not error.retryable:
        return None
    if isinstance(error, RateLimitedError):
        # 429 is retried only on the server's own instruction, and only if it is short.
        if error.retry_after is None or error.retry_after > policy.max_retry_after:
            return None
        return error.retry_after
    return policy.backoff(retry_number, random_fraction)


async def with_retries[T](
    attempt: Callable[[], Awaitable[T]],
    *,
    budget: OperationBudget,
    policy: RetryPolicy,
    description: str,
    random_fraction: Callable[[], float] = random.random,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> T:
    """Run ``attempt`` with bounded retries. ``attempt`` must charge ``budget`` itself.

    ``description`` is a fixed endpoint template used only for logging; it must never
    contain query values or upstream text.
    """
    attempt_number = 1
    while True:
        try:
            return await attempt()
        except InvenTreeMCPError as exc:
            failure = exc
        delay = retry_delay(failure, attempt_number, policy, random_fraction())
        if delay is None or attempt_number >= policy.max_attempts:
            raise failure
        if budget.remaining_requests() < 1 or delay >= budget.remaining_time():
            logger.warning(
                "not retrying %s after %s: the operation budget does not allow another attempt",
                description,
                failure.category.value,
            )
            raise failure
        attempt_number += 1
        logger.warning(
            "retrying %s after %s (attempt %d of %d, waiting %.2f s)",
            description,
            failure.category.value,
            attempt_number,
            policy.max_attempts,
            delay,
        )
        await budget.sleep(delay, sleep=sleep)
