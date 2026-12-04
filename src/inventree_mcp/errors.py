"""Typed error hierarchy shared by configuration, the HTTP client, the account gate and tools.

Every error carries a *safe* message: it never contains credentials, authentication headers,
query values or upstream response bodies. ``str(error)``, ``repr(error)`` and ``error.args``
expose only that safe message. Internal diagnostic context (for example the HTTP status or the
endpoint template) is available as attributes for logging and for the retry policy
(``retry.py``), and is never interpolated into the message.
"""

from __future__ import annotations

from enum import StrEnum

__all__ = [
    "AuthenticationError",
    "BudgetExhaustedError",
    "ConfigurationError",
    "ErrorCategory",
    "IncompatibleVersionError",
    "InvalidInputError",
    "InvenTreeConnectionError",
    "InvenTreeMCPError",
    "NotFoundError",
    "OperationDeadlineError",
    "PermissionDeniedError",
    "RateLimitedError",
    "RedirectNotAllowedError",
    "RequestBudgetExhaustedError",
    "RequestTimeoutError",
    "ResponseTooLargeError",
    "SecurityPolicyError",
    "SourcingRefusal",
    "TLSValidationError",
    "UnexpectedResponseError",
    "UpstreamError",
]


class ErrorCategory(StrEnum):
    """Stable, machine-readable error categories (also used as message prefixes later)."""

    CONFIGURATION = "configuration"
    CONNECTION = "connection"
    TLS_VALIDATION = "tls_validation"
    TIMEOUT = "timeout"
    AUTHENTICATION = "authentication"
    PERMISSION = "permission"
    NOT_FOUND = "not_found"
    INVALID_INPUT = "invalid_input"
    RATE_LIMITED = "rate_limited"
    UPSTREAM = "upstream"
    UNEXPECTED_RESPONSE = "unexpected_response"
    SECURITY_POLICY = "security_policy"
    INCOMPATIBLE_VERSION = "incompatible_version"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    BUDGET_EXHAUSTED = "budget_exhausted"
    INTERNAL_ERROR = "internal_error"


class SourcingRefusal(StrEnum):
    """Fixed, client-safe explanations for sourcing validation failures."""

    MANUFACTURER_ROLE = "select a company with is_manufacturer=true"
    SUPPLIER_ROLE = "select a company with is_supplier=true"
    PART_ASSOCIATION = "select a manufacturer part associated with the same base part"
    DUPLICATE_COMPANY = "a company with this name already exists; use its ID"
    DUPLICATE_MPN = (
        "this manufacturer already has the MPN; use its existing part or a different MPN"
    )
    DUPLICATE_SKU = "this supplier already has the SKU; use its existing part or a different SKU"
    CUSTOMER_ROLE = "company must be a customer; select a company with is_customer=true"
    CREATE_ROLE = "set at least one of is_customer, is_manufacturer or is_supplier to true"
    UPDATE_ROLE = "retain at least one of is_customer, is_manufacturer or is_supplier as true"
    DUPLICATE_PRICE_BREAK = (
        "this supplier part already has a price break at this quantity; update that price break"
    )
    CURRENCY = "the currency is not one of InvenTree's supported currency codes"


class InvenTreeMCPError(Exception):
    """Base class. ``retryable`` is metadata for the future retry policy."""

    category: ErrorCategory = ErrorCategory.UPSTREAM
    default_retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        endpoint: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.endpoint = endpoint
        self.retryable = self.default_retryable if retryable is None else retryable

    def __str__(self) -> str:
        return self.message

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.message!r})"


class ConfigurationError(InvenTreeMCPError):
    """Invalid or missing configuration. Never contains configuration *values*."""

    category = ErrorCategory.CONFIGURATION


class InvenTreeConnectionError(InvenTreeMCPError):
    """The server could not be reached, or the connection broke."""

    category = ErrorCategory.CONNECTION
    default_retryable = True


class TLSValidationError(InvenTreeMCPError):
    """The server's TLS certificate could not be validated. Permanent: never retried."""

    category = ErrorCategory.TLS_VALIDATION
    default_retryable = False


class RequestTimeoutError(InvenTreeMCPError):
    """Connect, read, write or connection-pool timeout."""

    category = ErrorCategory.TIMEOUT
    default_retryable = True


class AuthenticationError(InvenTreeMCPError):
    """HTTP 401: the token was rejected or has expired."""

    category = ErrorCategory.AUTHENTICATION


class PermissionDeniedError(InvenTreeMCPError):
    """HTTP 403: the service account lacks the required role."""

    category = ErrorCategory.PERMISSION


class NotFoundError(InvenTreeMCPError):
    """HTTP 404."""

    category = ErrorCategory.NOT_FOUND


class InvalidInputError(InvenTreeMCPError):
    """Invalid input, including HTTP 400 (upstream rejected the request parameters)."""

    category = ErrorCategory.INVALID_INPUT


class RateLimitedError(InvenTreeMCPError):
    """HTTP 429. ``retry_after`` holds the server's delay in seconds when it sent a valid one."""

    category = ErrorCategory.RATE_LIMITED
    default_retryable = True

    def __init__(
        self,
        message: str,
        *,
        retry_after: float | None = None,
        status_code: int | None = None,
        endpoint: str | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code, endpoint=endpoint)
        self.retry_after = retry_after


class UpstreamError(InvenTreeMCPError):
    """HTTP 5xx or any other unexpected status. Retryable only for 502, 503 and 504."""

    category = ErrorCategory.UPSTREAM


class UnexpectedResponseError(InvenTreeMCPError):
    """The response did not have the expected form (content type, encoding, JSON, length)."""

    category = ErrorCategory.UNEXPECTED_RESPONSE


class ResponseTooLargeError(UnexpectedResponseError):
    """The response body exceeded the configured maximum size."""


class SecurityPolicyError(InvenTreeMCPError):
    """A request was refused by a client-side security control (method, endpoint, origin)."""

    category = ErrorCategory.SECURITY_POLICY


class RedirectNotAllowedError(SecurityPolicyError):
    """The server answered with a redirect. Redirects are never followed."""


class IncompatibleVersionError(InvenTreeMCPError):
    """The upstream API version is not verified for inventory operations."""

    category = ErrorCategory.INCOMPATIBLE_VERSION

    def __init__(self, message: str, *, reasons: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.reasons = reasons


class BudgetExhaustedError(InvenTreeMCPError):
    """The operation's shared budget does not allow another step. Never retried."""

    category = ErrorCategory.BUDGET_EXHAUSTED


class OperationDeadlineError(BudgetExhaustedError):
    """The operation's absolute deadline was reached (or would be, during a wait)."""

    category = ErrorCategory.DEADLINE_EXCEEDED


class RequestBudgetExhaustedError(BudgetExhaustedError):
    """The operation's cap on upstream requests is used up."""
