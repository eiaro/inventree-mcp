"""Bounded, endpoint-allowlisted asynchronous InvenTree HTTP client (ADR-0003, ADR-0005).

Security controls implemented here, all enforced with explicit checks (never ``assert``):

* **Method restrictions.** The read path accepts only GET. Mutations require explicit opt-in
  and use a separate allowlist binding method, path and request model.
* **Endpoint allowlist.** Callers pass an enum member, never a path or URL.
  The final request URL is re-validated against the allowlist (exact raw path match) and
  the configured origin (scheme, host, effective port) *before* the token is attached.
* **No redirects, no pagination links.** Redirect responses raise
  :class:`RedirectNotAllowedError`. The client never requests a URL taken from a response.
* **No ambient HTTP environment.** ``trust_env=False`` and an explicitly constructed
  transport: proxy variables (``HTTP(S)_PROXY``, ``ALL_PROXY``, ``NO_PROXY``) and
  ``SSL_CERT_FILE``/``SSL_CERT_DIR`` are ignored. TLS verification uses the operating-system
  trust store, or the explicitly configured ``INVENTREE_CA_BUNDLE``.
* **No cookie channel.** Cookies set by the server are discarded; only the token
  authenticates.
* **Bounded responses.** The body is streamed and counted while reading (raw and decoded
  bytes) against a hard limit; oversized declared lengths are rejected before reading.
* **Precision.** JSON fractional numbers are parsed as :class:`decimal.Decimal`; ``NaN`` and
  ``Infinity`` are rejected.

* **Credential lifetime.** The ``Authorization`` header is removed from the request
  object as soon as the exchange ends, and transport errors are re-raised without
  ``__cause__``/``__context__``, so no exception or response keeps a credential-bearing
  request reachable.

Retries and pagination are deliberately not implemented.
"""

from __future__ import annotations

import email.utils
import json
import logging
import re
import ssl
import time
import zlib
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from types import TracebackType
from typing import Final, Literal, Self

import httpx2
from pydantic import BaseModel

from inventree_mcp import __version__
from inventree_mcp.budget import OperationBudget, resolve_budget
from inventree_mcp.config import Origin, Settings
from inventree_mcp.errors import (
    AuthenticationError,
    BudgetExhaustedError,
    ConfigurationError,
    InvalidInputError,
    InvenTreeConnectionError,
    InvenTreeMCPError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitedError,
    RedirectNotAllowedError,
    RequestTimeoutError,
    ResponseTooLargeError,
    SecurityPolicyError,
    TLSValidationError,
    UnexpectedResponseError,
    UpstreamError,
)
from inventree_mcp.write.endpoints import MutationEndpoint

__all__ = [
    "DEFAULT_MAX_RESPONSE_BYTES",
    "ID_PLACEHOLDER",
    "MAX_OBJECT_ID",
    "PARAMETER_FILTER_NAME",
    "PARAMETER_FILTER_OPERATORS",
    "Endpoint",
    "InvenTreeClient",
    "JsonContainer",
    "JsonValue",
    "MutationOutcome",
    "build_transport",
    "parse_json",
]

logger = logging.getLogger(__name__)

type JsonValue = dict[str, JsonValue] | list[JsonValue] | str | int | Decimal | bool | None
type JsonContainer = dict[str, JsonValue] | list[JsonValue]
type QueryValue = str | int | bool

DEFAULT_MAX_RESPONSE_BYTES: Final = 5 * 1024 * 1024  # 5 MiB
_CONNECT_AND_POOL_TIMEOUT_CAP: Final = 10.0
_MAX_RETRY_AFTER_SECONDS: Final = 24 * 60 * 60
_SUPPORTED_ENCODINGS: Final = {"gzip": 16 + zlib.MAX_WBITS, "deflate": zlib.MAX_WBITS}
_CHAIN_WALK_LIMIT: Final = 32


#: Names of the part list's native parametric filters (InvenTree ``filter_parametric_data``:
#: ``parameter_<template id>`` or ``parameter_<template id>_<operator>``).
PARAMETER_FILTER_OPERATORS: Final = ("gt", "gte", "lt", "lte", "ne", "icontains")
PARAMETER_FILTER_NAME: Final = re.compile(
    rf"parameter_[1-9][0-9]{{0,9}}(?:_(?:{'|'.join(PARAMETER_FILTER_OPERATORS)}))?"
)

#: Placeholder for the single positive integer identifier of a path template.
ID_PLACEHOLDER: Final = "{id}"
MAX_OBJECT_ID: Final = 2_147_483_647  # positive 32-bit range of InvenTree primary keys


@dataclass(frozen=True, slots=True)
class EndpointSpec:
    """One allowlisted endpoint.

    ``takes_id`` marks a path *template* with exactly one ``{id}`` placeholder. It
    is filled only with a validated positive ``int``; no other interpolation exists.
    """

    path: str
    allowed_params: frozenset[str] = frozenset()
    takes_id: bool = False
    #: An optional, fully anchored pattern for *additional* parameter names (the
    #: native ``parameter_<template id>[_<operator>]`` filters of the part list).
    param_name_pattern: re.Pattern[str] | None = None

    def __post_init__(self) -> None:
        placeholders = self.path.count(ID_PLACEHOLDER)
        if placeholders != (1 if self.takes_id else 0) or "{" in self.path.replace(
            ID_PLACEHOLDER, ""
        ):
            raise ValueError("an endpoint template must contain exactly one {id} if takes_id")
        if not (self.path.startswith("/api/") and self.path.endswith("/")):
            raise ValueError("an endpoint path must start with /api/ and end with /")


