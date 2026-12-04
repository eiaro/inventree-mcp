"""Path-template allowlist and the new protected endpoints."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from inventree_mcp.client import (
    MAX_OBJECT_ID,
    Endpoint,
    EndpointSpec,
    InvenTreeClient,
    check_destination,
)
from inventree_mcp.config import Settings
from inventree_mcp.errors import SecurityPolicyError

from .category_fixtures import MockInvenTree
from .conftest import SENTINEL_TOKEN
from .helpers import RecordingTransport

MakeSettings = Callable[..., Settings]
pytestmark = pytest.mark.anyio
NEW_ENDPOINTS = (
    Endpoint.CATEGORY_LIST,
    Endpoint.CATEGORY_DETAIL,
    Endpoint.CATEGORY_PARAMETER_LIST,
    Endpoint.PARAMETER_TEMPLATE_LIST,
)


def client_and_transport(make_settings: MakeSettings) -> tuple[InvenTreeClient, Any, Any]:
    mock = MockInvenTree()
    transport = RecordingTransport(mock.handler)
    return InvenTreeClient(make_settings(), transport=transport), transport, mock


# -------------------------------------------------------------------- template rules


def test_detail_endpoints_resolve_identifiers() -> None:
    assert [e for e in Endpoint if e.value.takes_id] == [
        Endpoint.CATEGORY_DETAIL,
        Endpoint.PART_DETAIL,
        Endpoint.PART_REQUIREMENTS,
        Endpoint.STOCK_DETAIL,
        Endpoint.LOCATION_DETAIL,
        Endpoint.PURCHASE_ORDER_DETAIL,
        Endpoint.PURCHASE_LINE_DETAIL,
        Endpoint.SALES_LINE_DETAIL,
        Endpoint.SALES_SHIPMENT_DETAIL,
        Endpoint.SALES_ALLOCATION_DETAIL,
        Endpoint.SALES_ORDER_DETAIL,
        Endpoint.CATEGORY_PARAMETER_DETAIL,
        Endpoint.SELECTION_LIST_DETAIL,
        Endpoint.PARAMETER_TEMPLATE_DETAIL,
        Endpoint.COMPANY_DETAIL,
        Endpoint.MANUFACTURER_PART_DETAIL,
        Endpoint.SUPPLIER_PRICE_BREAK_DETAIL,
        Endpoint.PART_PRICING,
        Endpoint.INTERNAL_PRICE_DETAIL,
        Endpoint.SALE_PRICE_DETAIL,
        Endpoint.SUPPLIER_PART_DETAIL,
        Endpoint.BOM_DETAIL,
        Endpoint.BOM_SUBSTITUTE_DETAIL,
        Endpoint.BUILD_DETAIL,
    ]


@pytest.mark.parametrize("object_id", [1, 42, MAX_OBJECT_ID])
def test_valid_identifiers_resolve(object_id: int) -> None:
    assert Endpoint.CATEGORY_DETAIL.resolve(object_id) == f"/api/part/category/{object_id}/"


@pytest.mark.parametrize(
    "object_id",
    [None, 0, -1, MAX_OBJECT_ID + 1, True, False, "5", "5/../../user", 5.0, math.inf, [5]],
)
def test_invalid_identifiers_are_refused(object_id: Any) -> None:
    with pytest.raises(SecurityPolicyError):
        Endpoint.CATEGORY_DETAIL.resolve(object_id)


def test_non_template_endpoints_take_no_identifier() -> None:
    with pytest.raises(SecurityPolicyError, match="takes no identifier"):
        Endpoint.CATEGORY_LIST.resolve(5)
    assert Endpoint.CATEGORY_LIST.resolve(None) == "/api/part/category/"


@pytest.mark.parametrize(
    "path",
    ["/api/x/{id}/{id}/", "/api/x/{pk}/", "/api/x/", "api/x/{id}/", "/api/x/{id}"],
)
def test_malformed_templates_cannot_be_declared(path: str) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - the message is not the contract
        EndpointSpec(path, takes_id=True)


def test_placeholder_without_takes_id_cannot_be_declared() -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        EndpointSpec("/api/x/{id}/")


# ----------------------------------------------------------------- destination check


@pytest.mark.parametrize(
    "path",
    [
        "/api/part/category/5/",
        "/api/part/category/05/",
        "/api/part/category/5",
        "/api/part/category/5/extra/",
        "/api/part/category/%35/",
        "/api/part/category/5/../../user/",
        "/api/part/category/%2e%2e/user/",
        "/api/part/category/-5/",
        "/api/part/category/0/",
        "/api/part/category/12345678901/",
    ],
)
def test_destination_check_enforces_the_exact_template_path(
    make_settings: MakeSettings, path: str
) -> None:
    settings = make_settings()
    url = httpx2.URL(f"{settings.base_url}{path}")
    expected = "/api/part/category/6/"  # whatever the client resolved
    with pytest.raises(SecurityPolicyError, match="allowlist"):
        check_destination(url, settings.origin, Endpoint.CATEGORY_DETAIL, expected)


def test_destination_check_accepts_the_resolved_path(make_settings: MakeSettings) -> None:
    settings = make_settings()
    url = httpx2.URL(f"{settings.base_url}/api/part/category/6/?path_detail=true")
    check_destination(url, settings.origin, Endpoint.CATEGORY_DETAIL, "/api/part/category/6/")


def test_template_path_cannot_pass_as_another_endpoint(make_settings: MakeSettings) -> None:
    settings = make_settings()
    url = httpx2.URL(f"{settings.base_url}/api/part/category/6/")
    with pytest.raises(SecurityPolicyError):
        check_destination(url, settings.origin, Endpoint.CATEGORY_LIST, "/api/part/category/6/")


async def test_foreign_destination_never_receives_the_token(make_settings: MakeSettings) -> None:
    client, transport, _ = client_and_transport(make_settings)
    async with client:
        request = client._http.build_request("GET", "https://evil.example/api/part/category/6/")
        with pytest.raises(SecurityPolicyError):
            await client._send(request, Endpoint.CATEGORY_DETAIL, "/api/part/category/6/")
    assert "authorization" not in request.headers
    assert transport.requests == []


# ---------------------------------------------------------------- permits and params


async def test_request_reaches_only_the_resolved_path(
    make_settings: MakeSettings,
) -> None:
    client, transport, _ = client_and_transport(make_settings)
    async with client:
        data = await client.get_json(Endpoint.CATEGORY_DETAIL, {"path_detail": True}, object_id=3)
    assert isinstance(data, dict)
    assert data["pk"] == 3
    last = transport.requests[-1]
    assert last.url.raw_path == b"/api/part/category/3/?path_detail=true"
    assert last.headers["authorization"] == f"Token {SENTINEL_TOKEN}"


@pytest.mark.parametrize(
    ("endpoint", "param"),
    [
        (Endpoint.CATEGORY_LIST, "export"),
        (Endpoint.CATEGORY_LIST, "starred"),
        (Endpoint.CATEGORY_DETAIL, "export"),
        (Endpoint.CATEGORY_PARAMETER_LIST, "export"),
        (Endpoint.PARAMETER_TEMPLATE_LIST, "exists_for_model"),
        (Endpoint.PARAMETER_TEMPLATE_LIST, "export"),
    ],
)
async def test_unapproved_query_parameters_are_refused(
    make_settings: MakeSettings, endpoint: Endpoint, param: str
) -> None:
    client, transport, _ = client_and_transport(make_settings)
    async with client:
        sent_before = len(transport.requests)
        object_id = 3 if endpoint.value.takes_id else None
        with pytest.raises(SecurityPolicyError, match="query parameter not permitted"):
            await client.get_json(endpoint, {param: "true"}, object_id=object_id)
    assert len(transport.requests) == sent_before
