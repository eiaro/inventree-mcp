"""Bounded inventory requests with retries and API compatibility verification."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable, Mapping

from inventree_mcp.access import CompatibilityCheck
from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import (
    Endpoint,
    InvenTreeClient,
    JsonContainer,
    QueryValue,
)
from inventree_mcp.errors import InvalidInputError
from inventree_mcp.pagination import PagedResult, PaginationLimits, paginate
from inventree_mcp.retry import RetryPolicy, with_retries

__all__ = ["ProtectedOperations"]

type ProtectedRequest[T] = Callable[[OperationBudget], Awaitable[T]]


class ProtectedOperations:
    """Run bounded inventory requests against a verified API version."""

    def __init__(
        self,
        client: InvenTreeClient,
        compatibility: CompatibilityCheck,
        *,
        retry_policy: RetryPolicy | None = None,
        random_fraction: Callable[[], float] = random.random,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._client = client
        self._compatibility = compatibility
        self._policy = retry_policy or RetryPolicy()
        self._random = random_fraction
        self._sleep = sleep

    async def call[T](
        self, request: ProtectedRequest[T], *, budget: OperationBudget, description: str
    ) -> T:
        async def attempt() -> T:
            await self._compatibility.require_verified(budget=budget)
            return await request(budget)

        return await with_retries(
            attempt,
            budget=budget,
            policy=self._policy,
            description=description,
            random_fraction=self._random,
            sleep=self._sleep,
        )

    async def get_json(
        self,
        endpoint: Endpoint,
        params: Mapping[str, QueryValue] | None = None,
        *,
        budget: OperationBudget,
        object_id: int | None = None,
    ) -> JsonContainer:
        def request(charged: OperationBudget) -> Awaitable[JsonContainer]:
            return self._client.get_json(endpoint, params, budget=charged, object_id=object_id)

        return await self.call(request, budget=budget, description=endpoint.path)

    async def get_paginated(
        self,
        endpoint: Endpoint,
        params: Mapping[str, QueryValue] | None = None,
        *,
        budget: OperationBudget,
        ordering: str | None,
        limits: PaginationLimits | None = None,
        requested_limit: int | None = None,
        id_field: str = "pk",
        start_offset: int = 0,
    ) -> PagedResult:
        """Paginate a protected list endpoint.

        ``ordering`` must be a documented ordering of the endpoint that ends with a unique
        key (for example ``"pk"``, or ``"tree_id,lft"`` for categories). ``None`` declares
        that no such ordering exists; the result is then complete only if one page covered the
        whole collection. ``limit``, ``offset`` and ``ordering`` are set here and must not be
        passed in ``params``.
        """
        base = dict(params or {})
        if {"limit", "offset", "ordering"} & base.keys():
            raise InvalidInputError("limit, offset and ordering are set by the pagination engine")

        async def fetch(offset: int, limit: int) -> JsonContainer:
            query: dict[str, QueryValue] = {**base, "limit": limit, "offset": offset}
            if ordering is not None:
                query["ordering"] = ordering
            return await self.get_json(endpoint, query, budget=budget)

        return await paginate(
            fetch,
            budget=budget,
            ordering_guaranteed=ordering is not None,
            limits=limits,
            requested_limit=requested_limit,
            id_field=id_field,
            start_offset=start_offset,
        )