# Sources for every endpoint and query parameter: docs/inventree-categories-parameters.md
# (InvenTree 1.7.4 source and the API v570 OpenAPI schema). Every entry has an endpoint
# verification record.
class Endpoint(Enum):
    """The endpoint allowlist. Adding a member is a reviewed change (ADR-0005)."""

    API_ROOT = EndpointSpec("/api/")
    # Category and parameter discovery (all protected; GET only).
    CATEGORY_LIST = EndpointSpec(
        "/api/part/category/",
        frozenset({"limit", "offset", "ordering", "parent", "cascade", "search", "path_detail"}),
    )
    CATEGORY_DETAIL = EndpointSpec(
        "/api/part/category/{id}/", frozenset({"path_detail"}), takes_id=True
    )
    CATEGORY_PARAMETER_LIST = EndpointSpec(
        "/api/part/category/parameters/",
        frozenset({"limit", "offset", "category", "fetch_parent"}),
    )
    PARAMETER_TEMPLATE_LIST = EndpointSpec(
        "/api/parameter/template/",
        frozenset({"limit", "offset", "ordering", "search", "for_model", "enabled"}),
    )
    # Part and inventory discovery (all protected; GET only).
    PART_LIST = EndpointSpec(
        "/api/part/",
        frozenset(
            {
                "limit",
                "offset",
                "ordering",
                "search",
                "IPN",
                "category",
                "cascade",
                "active",
                "path_detail",
                "variant_of",
                "ancestor",
                "is_template",
            }
        ),
        param_name_pattern=PARAMETER_FILTER_NAME,
    )
    PART_DETAIL = EndpointSpec("/api/part/{id}/", frozenset({"path_detail"}), takes_id=True)
    PART_REQUIREMENTS = EndpointSpec("/api/part/{id}/requirements/", takes_id=True)
    PARAMETER_LIST = EndpointSpec(
        "/api/parameter/",
        frozenset({"limit", "offset", "ordering", "model_type", "model_id", "template"}),
    )
    STOCK_LIST = EndpointSpec(
        "/api/stock/",
        frozenset(
            {
                "limit",
                "offset",
                "part",
                "include_variants",
                "in_stock",
                "location_detail",
                "purchase_order",
                "sales_order",
                "supplier_part",
                "manufacturer_part",
                "company",
                "customer",
                "location",
                "cascade",
                "path_detail",
                "category",
                "search",
                "status",
                "parent",
                "build",
                "consumed_by",
            }
        ),
    )
    STOCK_DETAIL = EndpointSpec("/api/stock/{id}/", frozenset({"path_detail"}), takes_id=True)
    LOCATION_DETAIL = EndpointSpec(
        "/api/stock/location/{id}/", frozenset({"path_detail"}), takes_id=True
    )
    PURCHASE_ORDER_LIST = EndpointSpec(
        "/api/order/po/",
        frozenset(
            {"limit", "offset", "search", "supplier", "supplier_part", "status", "part", "ordering"}
        ),
    )
    PURCHASE_ORDER_DETAIL = EndpointSpec("/api/order/po/{id}/", takes_id=True)
    PURCHASE_EXTRA_LINE_LIST = EndpointSpec(
        "/api/order/po-extra-line/", frozenset({"limit", "offset", "order"})
    )
    PURCHASE_LINE_LIST = EndpointSpec(
        "/api/order/po-line/",
        frozenset({"limit", "offset", "order", "part", "base_part", "received"}),
    )
    PURCHASE_LINE_DETAIL = EndpointSpec("/api/order/po-line/{id}/", takes_id=True)
    SALES_LINE_LIST = EndpointSpec(
        "/api/order/so-line/", frozenset({"limit", "offset", "part", "order"})
    )
    SALES_LINE_DETAIL = EndpointSpec("/api/order/so-line/{id}/", takes_id=True)
    SALES_SHIPMENT_LIST = EndpointSpec(
        "/api/order/so/shipment/", frozenset({"limit", "offset", "order"})
    )
    SALES_SHIPMENT_DETAIL = EndpointSpec("/api/order/so/shipment/{id}/", takes_id=True)
    SALES_ALLOCATION_LIST = EndpointSpec(
        "/api/order/so-allocation/", frozenset({"limit", "offset", "order", "shipment", "line"})
    )
    SALES_ALLOCATION_DETAIL = EndpointSpec("/api/order/so-allocation/{id}/", takes_id=True)
    SALES_EXTRA_LINE_LIST = EndpointSpec(
        "/api/order/so-extra-line/", frozenset({"limit", "offset", "order"})
    )
    SALES_HISTORY = EndpointSpec(
        "/api/audit/",
        frozenset({"limit", "offset", "model_type", "model_id", "include_children", "ordering"}),
    )
    # Company deletion dependencies. order/api.py SalesOrderFilter and
    # ReturnOrderFilter (Meta.fields ['customer']) at 1.7.4.
    SALES_ORDER_LIST = EndpointSpec(
        "/api/order/so/", frozenset({"limit", "offset", "customer", "search", "status"})
    )
    SALES_ORDER_DETAIL = EndpointSpec("/api/order/so/{id}/", takes_id=True)
    RETURN_ORDER_LIST = EndpointSpec("/api/order/ro/", frozenset({"limit", "offset", "customer"}))
    # Live currency configuration. Fixed key; safe-method reads need no staff role.
    SALES_SHIPMENT_CHECK_SETTING = EndpointSpec(
        "/api/settings/global/SALESORDER_SHIPMENT_REQUIRES_CHECK/"
    )
    CURRENCY_CODES_SETTING = EndpointSpec("/api/settings/global/CURRENCY_CODES/")
    CURRENCY_EXCHANGE = EndpointSpec("/api/currency/exchange/")
    PURCHASE_HISTORY = EndpointSpec(
        "/api/audit/",
        frozenset({"limit", "offset", "model_type", "model_id", "include_children"}),
    )
    STOCK_HISTORY = EndpointSpec(
        "/api/audit/",
        frozenset({"limit", "offset", "model_type", "model_id", "include_children", "event_type"}),
    )
    LOCATION_LIST = EndpointSpec(
        "/api/stock/location/",
        frozenset({"limit", "offset", "ordering", "parent", "cascade", "search", "path_detail"}),
    )
    CATEGORY_PARAMETER_DETAIL = EndpointSpec("/api/part/category/parameters/{id}/", takes_id=True)
    SELECTION_LIST = EndpointSpec(
        "/api/selection/", frozenset({"limit", "offset", "ordering", "choices"})
    )
    SELECTION_LIST_DETAIL = EndpointSpec("/api/selection/{id}/", takes_id=True)
    # One template by id, so that an existing but unassigned template is
    # distinguishable from a nonexistent one. common/api.py ParameterTemplateDetail at 1.7.4:
    # IsStaffOrReadOnlyScope (same as the list), no export or output-options mixins, no
    # query parameters; 404 for an unknown id. Requested only when no assignment matched.
    PARAMETER_TEMPLATE_DETAIL = EndpointSpec("/api/parameter/template/{id}/", takes_id=True)
    # Companies, manufacturer parts and supplier parts (GET only here). Paths,
    # filters and orderings: InvenTree API v570 schema (company/api.py CompanyList,
    # ManufacturerPartList, SupplierPartList and their detail views). The detail views take
    # no query parameters here, so related objects are returned as identifiers only.
    COMPANY_LIST = EndpointSpec(
        "/api/company/",
        frozenset({"limit", "offset", "search", "active", "is_manufacturer", "is_supplier"}),
    )
    COMPANY_DETAIL = EndpointSpec("/api/company/{id}/", takes_id=True)
    MANUFACTURER_PART_LIST = EndpointSpec(
        "/api/company/part/manufacturer/",
        frozenset({"limit", "offset", "search", "part", "manufacturer", "MPN"}),
    )
    MANUFACTURER_PART_DETAIL = EndpointSpec("/api/company/part/manufacturer/{id}/", takes_id=True)
    SUPPLIER_PART_LIST = EndpointSpec(
        "/api/company/part/",
        frozenset(
            {
                "limit",
                "offset",
                "search",
                "part",
                "supplier",
                "manufacturer_part",
                "MPN",
                "SKU",
                "active",
            }
        ),
    )
    SOURCING_PRICE_BREAKS = EndpointSpec(
        "/api/company/price-break/",
        frozenset({"limit", "offset", "part", "supplier"}),
    )
    # Supplier price breaks: SupplierPriceBreakDetail (RetrieveUpdateDestroyAPI) at 1.7.4.
    SUPPLIER_PRICE_BREAK_DETAIL = EndpointSpec("/api/company/price-break/{id}/", takes_id=True)
    PART_PRICING = EndpointSpec("/api/pricing/part/{id}/", takes_id=True)
    INTERNAL_PRICE_LIST = EndpointSpec(
        "/api/pricing/internal-price/", frozenset({"limit", "offset", "part"})
    )
    SALE_PRICE_LIST = EndpointSpec(
        "/api/pricing/sale-price/", frozenset({"limit", "offset", "part"})
    )
    INTERNAL_PRICE_DETAIL = EndpointSpec("/api/pricing/internal-price/{id}/", takes_id=True)
    SALE_PRICE_DETAIL = EndpointSpec("/api/pricing/sale-price/{id}/", takes_id=True)
    SOURCING_CONTACTS = EndpointSpec(
        "/api/company/contact/",
        frozenset({"limit", "offset", "company"}),
    )
    SOURCING_ADDRESSES = EndpointSpec(
        "/api/company/address/",
        frozenset({"limit", "offset", "company"}),
    )
    SOURCING_ATTACHMENTS = EndpointSpec(
        "/api/attachment/",
        frozenset({"limit", "offset", "model_type", "model_id"}),
    )
    SOURCING_INSTANCE_INFO = EndpointSpec(
        "/api/instance-info/",
        frozenset({"model_type", "model_id"}),
    )
    SUPPLIER_PART_DETAIL = EndpointSpec("/api/company/part/{id}/", takes_id=True)
    # Bills of materials (GET only here). InvenTree API v570 schema: BomList
    # (filters `part` = assembly, `uses` = where-used, `sub_part_detail`, `part_detail`,
    # `substitutes`), BomDetail and the BomItemSubstitute list and detail views.
    BOM_LIST = EndpointSpec(
        "/api/bom/",
        frozenset(
            {"limit", "offset", "part", "uses", "part_detail", "sub_part_detail", "substitutes"}
        ),
    )
    BOM_DETAIL = EndpointSpec(
        "/api/bom/{id}/",
        frozenset({"part_detail", "sub_part_detail", "substitutes"}),
        takes_id=True,
    )
    BOM_SUBSTITUTE_LIST = EndpointSpec(
        "/api/bom/substitute/", frozenset({"limit", "offset", "bom_item", "part"})
    )
    BOM_SUBSTITUTE_DETAIL = EndpointSpec("/api/bom/substitute/{id}/", takes_id=True)

    # Build orders: BuildList, BuildDetail, BuildLineList and BuildItemList (InvenTree 1.7.4
    # build/api.py; API v570). The stock list additionally accepts `build` (outputs) and
    # `consumed_by` (consumed stock). No export parameter is allowed.
    BUILD_LIST = EndpointSpec(
        "/api/build/",
        frozenset(
            {
                "limit",
                "offset",
                "part",
                "status",
                "outstanding",
                "overdue",
                "parent",
                "search",
                "reference",
                "part_detail",
            }
        ),
    )
    BUILD_DETAIL = EndpointSpec("/api/build/{id}/", frozenset({"part_detail"}), takes_id=True)
    BUILD_LINE_LIST = EndpointSpec(
        "/api/build/line/",
        frozenset(
            {
                "limit",
                "offset",
                "build",
                "part_detail",
                "allocations",
                "bom_item",
                "order_outstanding",
            }
        ),
    )
    BUILD_ITEM_LIST = EndpointSpec(
        "/api/build/item/",
        frozenset({"limit", "offset", "build", "build_line", "part_detail"}),
    )

    @property
    def path(self) -> str:
        return self.value.path

    def resolve(self, object_id: int | None) -> str:
        """The concrete request path. Explicit checks that raise; never ``assert``."""
        spec = self.value
        if not spec.takes_id:
            if object_id is not None:
                raise SecurityPolicyError("this endpoint takes no identifier")
            return spec.path
        if type(object_id) is not int or not 1 <= object_id <= MAX_OBJECT_ID:
            # Exact type: bool is an int subclass and is refused; so are str and float.
            raise SecurityPolicyError("the endpoint identifier must be a positive integer")
        return spec.path.replace(ID_PLACEHOLDER, str(object_id))


