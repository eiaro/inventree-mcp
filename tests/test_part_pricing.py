"""Native part pricing tools against a network-free API 570 fixture."""

import json
from typing import Any

import httpx2
import pytest

from inventree_mcp.inventory.pricing import PartPricing

from .helpers import json_response
from .part_fixtures import PART_BY_PK, encode_exact, part_payload
from .test_sourcing import MakeSettings, SourcingAPI, apply, call, plan, refused

pytestmark = pytest.mark.anyio


class PricingAPI(SourcingAPI):
    def __init__(self, kind: str = "internal") -> None:
        super().__init__()
        self.base = f"/api/pricing/{kind}-price/"
        self.row: dict[str, Any] | None = None

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path == "/api/part/201/":
            part = part_payload(PART_BY_PK[201], path_detail=True)
            part["salable"] = True
            return json_response(encode_exact(part))
        if path == "/api/pricing/part/1/":
            result = dict.fromkeys(PartPricing.model_fields.keys() - {"part_id"})
            result.update(
                currency="EUR", scheduled_for_update=True, bom_cost_min=0, purchase_cost_max=7.125
            )
            return json_response(json.dumps(result).encode())
        if path == "/api/settings/global/CURRENCY_CODES/":
            return json_response(b'{"key":"CURRENCY_CODES","value":"EUR,USD"}')
        if not path.startswith(self.base):
            return super().handler(request)
        if request.method == "GET":
            if path == self.base:
                assert request.url.params["part"] == "201"
                rows = [self.row] if self.row else []
                page = {"count": len(rows), "results": rows, "next": None, "previous": None}
                return json_response(json.dumps(page).encode())
            if self.row is None:
                return json_response(b'{"detail":"Not found."}', 404)
            return json_response(json.dumps(self.row).encode())
        body = json.loads(request.content) if request.content else None
        self.writes.append((request.method, path, body))
        if request.method == "DELETE":
            self.row = None
            return httpx2.Response(204)
        assert isinstance(body, dict)
        if request.method == "POST":
            self.row = {"pk": 25, "part": body["part"]}
        assert self.row is not None
        for key, value in body.items():
            self.row[key] = (
                float(value) if key in {"price", "quantity"} and value is not None else value
            )
        return json_response(
            json.dumps(self.row).encode(), 201 if request.method == "POST" else 200
        )


async def test_native_cost_ranges(make_settings: MakeSettings) -> None:
    async with PricingAPI().session(make_settings) as client:
        result = await call(client, "get_part_pricing", {"part_id": 1})
    assert result["bom_cost_min"] == "0"
    assert result["bom_cost_max"] is None
    assert result["purchase_cost_max"] == "7.125"
    assert result["scheduled_for_update"] is True


def create(
    kind: str, amount: str, *, quantity: str = "10.125", currency: str = "EUR"
) -> dict[str, Any]:
    return {
        "action": f"{kind}_price_create",
        "fields": {"part": 201, "quantity": quantity, "price": amount, "price_currency": currency},
    }


@pytest.mark.parametrize("kind", ["internal", "sale"])
async def test_price_break_lifecycle(make_settings: MakeSettings, kind: str) -> None:
    api = PricingAPI(kind)
    async with api.session(make_settings) as client:
        created = await apply(client, await plan(client, [create(kind, "0.123456")]))
        listing = await call(client, "list_part_prices", {"part_id": 201, "kind": kind})
        updated = await apply(
            client,
            await plan(
                client,
                [
                    {
                        "action": f"{kind}_price_update",
                        "object_id": 25,
                        "changes": {"price": "0"},
                    }
                ],
            ),
        )
        zero = await call(client, "list_part_prices", {"part_id": 201, "kind": kind})
        deletion = await plan(client, [{"action": f"{kind}_price_delete", "object_id": 25}])
        assert deletion["requires_delete_approval"] is True
        declined = await client.call_tool(
            "apply_structure_plan",
            {
                "plan_id": deletion["plan_id"],
                "digest": deletion["digest"],
            },
        )
        assert declined.is_error
        assert [method for method, _, _ in api.writes] == ["POST", "PATCH"]
        deleted = await apply(client, deletion, confirm_deletions=True)
    for result in (created, updated, deleted):
        assert result["completed"] is True
        assert result["steps"][0]["verified"] is True
    assert listing["prices"] == [
        {
            "price_id": 25,
            "part_id": 201,
            "quantity": "10.125",
            "price": "0.123456",
            "price_currency": "EUR",
        }
    ]
    assert zero["prices"][0]["price"] == "0.0"
    assert api.writes[1][2] == {"price": "0", "price_currency": "EUR"}
    assert api.row is None


async def test_plan_rejects_ambiguous_and_invalid_inputs(make_settings: MakeSettings) -> None:
    api = PricingAPI()
    async with api.session(make_settings) as client:
        for item in (
            create("internal", "9999999999999.000001"),
            create("internal", "18000000000"),  # A neighboring micro-unit encodes identically.
            create("internal", "0.1234567"),
            create("internal", "1", quantity="0"),
            create("internal", "1", currency="GBP"),
        ):
            await refused(client, [item])
    assert not api.writes
