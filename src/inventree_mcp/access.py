"""InvenTree API compatibility and server diagnostics."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from inventree_mcp.budget import OperationBudget, resolve_budget
from inventree_mcp.client import Endpoint, InvenTreeClient
from inventree_mcp.errors import (
    BudgetExhaustedError,
    ErrorCategory,
    IncompatibleVersionError,
    InvenTreeMCPError,
)
from inventree_mcp.models import FieldState, ServerInfo, parse_server_info

VERIFIED_API_VERSIONS: Final = frozenset({570})
MIN_SUPPORTED_API_VERSION: Final = min(VERIFIED_API_VERSIONS)
_NO_RESPONSE: Final = frozenset(
    {ErrorCategory.CONNECTION, ErrorCategory.TLS_VALIDATION, ErrorCategory.TIMEOUT}
)


class CompatibilityStatus(StrEnum):
    VERIFIED = "verified"
    NEWER_UNTESTED = "newer_untested"
    UNSUPPORTED_OLDER = "unsupported_older"
    UNKNOWN = "unknown"
    INVALID = "invalid"


@dataclass(frozen=True, slots=True)
class CompatibilityVerdict:
    status: CompatibilityStatus
    server_version: str | None
    api_version: int | None
    reasons: tuple[str, ...]  # why ordinary operations are blocked; empty when verified
    warnings: tuple[str, ...]
    #: True when ``/api/`` produced an HTTP response (even an error status).
    server_reachable: bool = True
    #: Category of the ``/api/`` failure, when there was one.
    server_error: ErrorCategory | None = None

    @property
    def verified(self) -> bool:
        return self.status is CompatibilityStatus.VERIFIED


def unknown_compatibility(
    reason: str, *, reachable: bool, error: ErrorCategory | None = None
) -> CompatibilityVerdict:
    return CompatibilityVerdict(
        CompatibilityStatus.UNKNOWN, None, None, (reason,), (), reachable, error
    )


def evaluate_compatibility(info: ServerInfo) -> CompatibilityVerdict:
    """ADR-0011. Only a verified API version permits ordinary operations.

    A newer, untested version remains diagnostics-only until its API is verified.
    """

    def verdict(status: CompatibilityStatus, reason: str) -> CompatibilityVerdict:
        return CompatibilityVerdict(status, server, api, (reason,), ())

    server = info.server_version
    api = info.api_version
    if not info.is_inventree:
        return verdict(CompatibilityStatus.INVALID, "the server did not identify as InvenTree")
    if info.api_version_state in {FieldState.MISSING, FieldState.NULL}:
        return verdict(CompatibilityStatus.UNKNOWN, "the server did not report an API version")
    if info.api_version_state is not FieldState.PRESENT or api is None:
        return verdict(CompatibilityStatus.INVALID, "the reported API version is not valid")
    if info.server_version_state is not FieldState.PRESENT:
        return verdict(
            CompatibilityStatus.INVALID, "the reported InvenTree version is missing or malformed"
        )
    if api < MIN_SUPPORTED_API_VERSION:
        return verdict(
            CompatibilityStatus.UNSUPPORTED_OLDER,
            f"API version {api} is older than the minimum supported version "
            f"{MIN_SUPPORTED_API_VERSION}",
        )
    if api in VERIFIED_API_VERSIONS:
        return CompatibilityVerdict(CompatibilityStatus.VERIFIED, server, api, (), ())
    return CompatibilityVerdict(
        CompatibilityStatus.NEWER_UNTESTED,
        server,
        api,
        (f"API version {api} has not been verified; only diagnostics are available",),
        (f"API version {api} is newer than the verified versions; behaviour may differ",),
    )


class ServerDiagnostics(BaseModel):
    """GET /api/ reachability and compatibility. InvenTree checks access per request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    server_reachable: bool
    server_version: str | None
    api_version: int | None
    minimum_supported_api_version: int
    verified_api_versions: tuple[int, ...]
    compatibility_status: CompatibilityStatus
    ordinary_operations_allowed: bool = Field(
        description="The API version is verified. InvenTree authorises individual requests."
    )
    warnings: tuple[str, ...]
    blocking_reasons: tuple[str, ...]

    @classmethod
    def from_verdict(cls, verdict: CompatibilityVerdict) -> ServerDiagnostics:
        return cls(
            server_reachable=verdict.server_reachable,
            server_version=verdict.server_version,
            api_version=verdict.api_version,
            minimum_supported_api_version=MIN_SUPPORTED_API_VERSION,
            verified_api_versions=tuple(sorted(VERIFIED_API_VERSIONS)),
            compatibility_status=verdict.status,
            ordinary_operations_allowed=verdict.verified,
            warnings=verdict.warnings,
            blocking_reasons=verdict.reasons,
        )


class CompatibilityCheck:
    """Short-lived verification of the upstream API version, independent of account roles."""

    def __init__(
        self, client: InvenTreeClient, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._client = client
        self._clock = clock
        self._verified_until = 0.0
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def _locked(self, budget: OperationBudget) -> AsyncIterator[None]:
        resolve_budget(budget)
        await budget.run(self._lock.acquire)
        try:
            yield
        finally:
            self._lock.release()

    async def require_verified(self, *, budget: OperationBudget) -> None:
        resolve_budget(budget)
        if self._clock() < self._verified_until:
            return
        async with self._locked(budget):
            if self._clock() < self._verified_until:
                return
            verdict = await self._probe(budget)
            if not verdict.verified:
                raise IncompatibleVersionError(
                    "the InvenTree API version has not been verified", reasons=verdict.reasons
                )

    async def validate(self, *, budget: OperationBudget) -> CompatibilityVerdict:
        async with self._locked(budget):
            try:
                return await self._probe(budget)
            except InvenTreeMCPError as exc:
                if isinstance(exc, BudgetExhaustedError) or exc.retryable:
                    raise
                return unknown_compatibility(
                    f"server information could not be retrieved ({exc.category.value})",
                    reachable=exc.category not in _NO_RESPONSE,
                    error=exc.category,
                )

    async def _probe(self, budget: OperationBudget) -> CompatibilityVerdict:
        self._verified_until = 0.0
        started = self._clock()
        verdict = evaluate_compatibility(
            parse_server_info(await self._client.get_json(Endpoint.API_ROOT, budget=budget))
        )
        if verdict.verified:
            self._verified_until = started + 60
        return verdict