_ALLOWED_PATHS: Final = frozenset(m.path for m in Endpoint if not m.value.takes_id)
_TEMPLATE_PATTERNS: Final = {
    m: re.compile(re.escape(m.path).replace(re.escape(ID_PLACEHOLDER), "[1-9][0-9]{0,9}"))
    for m in Endpoint
    if m.value.takes_id
}


OutcomeStatus = Literal[
    "created", "updated", "deleted", "rejected", "denied", "not_sent", "unknown"
]


@dataclass(frozen=True, slots=True)
class MutationOutcome:
    status: OutcomeStatus
    http_status: int | None = None
    body: dict[str, JsonValue] | None = None  # the created object (if the response could be parsed)
    rejected_fields: tuple[str, ...] = ()
    error_details: tuple[str, ...] = ()
    received_stock_ids: tuple[int, ...] | None = None


# Upstream error text can echo request values or secrets. Only exact, static messages
# with known meanings can influence the diagnostics returned to MCP callers.
_SAFE_MUTATION_DETAILS: Final = {
    "You do not have permission to perform this action.": "InvenTree denied this action.",
    "Authentication credentials were not provided.": "InvenTree received no credentials.",
    "Invalid token.": "InvenTree rejected the API token.",
    "Selection list is locked": "The selection list is locked.",
    "Not found.": "InvenTree could not find the target.",
}

