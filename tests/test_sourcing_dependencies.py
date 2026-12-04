"""Read-only dependency reports, including failures and permission-filtered results."""

from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from mcp import Client
from mcp.client._memory import InMemoryTransport

from inventree_mcp.client import Endpoint, InvenTreeClient
from inventree_mcp.config import Settings
from inventree_mcp.errors import SecurityPolicyError
from inventree_mcp.server import create_server

from .helpers import RecordingTransport
from .inventree_fixtures import info_payload
from .test_stock_management import response

pytestmark = pytest.mark.anyio
MakeSettings = Callable[..., Settings]


def page(rows: list[dict[str, Any]], count: int | None = None) -> httpx2.Response:
    return response(
        {
            "count": len(rows) if count is None else count,
            "results": rows,
            "next": None,
            "previous": None,
        }
    )


class DependenciesAPI:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.hide_attachments = False
        self.denied_path: str | None = None
        self.instance_status = 200
        self.bad_supplier_id = False

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        path = request.url.path
        query = dict(request.url.params)
        self.calls.append((path, query))
        match path:
            case "/api/":
                return response(info_payload())
            case "/api/company/7/":
                return response({"pk": 7})
            case "/api/company/part/manufacturer/6/":
                return response({"pk": 6, "part": 13, "manufacturer": 7})
            case "/api/company/part/8/":
                return response({"pk": 8, "part": 13, "supplier": 7, "manufacturer_part": 6})
        if path == self.denied_path:
            return response({"detail": "private upstream detail"}, 403)
        match path:
            case "/api/company/part/manufacturer/":
                return page([{"pk": 6, "manufacturer": 7}])
            case "/api/company/part/":
                return page([{"pk": 8, "supplier": 7, "manufacturer_part": 6}])
            case "/api/order/po/":
                return page([{"pk": 31, "supplier": 7}])
            case "/api/order/po-line/":
                return page([{"pk": 32, "order": 31, "part": 9 if self.bad_supplier_id else 8}])
            case "/api/stock/":
                offset = int(query["offset"])
                limit = int(query["limit"])
                rows = [{"pk": 41, "supplier_part": 8}, {"pk": 42, "supplier_part": 8}]
                return page(rows[offset : offset + limit], len(rows))
            case "/api/company/price-break/":
                return page([{"pk": 52, "part": 8}])
            case "/api/company/address/":
                return page([{"pk": 54, "company": 7}])
            case "/api/company/contact/":
                return page([])
            case "/api/instance-info/":
                count = 0 if query["model_type"] == "company.company" else 1
                return response(
                    {
                        "attachment_count": count,
                        "note_count": 0,
                        "parameter_count": 3,
                    },
                    self.instance_status,
                )
            case "/api/attachment/":
                return page(
                    []
                    if self.hide_attachments
                    else [
                        {
                            "pk": 61,
                            "model_id": int(query["model_id"]),
                            "model_type": query["model_type"],
                            "link": "https://example.invalid/private",
                        }
                    ]
                )
        return response({}, 404)


async def test_supplier_part_reports_scoped_dependencies(make_settings: MakeSettings) -> None:
    api = DependenciesAPI()
    server = create_server(make_settings(), transport=RecordingTransport(api.handler))
    async with Client(InMemoryTransport(server)) as client:
        result = await client.call_tool(
            "get_sourcing_dependencies",
            {
                "kind": "supplier_part",
                "object_id": 8,
            },
        )
    data = result.structured_content
    assert data is not None, result.content
    assert data["references"] == {"part": 13, "supplier": 7, "manufacturer_part": 6}
    rows = data["relationships"]
    assert rows["purchase_orders"]["ids"] == [31]
    assert rows["purchase_lines"]["ids"] == [32]
    assert rows["stock_items"]["ids"] == [41, 42]
    assert rows["price_breaks"]["ids"] == [52]
    assert rows["attachments"]["ids"] == [61]
    assert rows["parameters"]["count"] == 3
    assert rows["notes"]["state"] == "unknown"
    assert "example.invalid" not in str(result.content)
    assert ("/api/order/po-line/", {"part": "8", "limit": "20", "offset": "0"}) in api.calls


