"""Supplier price break management, network-free.

An in-memory InvenTree serves supplier parts and their price breaks the way API 570 does:
quantities as JSON numbers, prices as JSON numbers or legacy nulls, one price break per
supplier part and quantity.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qs

import httpx2
import pytest

from .helpers import json_response
from .test_sourcing import MakeSettings, SourcingAPI, apply, call, plan, refused

pytestmark = pytest.mark.anyio

BASE = "/api/company/price-break/"


class PriceBreakAPI(SourcingAPI):
    def __init__(self) -> None:
        super().__init__()
        self.currency_codes: str | None = "EUR,USD,NOK"
        self.breaks: dict[int, dict[str, Any]] = {
            5: self._row(5, 20, "1", "0.25", "EUR"),
        }
        self.ignore_patch = False

    @staticmethod
    def _row(pk: int, part: int, quantity: str, price: str | None, currency: str) -> dict[str, Any]:
        return {
            "pk": pk,
            "part": part,
            "supplier": 1,
            "quantity": float(quantity),
            "price": None if price is None else float(price),
            "price_currency": currency,
            "updated": "2026-12-03T10:00:00Z",
        }

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path == "/api/settings/global/CURRENCY_CODES/":
            body = {"pk": 1, "key": "CURRENCY_CODES", "value": self.currency_codes}
            return json_response(json.dumps(body).encode())
        if not path.startswith(BASE):
            return super().handler(request)
        query = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        detail = re.fullmatch(rf"{BASE}(\d+)/", path)
        pk = int(detail.group(1)) if detail else None
        if request.method == "GET":
            if pk is not None:
                if pk not in self.breaks:
                    return json_response(b'{"detail": "Not found."}', 404)
                return json_response(json.dumps(self.breaks[pk]).encode())
            if "part" in query and int(query["part"]) not in self.sps:
                return json_response(b'{"part": ["Select a valid choice."]}', 400)
            rows = [r for r in self.breaks.values() if str(r["part"]) == query.get("part")]
            window = rows[int(query.get("offset", 0)) :][: int(query["limit"])]
            body = {"count": len(rows), "next": None, "previous": None, "results": window}
            return json_response(json.dumps(body).encode())
        body_in: Any = json.loads(request.content) if request.content else None
        self.writes.append((request.method, path, body_in))
        if request.method == "DELETE":
            assert pk is not None
            del self.breaks[pk]
            return httpx2.Response(204)
        if body_in.get("price", "") is None:
            return json_response(b'{"price": ["This field cannot be blank."]}', 400)
        if request.method == "POST":
            row = self._row(
                self.next_id,
                body_in["part"],
                body_in["quantity"],
                body_in["price"],
                body_in["price_currency"],
            )
            if any(
                r["part"] == row["part"] and r["quantity"] == row["quantity"]
                for r in self.breaks.values()
            ):
                return json_response(b'{"non_field_errors": ["must be unique"]}', 400)
            self.breaks[self.next_id] = row
            self.next_id += 1
            return json_response(json.dumps(row).encode(), 201)
        assert pk is not None
        if not self.ignore_patch:
            row = self.breaks[pk]
            if "quantity" in body_in:
                row["quantity"] = float(body_in["quantity"])
            if "price" in body_in:
                row["price"] = float(body_in["price"])
            if "price_currency" in body_in:
                row["price_currency"] = body_in["price_currency"]
        return json_response(json.dumps(self.breaks[pk]).encode(), 200)


def create(
    quantity: str, price: str | None, currency: str = "EUR", part: int = 20
) -> dict[str, Any]:
    return {
        "action": "supplier_price_break_create",
        "fields": {"part": part, "quantity": quantity, "price": price, "price_currency": currency},
    }


async def test_price_breaks_are_created_verified_and_listed(make_settings: MakeSettings) -> None:
    api = PriceBreakAPI()
    api.breaks[6] = api._row(6, 20, "1000.5", None, "USD")
    async with api.session(make_settings) as c:
        planned = await plan(c, [create("10", "0.123456"), create("100", "0")])
        assert api.writes == []
        result = await apply(c, planned)
        listed = await call(c, "list_supplier_price_breaks", {"supplier_part_id": 20})
    assert result["completed"] is True
    assert [(s["status"], s["verified"]) for s in result["steps"]] == [("created", True)] * 2
    assert api.writes[0] == (
        "POST",
        BASE,
        {"part": 20, "quantity": "10", "price": "0.123456", "price_currency": "EUR"},
    )
    rows = {(r["quantity"], r["price"], r["currency"]) for r in listed["price_breaks"]}
    assert rows == {
        ("1.0", "0.25", "EUR"),
        ("10.0", "0.123456", "EUR"),
        ("100.0", "0.0", "EUR"),  # a zero price stays distinct from a missing one
        ("1000.5", None, "USD"),
    }
    assert listed["retrieval"]["total_reported"] == 4
    assert {r["supplier_part_id"] for r in listed["price_breaks"]} == {20}


async def test_listing_an_unknown_supplier_part_is_not_found(make_settings: MakeSettings) -> None:
    api = PriceBreakAPI()
    async with api.session(make_settings) as c:
        result = await c.call_tool("list_supplier_price_breaks", {"supplier_part_id": 99})
    assert result.is_error is True
    assert "[not_found]" in str(result.content)


async def test_price_update_keeps_the_stored_currency(make_settings: MakeSettings) -> None:
    api = PriceBreakAPI()
    async with api.session(make_settings) as c:
        planned = await plan(
            c,
            [
                {
                    "action": "supplier_price_break_update",
                    "object_id": 5,
                    "changes": {"price": "0.2", "quantity": "2"},
                }
            ],
        )
        assert planned["steps"][0]["before"] == {
            "part": 20,
            "quantity": "1.0",
            "price": "0.25",
            "price_currency": "EUR",
        }
        result = await apply(c, planned)
    assert (result["steps"][0]["status"], result["steps"][0]["verified"]) == ("updated", True)
    assert api.writes == [
        ("PATCH", f"{BASE}5/", {"quantity": "2", "price": "0.2", "price_currency": "EUR"})
    ]


async def test_currency_only_update_omits_price(make_settings: MakeSettings) -> None:
    api = PriceBreakAPI()
    async with api.session(make_settings) as c:
        planned = await plan(
            c,
            [
                {
                    "action": "supplier_price_break_update",
                    "object_id": 5,
                    "changes": {"price_currency": "NOK"},
                }
            ],
        )
        result = await apply(c, planned)
    assert result["steps"][0]["verified"] is True
    assert api.writes == [("PATCH", f"{BASE}5/", {"price_currency": "NOK"})]
    assert api.breaks[5]["price"] == 0.25


@pytest.mark.parametrize(
    ("price", "message"),
    [
        (None, "validation error"),
        ("12345678901.123456", "cannot be verified"),
        ("18000000000", "cannot be verified"),
    ],
)
async def test_unwritable_prices_are_refused_on_create_and_update(
    make_settings: MakeSettings, price: str | None, message: str
) -> None:
    api = PriceBreakAPI()
    update = {
        "action": "supplier_price_break_update",
        "object_id": 5,
        "changes": {"price": price},
    }
    async with api.session(make_settings) as c:
        assert message in await refused(c, [create("10", price)])
        assert message in await refused(c, [update])
    assert api.writes == []


async def test_legacy_null_price_can_be_replaced(make_settings: MakeSettings) -> None:
    api = PriceBreakAPI()
    api.breaks[5]["price"] = None
    update = {"action": "supplier_price_break_update", "object_id": 5}
    async with api.session(make_settings) as c:
        assert "supply a price" in await refused(c, [{**update, "changes": {"quantity": "2"}}])
        planned = await plan(c, [{**update, "changes": {"price": "0"}}])
        result = await apply(c, planned)
    assert result["steps"][0]["verified"] is True
    assert api.breaks[5]["price"] == 0


@pytest.mark.parametrize(
    "fields",
    [
        {"quantity": "0"},
        {"quantity": "0.5"},
        {"quantity": "1.123456"},  # more decimal places than InvenTree stores
        {"quantity": "-1"},
        {"quantity": 10},
        {"price": "-1"},
        {"price": "1.1234567"},
        {"price": 1.5},
        {"price_currency": "eur"},
    ],
)
async def test_invalid_values_are_refused(
    make_settings: MakeSettings, fields: dict[str, Any]
) -> None:
    api = PriceBreakAPI()
    change = create("10", "1")
    change["fields"].update(fields)
    async with api.session(make_settings) as c:
        assert "validation error" in await refused(c, [change])
    assert api.writes == []


async def test_currency_and_duplicate_quantities_are_refused_during_planning(
    make_settings: MakeSettings,
) -> None:
    api = PriceBreakAPI()
    update_to_existing = {
        "action": "supplier_price_break_update",
        "object_id": 5,
        "changes": {"price_currency": "GBP"},
    }
    async with api.session(make_settings) as c:
        assert "supported currency codes" in await refused(c, [create("10", "1", "GBP")])
        assert "supported currency codes" in await refused(c, [update_to_existing])
        # 1.0 equals the existing threshold 1
        assert "already has a price break" in await refused(c, [create("1.0", "1")])
        assert "already has a price break" in await refused(
            c, [create("10", "1"), create("10.00", "2")]
        )
        assert "[not_found]" in await refused(c, [create("10", "1", part=99)])
        api.breaks[6] = api._row(6, 20, "50", "0.1", "EUR")
        assert "already has a price break" in await refused(
            c,
            [
                {
                    "action": "supplier_price_break_update",
                    "object_id": 6,
                    "changes": {"quantity": "1"},
                }
            ],
        )
        # its own threshold is not a duplicate
        same = await plan(
            c,
            [
                {
                    "action": "supplier_price_break_update",
                    "object_id": 5,
                    "changes": {"quantity": "1"},
                }
            ],
        )
        assert same["steps"][0]["before"]["quantity"] == "1.0"
        api.currency_codes = ""  # InvenTree falls back to its default codes
        assert (await plan(c, [create("10", "1", "GBP")]))["steps"]
    assert api.writes == []


async def test_native_duplicate_rejection_is_reported(make_settings: MakeSettings) -> None:
    api = PriceBreakAPI()
    async with api.session(make_settings) as c:
        planned = await plan(c, [create("10", "1")])
        api.breaks[7] = api._row(7, 20, "10", "0.5", "EUR")  # created elsewhere meanwhile
        result = await apply(c, planned)
    step = result["steps"][0]
    assert result["completed"] is False
    assert (step["status"], step["http_status"]) == ("rejected", 400)


async def test_mismatched_readback_is_not_verified(make_settings: MakeSettings) -> None:
    api = PriceBreakAPI()
    api.ignore_patch = True
    async with api.session(make_settings) as c:
        planned = await plan(
            c,
            [{"action": "supplier_price_break_update", "object_id": 5, "changes": {"price": "9"}}],
        )
        result = await apply(c, planned)
    assert (result["steps"][0]["status"], result["steps"][0]["verified"]) == ("updated", False)
    assert result["completed"] is False


async def test_all_price_breaks_can_be_deleted_with_confirmation(
    make_settings: MakeSettings,
) -> None:
    api = PriceBreakAPI()
    api.breaks[6] = api._row(6, 20, "50", None, "EUR")
    deletes = [
        {"action": "supplier_price_break_delete", "object_id": pk} for pk in sorted(api.breaks)
    ]
    async with api.session(make_settings) as c:
        planned = await plan(c, deletes)
        assert planned["requires_delete_approval"] is True
        assert "price break deletion is permanent" in planned["summary"]
        refusal = await c.call_tool(
            "apply_write_plan", {"plan_id": planned["plan_id"], "digest": planned["digest"]}
        )
        assert refusal.is_error is True
        assert api.writes == []
        result = await apply(c, planned, confirm_deletions=True)
        listed = await call(c, "list_supplier_price_breaks", {"supplier_part_id": 20})
    assert result["completed"] is True
    assert [(s["status"], s["verified"]) for s in result["steps"]] == [("deleted", True)] * 2
    assert api.writes == [("DELETE", f"{BASE}5/", None), ("DELETE", f"{BASE}6/", None)]
    assert listed["price_breaks"] == []
    assert listed["retrieval"]["complete"] is True