_PURCHASE_LINE_VALIDATION_DETAILS: Final = {
    "part": "Check that the line still has a supplier part belonging to the order supplier.",
    "order": "Check that the line still belongs to an open purchase order.",
    "quantity": "Check quantity precision and ensure the quantity covers existing receipts.",
    "reference": "Check that the line reference meets InvenTree's validation rules.",
    "target_date": "Check that the target date is valid for the purchase line.",
    "destination": "Check that the destination is a valid stock location for the line.",
    "purchase_price": "Check that the unit price is non-negative with at most six decimals.",
    "purchase_price_currency": "Check that the currency is enabled in InvenTree's currency codes.",
    "non_field_errors": "Check the order and line constraints before planning the update again.",
}

_BUILD_ACTIONS: Final = frozenset(
    {
        MutationEndpoint.BUILD_ISSUE,
        MutationEndpoint.BUILD_HOLD,
        MutationEndpoint.BUILD_CANCEL,
        MutationEndpoint.BUILD_FINISH,
        MutationEndpoint.BUILD_ALLOCATE,
        MutationEndpoint.BUILD_UNALLOCATE,
        MutationEndpoint.BUILD_OUTPUT_COMPLETE,
    }
)

_STAFF_MUTATIONS: Final = frozenset(
    {
        MutationEndpoint.TEMPLATE_CREATE,
        MutationEndpoint.TEMPLATE_UPDATE,
        MutationEndpoint.TEMPLATE_DELETE,
        MutationEndpoint.SELECTION_LIST_CREATE,
        MutationEndpoint.SELECTION_LIST_UPDATE,
        MutationEndpoint.SELECTION_ENTRY_CREATE,
        MutationEndpoint.SELECTION_ENTRY_UPDATE,
        MutationEndpoint.SELECTION_ENTRY_DELETE,
    }
)


