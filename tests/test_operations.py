"""Compatibility, retries and budgets across paginated inventory requests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from inventree_mcp.access import CompatibilityCheck
from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import (
    Endpoint,
    EndpointSpec,
    InvenTreeClient,
)
from inventree_mcp.config import Settings
from inventree_mcp.errors import (
    AuthenticationError,
    IncompatibleVersionError,
    InvalidInputError,
    InvenTreeMCPError,
    PermissionDeniedError,
    SecurityPolicyError,
    UpstreamError,
)
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.pagination import IncompleteReason, PaginationLimits, paginate

from .helpers import RecordingTransport, json_response
from .inventree_fixtures import encode, info_payload

MakeSettings = Callable[..., Settings]
pytestmark = pytest.mark.anyio
PROTECTED = EndpointSpec("/api/synthetic-protected/")
LIMITS = PaginationLimits(page_size=10, max_pages=20, max_items=1000)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Diagnostics:
    """Mock InvenTree for the API version endpoint."""

    def __init__(self) -> None:
        self.api_version = 570
        self.info_statuses: list[int] = []  # consumed one per /api/ call; then 200
        self.info_delay = 0.0

    async def handler(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.raw_path == b"/api/":
            if self.info_delay:
                await asyncio.sleep(self.info_delay)
            status = self.info_statuses.pop(0) if self.info_statuses else 200
            return json_response(encode(info_payload(apiVersion=self.api_version)), status=status)
        raise AssertionError("unexpected diagnostic request")


class SyntheticList:
    """A protected list endpoint over ``ids``, with scripted events per call number."""

    def __init__(self, ids: list[int]) -> None:
        self.ids = ids
        self.calls = 0
        self.events: dict[int, Callable[[], None]] = {}

    async def request(self, budget: OperationBudget, offset: int, limit: int) -> Any:
        self.calls += 1
        event = self.events.get(self.calls)
        if event is not None:
            event()
        budget.consume_request()
        return {
            "count": len(self.ids),
            "next": "https://evil.example/next",
            "previous": None,
            "results": [{"pk": i} for i in self.ids[offset : offset + limit]],
        }


def failing(error: InvenTreeMCPError) -> Callable[[], None]:
    def event() -> None:
        raise error

    return event


class Setup:
    def __init__(self, make_settings: MakeSettings, ids: list[int]) -> None:
        self.diagnostics = Diagnostics()
        self.transport = RecordingTransport(self.diagnostics.handler)
        self.client = InvenTreeClient(make_settings(), transport=self.transport)
        self.clock = Clock()
        self.compatibility = CompatibilityCheck(self.client, clock=self.clock)
        self.slept: list[float] = []
        self.ops = ProtectedOperations(
            self.client, self.compatibility, random_fraction=lambda: 0.0, sleep=self.sleep
        )
        self.endpoint = SyntheticList(ids)

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)

    def diagnostic_requests(self) -> int:
        return len(self.transport.requests)

    async def paginate(self, budget: OperationBudget) -> Any:
        async def fetch(offset: int, limit: int) -> Any:
            async def request(charged: OperationBudget) -> Any:
                return await self.endpoint.request(charged, offset, limit)

            return await self.ops.call(request, budget=budget, description=PROTECTED.path)

        return await paginate(fetch, budget=budget, ordering_guaranteed=True, limits=LIMITS)


@pytest.fixture
def setup(make_settings: MakeSettings) -> Setup:
    return Setup(make_settings, list(range(1, 26)))


# --------------------------------------------------------------------- normal retrieval


async def test_all_pages_share_the_request_budget(setup: Setup) -> None:
    budget = OperationBudget()
    result = await setup.paginate(budget)
    assert result.complete
    assert result.returned == 25
    assert setup.endpoint.calls == 3
    # One compatibility probe + 3 pages, all on the same budget.
    assert setup.diagnostic_requests() == 1
    assert result.requests_consumed == 4 == budget.requests_consumed


async def test_lease_expiry_between_pages_is_revalidated_in_line(setup: Setup) -> None:
    original = setup.endpoint.request

    async def request(budget: OperationBudget, o: int, li: int) -> Any:
        payload = await original(budget, o, li)
        setup.clock.now += 40  # every page takes 40 s of the 60 s lease
        return payload

    setup.endpoint.request = request  # type: ignore[method-assign,assignment]
    budget = OperationBudget()
    result = await setup.paginate(budget)
    assert result.complete
    assert setup.diagnostic_requests() == 2  # validated again before page 3 (80 s > 60 s)
    assert result.requests_consumed == 1 + 3 + 1


async def test_failed_revalidation_ends_the_operation_without_partial_success(
    setup: Setup,
) -> None:
    original = setup.endpoint.request

    async def request(budget: OperationBudget, o: int, li: int) -> Any:
        payload = await original(budget, o, li)
        setup.clock.now += 61
        setup.diagnostics.api_version = 571
        return payload

    setup.endpoint.request = request  # type: ignore[method-assign,assignment]
    with pytest.raises(IncompatibleVersionError):
        await setup.paginate(OperationBudget())
    assert setup.endpoint.calls == 1


@pytest.mark.parametrize("error", [AuthenticationError("401"), PermissionDeniedError("403")])
async def test_auth_failure_after_partial_retrieval_is_a_failure(
    setup: Setup, error: InvenTreeMCPError
) -> None:
    setup.endpoint.events[3] = failing(error)
    with pytest.raises(type(error)):
        await setup.paginate(OperationBudget())
    assert setup.endpoint.calls == 3  # not retried


async def test_transient_request_failure_is_retried(
    setup: Setup,
) -> None:
    setup.endpoint.events[2] = failing(UpstreamError("busy", status_code=503, retryable=True))
    budget = OperationBudget()
    result = await setup.paginate(budget)
    assert result.complete
    assert setup.endpoint.calls == 4  # 3 pages + 1 retry
    assert setup.slept == [0.25]
    # The failed attempt raised before charging; 1 compatibility probe + 3 successful page requests.
    assert budget.requests_consumed == 4


async def test_retry_after_lease_expiry_revalidates_first(setup: Setup) -> None:
    def busy_and_late() -> None:
        setup.clock.now += 61
        raise UpstreamError("busy", status_code=503, retryable=True)

    setup.endpoint.events[2] = busy_and_late
    result = await setup.paginate(OperationBudget())
    assert result.complete
    assert setup.diagnostic_requests() == 2  # the retry rechecked compatibility


async def test_incompatible_version_is_never_retried(setup: Setup) -> None:
    setup.diagnostics.api_version = 571
    with pytest.raises(IncompatibleVersionError):
        await setup.paginate(OperationBudget())
    assert setup.endpoint.calls == 0
    assert setup.diagnostic_requests() == 1


async def test_cancellation_during_retrieval_propagates(setup: Setup) -> None:
    started = asyncio.Event()

    async def request(budget: OperationBudget, o: int, li: int) -> Any:
        started.set()
        await asyncio.sleep(3600)

    setup.endpoint.request = request  # type: ignore[method-assign,assignment]
    task = asyncio.ensure_future(setup.paginate(OperationBudget()))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# -------------------------------------------------------------- real client end to end


async def test_get_json_charges_compatibility_and_request_to_one_budget(setup: Setup) -> None:
    budget = OperationBudget()
    result = await setup.ops.get_json(Endpoint.API_ROOT, budget=budget)
    assert isinstance(result, dict)
    assert budget.requests_consumed == 2 == setup.diagnostic_requests()


async def test_get_json_refuses_an_unverified_api_version(setup: Setup) -> None:
    setup.diagnostics.api_version = 571
    with pytest.raises(IncompatibleVersionError):
        await setup.ops.get_json(Endpoint.API_ROOT, budget=OperationBudget())
    assert setup.diagnostic_requests() == 1  # the requested endpoint itself was never called


@pytest.mark.parametrize("key", ["limit", "offset", "ordering"])
async def test_get_paginated_controls_paging_parameters(setup: Setup, key: str) -> None:
    with pytest.raises(InvalidInputError):
        await setup.ops.get_paginated(
            Endpoint.API_ROOT, {key: 1}, budget=OperationBudget(), ordering="pk"
        )
    assert setup.diagnostic_requests() == 0


async def test_get_paginated_sends_explicit_limit_offset_and_ordering(setup: Setup) -> None:
    # API_ROOT accepts no query parameters, so the client refuses the paged request: this
    # proves the engine's parameters reach the client's allowlist check (no endpoint added).
    with pytest.raises(SecurityPolicyError, match="query parameter not permitted"):
        await setup.ops.get_paginated(Endpoint.API_ROOT, budget=OperationBudget(), ordering="pk")


# -------------------------------------------------------------- budget exhaustion


async def test_ordinary_request_cap_during_retrieval_is_a_partial_result(setup: Setup) -> None:
    budget = OperationBudget(
        max_requests=3
    )  # 1 compatibility request + 2 pages; no revalidation needed
    result = await setup.paginate(budget)
    assert result.incomplete_reasons == (IncompleteReason.REQUEST_CAP,)
    assert result.returned == 20
    assert not result.complete


async def test_ordinary_deadline_before_a_page_is_a_partial_result(setup: Setup) -> None:
    now = [0.0]
    budget = OperationBudget(timeout=10, clock=lambda: now[0])
    original = setup.endpoint.request

    async def request(b: OperationBudget, o: int, li: int) -> Any:
        payload = await original(b, o, li)
        now[0] += 6
        return payload

    setup.endpoint.request = request  # type: ignore[method-assign,assignment]
    result = await setup.paginate(budget)
    assert result.incomplete_reasons == (IncompleteReason.DEADLINE,)
    assert result.returned == 20


async def test_transient_discovery_failure_is_retried_by_the_single_retry_loop(
    setup: Setup,
) -> None:
    setup.diagnostics.info_statuses = [503]  # first /api/ call fails transiently
    budget = OperationBudget()
    result = await setup.paginate(budget)
    assert result.complete
    # 503 attempt (1 request) + successful validation (1) + 3 pages; one backoff wait.
    assert budget.requests_consumed == 5
    assert setup.slept == [0.25]


async def test_persistent_transient_discovery_failure_is_a_failure_not_partial(
    setup: Setup,
) -> None:
    setup.diagnostics.info_statuses = [503, 503, 503, 503]
    budget = OperationBudget()
    with pytest.raises(UpstreamError):
        await setup.paginate(budget)
    assert budget.requests_consumed == 3  # exactly 3 attempts: no nested retry multiplication
    assert setup.endpoint.calls == 0


async def test_transient_failure_after_a_valid_decision_restores_nothing(setup: Setup) -> None:
    await setup.compatibility.require_verified(budget=OperationBudget())
    setup.clock.now += 61  # lease expired
    setup.diagnostics.info_statuses = [503, 503, 503]
    with pytest.raises(UpstreamError):
        await setup.ops.get_json(Endpoint.API_ROOT, budget=OperationBudget())