@pytest.mark.parametrize(("kind", "pk"), [("company", 7), ("manufacturer_part", 6)])
async def test_company_and_manufacturer_report_followups(
    make_settings: MakeSettings,
    kind: str,
    pk: int,
) -> None:
    api = DependenciesAPI()
    server = create_server(make_settings(), transport=RecordingTransport(api.handler))
    async with Client(InMemoryTransport(server)) as client:
        result = await client.call_tool(
            "get_sourcing_dependencies", {"kind": kind, "object_id": pk}
        )
    data = result.structured_content
    assert data is not None, result.content
    assert data["relationships"]["supplier_parts"]["ids"] == [8]
    assert data["unqueried"]
    if kind == "company":
        assert data["relationships"]["manufacturer_parts"]["ids"] == [6]
        assert data["relationships"]["contacts"]["state"] == "absent"
        assert data["relationships"]["attachments"]["state"] == "absent"
        assert not any(path == "/api/attachment/" for path, _ in api.calls)
    else:
        assert data["references"]["manufacturer"] == 7
        assert "purchase_orders_and_lines" in data["unqueried"]


async def test_one_relationship_can_be_paged_and_retains_partial_state(
    make_settings: MakeSettings,
) -> None:
    api = DependenciesAPI()
    server = create_server(make_settings(), transport=RecordingTransport(api.handler))
    args = {"kind": "supplier_part", "object_id": 8, "relationship": "stock_items", "limit": 1}
    async with Client(InMemoryTransport(server)) as client:
        first = await client.call_tool("get_sourcing_dependencies", args)
        assert first.structured_content is not None, first.content
        group = first.structured_content["relationships"]["stock_items"]
        second = await client.call_tool(
            "get_sourcing_dependencies",
            {
                **args,
                "offset": group["retrieval"]["next_offset"],
            },
        )
    assert group["state"] == "partial"
    assert group["count"] == 2
    assert group["ids"] == [41]
    assert second.structured_content is not None, second.content
    assert second.structured_content["relationships"]["stock_items"]["ids"] == [42]
    assert {path for path, _ in api.calls} == {"/api/", "/api/company/part/8/", "/api/stock/"}


@pytest.mark.parametrize(("count_status", "expected_state"), [(200, "partial"), (403, "unknown")])
async def test_filtered_and_denied_dependencies_are_never_absent(
    make_settings: MakeSettings,
    count_status: int,
    expected_state: str,
) -> None:
    api = DependenciesAPI()
    api.hide_attachments = True
    api.denied_path = "/api/order/po/"
    api.instance_status = count_status
    server = create_server(make_settings(), transport=RecordingTransport(api.handler))
    async with Client(InMemoryTransport(server)) as client:
        result = await client.call_tool(
            "get_sourcing_dependencies",
            {
                "kind": "supplier_part",
                "object_id": 8,
            },
        )
    assert result.structured_content is not None, result.content
    groups = result.structured_content["relationships"]
    assert groups["purchase_orders"]["state"] == "inaccessible"
    assert groups["purchase_orders"]["count"] is None
    assert groups["attachments"]["state"] == expected_state
    assert "private upstream detail" not in str(result.content)


async def test_mismatched_dependency_row_is_unknown_without_leaking_rows(
    make_settings: MakeSettings,
) -> None:
    api = DependenciesAPI()
    api.bad_supplier_id = True
    server = create_server(make_settings(), transport=RecordingTransport(api.handler))
    async with Client(InMemoryTransport(server)) as client:
        result = await client.call_tool(
            "get_sourcing_dependencies",
            {
                "kind": "supplier_part",
                "object_id": 8,
                "relationship": "purchase_lines",
            },
        )
    assert result.structured_content is not None, result.content
    assert result.structured_content["relationships"]["purchase_lines"]["state"] == "unknown"
    assert result.structured_content["relationships"]["purchase_lines"]["ids"] == []


@pytest.mark.parametrize(
    "endpoint", [Endpoint.SOURCING_ATTACHMENTS, Endpoint.SOURCING_INSTANCE_INFO]
)
async def test_generic_dependency_routes_refuse_other_models(
    make_settings: MakeSettings,
    endpoint: Endpoint,
) -> None:
    api = DependenciesAPI()
    async with InvenTreeClient(
        make_settings(), transport=RecordingTransport(api.handler)
    ) as client:
        with pytest.raises(SecurityPolicyError, match="single sourcing object"):
            await client.get_json(endpoint, {"model_type": "part.part", "model_id": 13})
    assert api.calls == []