class InvenTreeClient:
    """Asynchronous, endpoint-allowlisted InvenTree API client. Usable without the MCP SDK.

    Construction performs no network I/O. Use as ``async with InvenTreeClient(settings) as c``
    or call :meth:`aclose`. ``transport`` lets tests inject ``httpx2.MockTransport``.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        if max_response_bytes <= 0:
            raise ConfigurationError("max_response_bytes must be positive")
        self._origin = settings.origin
        self._base_url = settings.base_url
        self._credential = settings.credential
        self._max_response_bytes = max_response_bytes
        self._closed = False

        self._write_enabled = settings.write_enabled
        timeout = settings.request_timeout
        cap = min(_CONNECT_AND_POOL_TIMEOUT_CAP, timeout)
        self._http = httpx2.AsyncClient(
            transport=build_transport(settings) if transport is None else transport,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx2.Timeout(connect=cap, read=timeout, write=timeout, pool=cap),
            limits=httpx2.Limits(max_connections=4, max_keepalive_connections=4),
            headers={
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "User-Agent": f"inventree-mcp/{__version__}",
            },
        )

    def __repr__(self) -> str:
        return f"InvenTreeClient(base_url={self._base_url!r})"

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            await self._http.aclose()

    @property
    def max_response_bytes(self) -> int:
        return self._max_response_bytes

    async def get_json(
        self,
        endpoint: Endpoint,
        params: Mapping[str, QueryValue] | None = None,
        *,
        budget: OperationBudget | None = None,
        object_id: int | None = None,
    ) -> JsonContainer:
        """GET an allowlisted endpoint and return its parsed JSON object or array.


        ``budget`` (default: the operation budget active in this task, if any) is charged one
        request *before* sending, and the whole exchange runs under its deadline.
        Each request is charged to the active operation budget.
        """
        if not isinstance(endpoint, Endpoint):
            raise SecurityPolicyError("requests must name an allowlisted endpoint")
        if self._closed:
            raise InvenTreeConnectionError("the InvenTree client is closed", retryable=False)
        path = endpoint.resolve(object_id)  # validated identifier; no other interpolation
        query = _validate_params(endpoint, params or {})
        if endpoint in (Endpoint.SOURCING_ATTACHMENTS, Endpoint.SOURCING_INSTANCE_INFO):
            model = query.get("model_type")
            target_id = (params or {}).get("model_id")
            models = ("company", "manufacturerpart", "supplierpart")
            if endpoint is Endpoint.SOURCING_INSTANCE_INFO:
                models = ("company.company", "company.manufacturerpart", "company.supplierpart")
            if (
                model not in models
                or type(target_id) is not int
                or not 1 <= target_id <= MAX_OBJECT_ID
            ):
                raise SecurityPolicyError("sourcing dependencies require a single sourcing object")
        audit_scopes = {
            Endpoint.STOCK_HISTORY: (
                "stock.stockitem",
                "stock history requires a single stock item scope",
            ),
            Endpoint.PURCHASE_HISTORY: (
                "order.purchaseorder",
                "purchase history requires a single order scope",
            ),
            Endpoint.SALES_HISTORY: (
                "order.salesorder",
                "sales history requires a single order scope",
            ),
        }
        if endpoint in audit_scopes:
            model, error_message = audit_scopes[endpoint]
            stock_id = (params or {}).get("model_id")
            if (
                query.get("model_type") != model
                or query.get("include_children") != "false"
                or type(stock_id) is not int
                or not 1 <= stock_id <= MAX_OBJECT_ID
            ):
                raise SecurityPolicyError(error_message)
        budget = resolve_budget(budget)  # no substitution of an unrelated budget
        request = self._http.build_request("GET", f"{self._base_url}{path}", params=query)
        started = time.monotonic()
        try:
            if budget is None:
                body = await self._send(request, endpoint, path)
            else:
                budget.consume_request()
                body = await budget.run(lambda: self._send(request, endpoint, path))
            result = parse_json(body, endpoint=endpoint.path)
        except InvenTreeMCPError as exc:
            logger.warning("GET %s failed: %s (%s)", endpoint.path, exc.category.value, exc.message)
            raise
        logger.debug(
            "GET %s -> 200 (%d bytes, %.0f ms)",
            endpoint.path,
            len(body),
            (time.monotonic() - started) * 1000,
        )
        return result

    async def mutate(
        self,
        endpoint: MutationEndpoint,
        body: BaseModel | None,
        *,
        budget: OperationBudget,
        object_id: int | None = None,
        list_id: int | None = None,
    ) -> MutationOutcome:
        """Send one allowlisted mutation exactly once and classify the outcome."""
        if not self._write_enabled:
            raise SecurityPolicyError("write mode is not enabled")
        if self._closed:
            raise InvenTreeConnectionError("the InvenTree client is closed", retryable=False)
        if not isinstance(endpoint, MutationEndpoint):
            raise SecurityPolicyError("mutations must name an allowlisted endpoint")
        spec = endpoint.value
        if (body is None) != (spec.body is None) or (
            body is not None and type(body) is not spec.body
        ):
            raise TypeError("request body does not match the endpoint's request model")
        path = spec.resolve(object_id, list_id)
        payload = (
            body.model_dump(mode="json", exclude_unset=spec.method != "DELETE")
            if body is not None
            else None
        )
        if endpoint is MutationEndpoint.PARAMETER_CREATE and body is not None:
            payload = body.model_dump(mode="json")
        if (
            list_id is not None
            and spec.method == "POST"
            and (payload is None or payload.get("list") != list_id)
        ):
            raise SecurityPolicyError("the selection list does not match the endpoint")
        request = self._http.build_request(
            spec.method, f"{self._base_url}{path}", json=payload or None
        )
        check_exact_destination(request.url, self._origin, path)
        active_budget = resolve_budget(budget)
        if active_budget is None:
            raise SecurityPolicyError("mutations require an operation budget")

        started = False
        status: int | None = None
        parsed: JsonValue = None

        async def send() -> None:
            nonlocal started, status, parsed
            started = True
            async with self._exchange(request) as response:
                status = response.status_code
                if status in (200, 201, 400, 401, 403, 404):
                    raw = await read_json_body(
                        response, min(self._max_response_bytes, 1024 * 1024), spec.path
                    )
                    parsed = parse_json(raw, endpoint=spec.path)

        try:
            active_budget.consume_request()
            await active_budget.run(send)
        except (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout):
            if status is None:
                return MutationOutcome("not_sent")
        except BudgetExhaustedError:
            if not started:
                return MutationOutcome("not_sent")
        except (httpx2.HTTPError, InvenTreeMCPError):
            pass  # Classify using any status already received.

        if status in (200, 201) and endpoint in (
            MutationEndpoint.SALES_ORDER_ALLOCATE,
            MutationEndpoint.SALES_ORDER_ISSUE,
            MutationEndpoint.SALES_ORDER_HOLD,
            MutationEndpoint.SALES_ORDER_CANCEL,
            MutationEndpoint.SALES_ORDER_COMPLETE,
            MutationEndpoint.SALES_SHIPMENT_SHIP,
        ):
            return MutationOutcome("updated", status, parsed if isinstance(parsed, dict) else None)
        if status in (200, 201) and endpoint in _BUILD_ACTIONS:
            # Native build actions: the outcome is a state change, never a created object. The
            # completion, cancellation and output completion may continue in InvenTree's
            # background worker (TaskDetail), so the caller must read the state back.
            return MutationOutcome("updated", status, parsed if isinstance(parsed, dict) else None)
        if status == 201 and endpoint is MutationEndpoint.BUILD_OUTPUT_CREATE:
            if isinstance(parsed, list):
                parsed = parsed[0] if len(parsed) == 1 else None
            return MutationOutcome("created", status, parsed if isinstance(parsed, dict) else None)
        if status == 201 and spec.method == "POST":
            if endpoint is MutationEndpoint.PURCHASE_ORDER_RECEIVE:
                ids = None
                if isinstance(parsed, list) and len(parsed) <= 10:
                    found = tuple(row.get("pk") for row in parsed if isinstance(row, dict))
                    if len(found) == len(parsed) and all(
                        type(pk) is int and 0 < pk <= MAX_OBJECT_ID for pk in found
                    ):
                        ids = tuple(pk for pk in found if type(pk) is int)
                        if len(ids) != len(set(ids)):
                            ids = None
                return MutationOutcome("updated", status, received_stock_ids=ids)
            if endpoint in (
                MutationEndpoint.PURCHASE_ORDER_ISSUE,
                MutationEndpoint.PURCHASE_ORDER_HOLD,
                MutationEndpoint.PURCHASE_ORDER_CANCEL,
                MutationEndpoint.PURCHASE_ORDER_COMPLETE,
                MutationEndpoint.STOCK_ADD,
                MutationEndpoint.STOCK_REMOVE,
                MutationEndpoint.STOCK_COUNT,
                MutationEndpoint.STOCK_TRANSFER,
                MutationEndpoint.STOCK_CHANGE_STATUS,
            ):
                return MutationOutcome("updated", status)
            if endpoint is MutationEndpoint.STOCK_ITEM_CREATE and isinstance(parsed, list):
                parsed = parsed[0] if len(parsed) == 1 else None
            return MutationOutcome("created", status, parsed if isinstance(parsed, dict) else None)
        if status == 200 and spec.method == "PATCH":
            return MutationOutcome("updated", status, parsed if isinstance(parsed, dict) else None)
        if status == 204 and spec.method == "DELETE":
            return MutationOutcome("deleted", status)
        detail = parsed.get("detail") if isinstance(parsed, dict) else None
        safe = _SAFE_MUTATION_DETAILS.get(detail) if isinstance(detail, str) else None
        details: tuple[str, ...] = (safe,) if safe else ()
        if status == 400:
            known_fields = (spec.body.model_fields.keys() if spec.body else set()) | {
                "non_field_errors"
            }
            fields = tuple(sorted(known_fields & parsed.keys())) if isinstance(parsed, dict) else ()
            if endpoint is MutationEndpoint.PURCHASE_LINE_UPDATE:
                details += tuple(
                    f"InvenTree rejected {field}. {_PURCHASE_LINE_VALIDATION_DETAILS[field]}"
                    for field in fields
                )
                if not details:
                    details = (
                        "InvenTree rejected the purchase line update without field details.",
                    )
            return MutationOutcome(
                "rejected", status, rejected_fields=fields, error_details=details
            )
        if status in (401, 403):
            if status == 403 and endpoint in _STAFF_MUTATIONS:
                details += ("This InvenTree endpoint requires a staff account for writes.",)
            return MutationOutcome("denied", status, error_details=details)
        if status == 404:
            return MutationOutcome("rejected", status, error_details=details)
        return MutationOutcome("unknown", status)

    # ------------------------------------------------------------------ internals

    def _authorise(
        self, request: httpx2.Request, endpoint: Endpoint, path: str | None = None
    ) -> None:
        """Final checks on the exact request before the exchange attaches the token."""
        if request.method != "GET":
            raise SecurityPolicyError("only GET requests are permitted")
        check_destination(request.url, self._origin, endpoint, path)

    async def _send(
        self, request: httpx2.Request, endpoint: Endpoint, path: str | None = None
    ) -> bytes:
        self._authorise(request, endpoint, path)
        result = await self._exchange_json(request, endpoint.path)
        if isinstance(result, InvenTreeMCPError):
            raise result
        return result

    async def _exchange_json(
        self, request: httpx2.Request, endpoint: str
    ) -> bytes | InvenTreeMCPError:
        try:
            async with self._exchange(request) as response:
                _check_status(response, endpoint)
                return await read_json_body(response, self._max_response_bytes, endpoint)
        except httpx2.HTTPError as exc:
            return map_transport_error(exc, endpoint)
        except InvenTreeMCPError as exc:
            # Discard the exchange traceback and its request/response references.
            exc.__traceback__ = None
            exc.__context__ = None
            exc.__cause__ = None
            return exc

    @asynccontextmanager
    async def _exchange(self, request: httpx2.Request) -> AsyncIterator[httpx2.Response]:
        """Stream a request already checked against the caller's endpoint policy."""
        request.headers.pop("Cookie", None)
        request.headers["Authorization"] = f"Token {self._credential.get_secret_value()}"
        try:
            response = await self._http.send(request, stream=True, follow_redirects=False)
            try:
                self._http.cookies.clear()
                yield response
            finally:
                await response.aclose()
        finally:
            # HTTP errors and responses can retain the request object.
            request.headers.pop("Authorization", None)


