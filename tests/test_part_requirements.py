"""Native requirements through the local MCP tool and protected GET client."""

import httpx2
import pytest

from .helpers import json_response
from .test_sourcing import MakeSettings, SourcingAPI, call

pytestmark = pytest.mark.anyio

REQUIREMENTS = b"""{
    "total_stock": 42.0000000000000123,
    "unallocated_stock": 31.50,
    "can_build": 12,
    "ordering": 3.25,
    "building": 2,
    "scheduled_to_build": 4,
    "required_for_build_orders": 5.125,
    "allocated_to_build_orders": 1.00,
    "required_for_sales_orders": 0.0,
    "allocated_to_sales_orders": 0
}"""


class RequirementsAPI(SourcingAPI):
    def __init__(self) -> None:
        super().__init__()
        self.requests: list[tuple[str, str]] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/":
            return super().handler(request)
        self.requests.append((request.method, str(request.url.raw_path, "ascii")))
        if request.url.path == "/api/part/201/requirements/":
            return json_response(REQUIREMENTS)
        if request.url.path == "/api/part/202/requirements/":
            return json_response(b'{"required_for_build_orders": 0, "unallocated_stock": null}')
        if request.url.path == "/api/part/203/requirements/":
            return json_response(b'{"ordering": true}')
        return json_response(b'{"detail":"Not found."}', 404)


async def test_native_requirements_are_returned_as_decimal_strings(
    make_settings: MakeSettings,
) -> None:
    api = RequirementsAPI()
    async with api.session(make_settings) as client:
        result = await call(client, "get_part_requirements", {"part_id": 201})
    assert result == {
        "part_id": 201,
        "complete": True,
        "total_stock": "42.0000000000000123",
        "unallocated_stock": "31.50",
        "can_build": "12",
        "ordering": "3.25",
        "building": "2",
        "scheduled_to_build": "4",
        "required_for_build_orders": "5.125",
        "allocated_to_build_orders": "1.00",
        "required_for_sales_orders": "0.0",
        "allocated_to_sales_orders": "0",
    }
    assert api.requests == [("GET", "/api/part/201/requirements/")]


async def test_missing_requirements_are_distinct_from_zero(make_settings: MakeSettings) -> None:
    async with RequirementsAPI().session(make_settings) as client:
        result = await call(client, "get_part_requirements", {"part_id": 202})
    assert result["complete"] is False
    assert result["required_for_build_orders"] == "0"
    assert result["unallocated_stock"] is None
    assert result["required_for_sales_orders"] is None


@pytest.mark.parametrize(("part_id", "code"), [(999, "not_found"), (203, "unexpected_response")])
async def test_unknown_part_and_malformed_quantity_are_tool_errors(
    make_settings: MakeSettings, part_id: int, code: str
) -> None:
    async with RequirementsAPI().session(make_settings) as client:
        result = await client.call_tool("get_part_requirements", {"part_id": part_id})
    assert result.is_error is True
    assert f"[{code}]" in str(result.content)