async def read_json_body(response: httpx2.Response, limit: int, endpoint: str) -> bytes:
    _check_content_type(response, endpoint)
    return await read_limited(response, limit, endpoint)


# ---------------------------------------------------------------------- validation helpers


def _param_allowed(spec: EndpointSpec, name: str) -> bool:
    if name in spec.allowed_params:
        return True
    pattern = spec.param_name_pattern
    return pattern is not None and pattern.fullmatch(name) is not None


def _validate_params(endpoint: Endpoint, params: Mapping[str, QueryValue]) -> dict[str, str]:
    query: dict[str, str] = {}
    for key, value in params.items():
        if not isinstance(key, str) or not _param_allowed(endpoint.value, key):
            raise SecurityPolicyError(f"query parameter not permitted for {endpoint.path}")
        if isinstance(value, bool):
            query[key] = "true" if value else "false"
        elif isinstance(value, int):
            query[key] = str(value)
        elif isinstance(value, str):
            if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
                raise InvalidInputError("query values must not contain control characters")
            query[key] = value
        else:
            raise InvalidInputError("query values must be str, int or bool")
    return query


def check_destination(
    url: httpx2.URL, origin: Origin, endpoint: Endpoint, path: str | None = None
) -> None:
    """Refuse any URL that is not ``<configured origin><allowlisted path>[?query]``.

    Origin equality: scheme and host compared exactly (both lower-case, IPv6 unbracketed), and
    *effective* port (explicit port or the scheme default). The raw (still percent-encoded)
    path must equal the expected path exactly, so encoded traversal cannot match. ``path``
    is the concrete path of a template endpoint; it must also match the template's strict
    pattern (a positive decimal integer in place of ``{id}``).
    """
    raw_path = check_exact_destination(url, origin, endpoint.path if path is None else path)
    if not _path_allowed(endpoint, raw_path):
        raise SecurityPolicyError("request path is not on the endpoint allowlist")


def check_exact_destination(url: httpx2.URL, origin: Origin, path: str) -> str:
    """Check the exact origin and raw path before credentials can be attached."""
    default_port = 443 if url.scheme == "https" else 80
    effective_port = url.port if url.port is not None else default_port
    if url.scheme != origin.scheme or url.host != origin.host or effective_port != origin.port:
        raise SecurityPolicyError("request destination is not the configured InvenTree origin")
    if url.userinfo or url.fragment:
        raise SecurityPolicyError("request URL must not contain credentials or a fragment")
    raw_path = url.raw_path.split(b"?", 1)[0].decode("ascii", errors="replace")
    if raw_path != path:
        raise SecurityPolicyError("request path is not on the endpoint allowlist")
    return raw_path


def _path_allowed(endpoint: Endpoint, raw_path: str) -> bool:
    pattern = _TEMPLATE_PATTERNS.get(endpoint)
    if pattern is None:
        return raw_path in _ALLOWED_PATHS and raw_path == endpoint.path
    return pattern.fullmatch(raw_path) is not None


def build_transport(settings: Settings) -> httpx2.AsyncHTTPTransport:
    """The production transport: TLS policy, no ambient environment, HTTP/1.1, no retries.

    Public so that a caller can wrap it, for example the request-capped live-verification
    script (``scripts/live_verification.py``), without re-implementing the TLS policy.
    """
    return httpx2.AsyncHTTPTransport(
        verify=_build_tls_verification(settings),
        trust_env=False,
        http1=True,
        http2=False,
        limits=httpx2.Limits(max_connections=4, max_keepalive_connections=4),
        retries=0,
    )


def _build_tls_verification(settings: Settings) -> ssl.SSLContext | bool:
    if not settings.verify_tls:
        # Config validation only permits this for loopback hosts.
        logger.warning("TLS certificate verification is DISABLED for %s", settings.base_url)
        return False
    if settings.ca_bundle is not None:
        try:
            return ssl.create_default_context(cafile=settings.ca_bundle)
        except (OSError, ssl.SSLError, ValueError):
            raise ConfigurationError("INVENTREE_CA_BUNDLE could not be loaded") from None
    # OS trust store (truststore on Windows/macOS; OpenSSL defaults on Linux), ignoring
    # SSL_CERT_FILE / SSL_CERT_DIR because trust_env=False.
    return httpx2.create_ssl_context(verify=True, trust_env=False)


# ---------------------------------------------------------------------- error mapping


def _exception_chain(exc: BaseException) -> Iterator[BaseException]:
    """Walk __cause__/__context__ and exception-group members (bounded, cycle-safe)."""
    seen: set[int] = set()
    stack = [exc]
    while stack and len(seen) < _CHAIN_WALK_LIMIT:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        if isinstance(current, BaseExceptionGroup):
            stack.extend(current.exceptions)
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                stack.append(linked)


def map_transport_error(exc: httpx2.HTTPError, endpoint: str) -> InvenTreeMCPError:
    """Map an httpx2 exception to a typed, credential-free error."""
    if isinstance(exc, httpx2.TimeoutException):
        return RequestTimeoutError("the request to InvenTree timed out", endpoint=endpoint)
    chain = list(_exception_chain(exc))
    if any(isinstance(e, ssl.SSLCertVerificationError) for e in chain):
        return TLSValidationError(
            "the InvenTree server's TLS certificate could not be validated", endpoint=endpoint
        )
    if any(isinstance(e, ssl.SSLError) for e in chain):
        return InvenTreeConnectionError(
            "the TLS handshake with InvenTree failed", endpoint=endpoint, retryable=False
        )
    if isinstance(exc, httpx2.RemoteProtocolError):
        return InvenTreeConnectionError(
            "the connection to InvenTree closed unexpectedly", endpoint=endpoint
        )
    if isinstance(exc, httpx2.NetworkError):
        return InvenTreeConnectionError("could not connect to InvenTree", endpoint=endpoint)
    return InvenTreeConnectionError(
        "the HTTP request to InvenTree failed", endpoint=endpoint, retryable=False
    )


def _check_status(response: httpx2.Response, endpoint: str) -> None:
    status = response.status_code
    if status == 200:
        return
    if 300 <= status < 400:
        raise RedirectNotAllowedError(
            f"InvenTree answered with a redirect (HTTP {status}); redirects are not followed. "
            "Check INVENTREE_BASE_URL (scheme, host, port)",
            status_code=status,
            endpoint=endpoint,
        )
    simple: dict[int, tuple[type[InvenTreeMCPError], str]] = {
        400: (InvalidInputError, "InvenTree rejected the request parameters (HTTP 400)"),
        401: (AuthenticationError, "InvenTree rejected the API token or it has expired (HTTP 401)"),
        403: (PermissionDeniedError, "the service account lacks permission (HTTP 403)"),
        404: (NotFoundError, "the requested InvenTree resource was not found (HTTP 404)"),
    }
    if status in simple:
        error_type, message = simple[status]
        raise error_type(message, status_code=status, endpoint=endpoint)
    if status == 429:
        raise RateLimitedError(
            "InvenTree rate limit reached (HTTP 429)",
            retry_after=parse_retry_after(response.headers.get("Retry-After")),
            status_code=status,
            endpoint=endpoint,
        )
    if status >= 500:
        raise UpstreamError(
            f"InvenTree server error (HTTP {status})",
            status_code=status,
            endpoint=endpoint,
            retryable=status in (502, 503, 504),
        )
    raise UpstreamError(
        f"unexpected HTTP status from InvenTree (HTTP {status})",
        status_code=status,
        endpoint=endpoint,
    )


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Parse ``Retry-After`` (delta-seconds or HTTP-date). Invalid or absurd values -> None."""
    if value is None:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        seconds = float(int(value))
    else:
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
        if when.tzinfo is None:
            return None
        seconds = max(0.0, (when - (now or datetime.now(UTC))).total_seconds())
    return seconds if seconds <= _MAX_RETRY_AFTER_SECONDS else None


def _check_content_type(response: httpx2.Response, endpoint: str) -> None:
    header = response.headers.get("Content-Type")
    if header is None:
        raise UnexpectedResponseError("InvenTree response has no content type", endpoint=endpoint)
    media_type, *parameters = (part.strip() for part in header.split(";"))
    if media_type.lower() != "application/json":
        raise UnexpectedResponseError(
            "InvenTree response is not JSON (unexpected content type)", endpoint=endpoint
        )
    for parameter in parameters:
        name, _, value = parameter.partition("=")
        if name.strip().lower() == "charset" and value.strip().strip('"').lower() not in (
            "utf-8",
            "utf8",
        ):
            raise UnexpectedResponseError(
                "InvenTree response uses an unsupported character encoding", endpoint=endpoint
            )


# ---------------------------------------------------------------------- bounded reading


async def read_limited(response: httpx2.Response, limit: int, endpoint: str) -> bytes:
    """Read the body while enforcing ``limit`` on both raw and decoded bytes.

    * A ``Content-Length`` above the limit is rejected before any body byte is read.
    * Raw bytes are counted as they arrive; reading stops as soon as the limit is passed.
    * ``gzip`` and ``deflate`` (zlib) bodies are decoded here, incrementally, with
      ``max_length`` so a decompression bomb never expands beyond ``limit + 1`` bytes.
      Other content codings are rejected. (The client asks for ``identity``.)
    * A body whose raw length differs from a declared ``Content-Length`` is rejected.
    """
    declared = _declared_length(response, endpoint)
    if declared is not None and declared > limit:
        raise ResponseTooLargeError(
            "InvenTree response exceeds the maximum allowed size", endpoint=endpoint
        )
    coding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if coding in ("", "identity"):
        decoder = None
    elif coding in _SUPPORTED_ENCODINGS:
        decoder = zlib.decompressobj(_SUPPORTED_ENCODINGS[coding])
    else:
        raise UnexpectedResponseError(
            "InvenTree response uses an unsupported content encoding", endpoint=endpoint
        )

    raw_total = 0
    body = bytearray()
    async for chunk in response.aiter_raw():
        raw_total += len(chunk)
        if raw_total > limit or (declared is not None and raw_total > declared):
            if declared is not None and raw_total > declared and raw_total <= limit:
                raise UnexpectedResponseError(
                    "InvenTree response length does not match Content-Length", endpoint=endpoint
                )
            raise ResponseTooLargeError(
                "InvenTree response exceeds the maximum allowed size", endpoint=endpoint
            )
        if decoder is None:
            body += chunk
        else:
            _decode_into(decoder, chunk, body, limit, endpoint)
    if declared is not None and raw_total != declared:
        raise UnexpectedResponseError(
            "InvenTree response length does not match Content-Length", endpoint=endpoint
        )
    if decoder is not None:
        try:
            tail = decoder.flush()
        except zlib.error:
            raise UnexpectedResponseError(
                "InvenTree response body could not be decompressed", endpoint=endpoint
            ) from None
        body += tail
        if len(body) > limit:
            raise ResponseTooLargeError(
                "InvenTree response exceeds the maximum allowed size", endpoint=endpoint
            )
        if not decoder.eof:
            raise UnexpectedResponseError(
                "InvenTree response body is truncated (incomplete compressed data)",
                endpoint=endpoint,
            )
    return bytes(body)


def _declared_length(response: httpx2.Response, endpoint: str) -> int | None:
    values = response.headers.get_list("Content-Length")
    if not values:
        return None
    distinct = {v.strip() for v in values}
    if len(distinct) != 1:
        raise UnexpectedResponseError("conflicting Content-Length headers", endpoint=endpoint)
    (value,) = distinct
    if not (value.isascii() and value.isdigit()):
        raise UnexpectedResponseError("invalid Content-Length header", endpoint=endpoint)
    return int(value)


def _decode_into(
    decoder: zlib._Decompress, data: bytes, body: bytearray, limit: int, endpoint: str
) -> None:
    pending = data
    while pending:
        if decoder.eof:
            raise UnexpectedResponseError(
                "InvenTree response has data after the end of the compressed body",
                endpoint=endpoint,
            )
        try:
            piece = decoder.decompress(pending, limit - len(body) + 1)
        except zlib.error:
            raise UnexpectedResponseError(
                "InvenTree response body could not be decompressed", endpoint=endpoint
            ) from None
        body += piece
        if len(body) > limit:
            raise ResponseTooLargeError(
                "InvenTree response exceeds the maximum allowed size (after decompression)",
                endpoint=endpoint,
            )
        pending = decoder.unconsumed_tail
    if decoder.eof and decoder.unused_data:
        raise UnexpectedResponseError(
            "InvenTree response has data after the end of the compressed body", endpoint=endpoint
        )


# ---------------------------------------------------------------------- JSON


class _JSONRejectedError(ValueError):
    pass


def _reject_constant(name: str) -> None:
    raise _JSONRejectedError(f"non-standard JSON value {name}")


def _reject_duplicates(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in result:
            raise _JSONRejectedError("duplicate object key")
        result[key] = value
    return result


def parse_json(body: bytes, *, endpoint: str | None = None) -> JsonContainer:
    """Parse a UTF-8 JSON object or array, keeping fractional numbers as ``Decimal``.

    Integers stay ``int`` (exact). ``NaN``/``Infinity``/``-Infinity``, duplicate keys, a BOM,
    invalid UTF-8, empty bodies and scalar top-level values are rejected.
    """
    if not body:
        raise UnexpectedResponseError("InvenTree response body is empty", endpoint=endpoint)
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise UnexpectedResponseError(
            "InvenTree response is not valid UTF-8", endpoint=endpoint
        ) from None
    if text.startswith("﻿"):
        raise UnexpectedResponseError(
            "InvenTree response starts with a byte-order mark", endpoint=endpoint
        )
    try:
        value = json.loads(
            text,
            parse_float=Decimal,
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicates,
        )
    except _JSONRejectedError as exc:
        raise UnexpectedResponseError(
            f"InvenTree response contains invalid JSON ({exc})", endpoint=endpoint
        ) from None
    except (ValueError, RecursionError):
        raise UnexpectedResponseError(
            "InvenTree response is not valid JSON", endpoint=endpoint
        ) from None
    if not isinstance(value, dict | list):
        raise UnexpectedResponseError(
            "InvenTree response is not a JSON object or array", endpoint=endpoint
        )
    return value
