"""Purchase reads and approved mutations exercised through mock MCP sessions."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import httpx2
import pytest

from inventree_mcp.errors import UnexpectedResponseError
from inventree_mcp.inventory.decimals import format_decimal
from inventree_mcp.inventory.purchasing import parse_line

from .test_stock_management import StockAPI, response
from .test_structure_management import MakeSettings, binding, plan

pytestmark = pytest.mark.anyio


class PurchaseAPI(StockAPI):
    def __init__(self, *, part_id: int = 201) -> None:
        super().__init__()
        self.part_id = part_id
        self.order: dict[str, Any] = {
            "pk": 30,
            "status": 20,
            "status_custom_key": None,
            "reference": "PO-30",
            "supplier": 7,
            "description": "",
            "supplier_reference": "",
            "destination": 2,
            "target_date": None,
        }
        self.lines: dict[int, dict[str, Any]] = {
            31: {
                "pk": 31,
                "order": 30,
                "part": 8,
                "internal_part": self.part_id,
                "reference": "",
                "quantity": 10,
                "received": 0,
                "destination": None,
                "target_date": None,
            },
        }
        self.pack = "2.0000000000"
        self.no_history = False
        self.reject_line_update = False
        self.currency_codes: str | None = "USD,EUR"

    @staticmethod
    def priced(line: dict[str, Any]) -> dict[str, Any]:
        """InvenTree 1.7.4 money fields: rounded to six places and rendered as JSON numbers.

        ``total_line_price`` returns nothing for a falsy price, so a zero price has a null total.
        """
        price = line.get("purchase_price")
        if price is None:
            return {**line, "total_price": None} if "purchase_price" in line else line
        unit = Decimal(price).quantize(Decimal("0.000001"))
        total = unit * Decimal(str(line["quantity"])) if unit else None
        return {
            **line,
            "purchase_price": float(unit),
            "total_price": None if total is None else float(total),
        }

    def priced_order(self) -> dict[str, Any]:
        totals = [
            Decimal(str(row["total_price"]))
            for row in map(self.priced, self.lines.values())
            if row.get("total_price") is not None
        ]
        if not totals:
            return self.order
        return {**self.order, "total_price": float(sum(totals, Decimal(0)))}

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if request.method == "GET":
            if path == "/api/company/7/":
                return response({"pk": 7, "is_supplier": True})
            if path in ("/api/company/part/8/", "/api/company/part/9/"):
                pk = int(path.strip("/").split("/")[-1])
                return response(
                    {
                        "pk": pk,
                        "supplier": 7 if pk == 8 else 6,
                        "part": self.part_id,
                        "pack_quantity_native": self.pack,
                    }
                )
            if path == "/api/settings/global/CURRENCY_CODES/":
                self.queries.append((path, {}))
                return response({"pk": 5, "key": "CURRENCY_CODES", "value": self.currency_codes})
            if path == "/api/currency/exchange/":
                return response(
                    {
                        "base_currency": "USD",
                        "exchange_rates": {"USD": 1.0, "EUR": 0.92},
                        "updated": "2026-12-02T06:00:00Z",
                    }
                )
            if path == "/api/order/po/30/":
                return response(self.priced_order())
            if path.startswith("/api/order/po-line/") and path != "/api/order/po-line/":
                line = self.lines.get(int(path.strip("/").split("/")[-1]))
                return response(self.priced(line), 200) if line is not None else response({}, 404)
            if path in ("/api/order/po/", "/api/order/po-line/", "/api/audit/"):
                query = dict(request.url.params)
                self.queries.append((path, query))
                if path == "/api/order/po-line/" and query.get("order") not in (None, "30"):
                    # Native ModelChoiceFilter: an unknown order is a 400, not an empty list.
                    return response({"order": ["Select a valid choice."]}, 400)
                if path == "/api/order/po/":
                    rows = [self.priced_order()]
                elif path == "/api/audit/" and (self.no_history or query.get("model_id") != "30"):
                    rows = []
                elif path == "/api/audit/":
                    rows = [
                        {
                            "pk": 9,
                            "model_type": "order.purchaseorder",
                            "object_pk": "30",
                            "timestamp": "2026-11-30T12:00:00Z",
                            "action_label": "Update",
                            "event_label": "Purchase order placed",
                            "notes": "",
                        }
                    ]
                else:
                    rows = [
                        self.priced(line)
                        for line in self.lines.values()
                        if "received" not in query or line["received"] < line["quantity"]
                    ]
                return response(
                    {"count": len(rows), "results": rows, "next": None, "previous": None}
                )
            return super().handler(request)
        if not path.startswith("/api/order/"):
            return super().handler(request)
        body = json.loads(request.content) if request.content else {}
        self.writes.append((request.method, path, body))
        if self.timeout:
            raise httpx2.ReadTimeout("synthetic uncertain receipt")
        if path == "/api/order/po/":
            self.order.update(body)
            self.order["status"] = 10
            return response({"pk": 30}, 201)
        if path == "/api/order/po/30/":
            self.order.update(body)
            return response({"pk": 30})
        if path == "/api/order/po/30/receive/":
            item = body["items"][0]
            amount = Decimal(item["quantity"])
            line = self.lines[item["line_item"]]
            line["received"] = float(Decimal(str(line["received"])) + amount)
            if all(row["received"] >= row["quantity"] for row in self.lines.values()):
                self.order["status"] = 30
            pk = 100 + len(self.writes)
            self.items[pk] = {
                **self.row(pk),
                "part": self.part_id,
                "quantity": float(amount * Decimal(self.pack)),
                "location": body["location"],
                "purchase_order": 30,
                "supplier_part": 8,
            }
            return response([{"pk": pk}], 201)
        if path.startswith("/api/order/po/30/"):
            slug = path.strip("/").split("/")[-1]
            self.order["status"] = {"issue": 20, "hold": 25, "cancel": 40, "complete": 30}[slug]
            return response({}, 201)
        if path == "/api/order/po-line/":
            self.lines[32] = {
                **self.lines[31],
                **body,
                "pk": 32,
                "quantity": float(body["quantity"]),
            }
            return response({"pk": 32}, 201)
        pk = int(path.strip("/").split("/")[-1])
        if request.method == "DELETE":
            del self.lines[pk]
            return httpx2.Response(204)
        # InvenTree 1.7.4 checks the supplied relationships even on PATCH.
        for field in ("part", "order"):
            if body.get(field) != self.lines[pk][field]:
                return response({field: ["Required purchase line relationship."]}, 400)
        if self.reject_line_update:
            return response(
                {"reference": ["private upstream value"], "private-field": ["secret"]}, 400
            )
        if "quantity" in body:
            body = {**body, "quantity": float(body["quantity"])}
        self.lines[pk].update(body)
        return response({"pk": pk})


@pytest.mark.parametrize(
    ("status", "scenario", "expected_status", "verified"),
    [
        (10, "deleted", "deleted", True),
        (20, "deleted", "deleted", True),
        (25, "deleted", "deleted", True),
        (30, "partial_preview", "deleted", True),
        (40, "deleted", "deleted", True),
        (30, "denied", "denied", None),
        (20, "still_present", "deleted", False),
        (20, "receipt_changed", "conflict", None),
    ],
)
async def test_purchase_order_delete(
    make_settings: MakeSettings,
    status: int,
    scenario: str,
    expected_status: str,
    verified: bool | None,
) -> None:
    class DeleteAPI(PurchaseAPI):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            path = request.url.path
            query = dict(request.url.params)
            if path == "/api/order/po/30/":
                if request.method == "DELETE":
                    self.writes.append(("DELETE", path, request.content))
                    if scenario == "denied":
                        return response({}, 403)
                    if scenario != "still_present":
                        self.order.clear()
                    return httpx2.Response(204)
                if not self.order:
                    return response({}, 404)
            if path in ("/api/order/po-extra-line/", "/api/stock/"):
                key = "order" if path == "/api/order/po-extra-line/" else "purchase_order"
                assert query == {key: "30", "limit": "25", "offset": "0"}
                if scenario == "partial_preview" and key == "order":
                    return response({}, 403)
                partial = scenario == "partial_preview" and key == "purchase_order"
                count = 26 if partial else 1
                rows = [{"pk": 100 + i, key: 30} for i in range(min(count, 25))]
                return response(
                    {
                        "count": count,
                        "results": rows,
                        "next": "/?offset=25" if partial else None,
                        "previous": None,
                    }
                )
            return super().handler(request)

    api = DeleteAPI()
    api.order["status"] = status
    api.lines[31]["received"] = 2.5
    partial = scenario == "partial_preview"
    async with api.session(make_settings) as client:
        planned = await plan(client, [{"action": "purchase_order_delete", "object_id": 30}])
        before = planned["steps"][0]["before"]
        assert before["status"] == status
        assert before["lines_ids"] == "31"
        assert before["lines_complete"] is True
        assert before["received_by_line"] == "31:2.5"
        assert before["extra_lines_ids"] == (None if partial else "100")
        assert before["extra_lines_complete"] is not partial
        assert before["stock_ids"] == (
            ",".join(str(pk) for pk in range(100, 125)) if partial else "100"
        )
        assert before["stock_complete"] is not partial
        assert "clears the purchase order reference" in planned["summary"]
        assert ("lookup was incomplete" in planned["summary"]) is partial
        assert "attachments, parameters and audit history" in planned["summary"]
        assert planned["requires_delete_approval"] is True
        refused = await client.call_tool("apply_write_plan", binding(planned))
        assert refused.is_error
        assert api.writes == []
        if scenario == "receipt_changed":
            api.lines[31]["received"] = 3
        applied = await client.call_tool(
            "apply_write_plan", {**binding(planned), "confirm_deletions": True}
        )
    step = applied.structured_content["steps"][0]
    assert (step["status"], step["verified"]) == (expected_status, verified)
    assert applied.structured_content["completed"] is (verified is True)
    assert api.writes == (
        [] if scenario == "receipt_changed" else [("DELETE", "/api/order/po/30/", b"")]
    )


async def test_purchase_reads_use_native_filters(make_settings: MakeSettings) -> None:
    api = PurchaseAPI()
    async with api.session(make_settings) as client:
        orders = await client.call_tool(
            "list_purchase_orders",
            {
                "supplier_id": 7,
                "status_code": 20,
                "part_id": 201,
                "search": "PO-30",
            },
        )
        detail = await client.call_tool("get_purchase_order", {"order_id": 30})
        lines = await client.call_tool(
            "list_purchase_order_lines", {"order_id": 30, "part_id": 201}
        )
        history = await client.call_tool("list_purchase_order_history", {"order_id": 30})
    assert orders.structured_content["orders"] == [detail.structured_content]
    assert lines.structured_content["lines"][0]["outstanding"] == "10"
    assert history.structured_content["entries"][0]["event"] == "Purchase order placed"
    assert api.queries[0][1] == {
        "supplier": "7",
        "status": "20",
        "part": "201",
        "search": "PO-30",
        "limit": "50",
        "offset": "0",
        "ordering": "reference",
    }
    assert api.queries[-1][1]["model_type"] == "order.purchaseorder"


async def test_purchase_header_and_lines_use_shared_plan(make_settings: MakeSettings) -> None:
    api = PurchaseAPI()
    async with api.session(make_settings) as client:
        created = await plan(
            client, [{"action": "purchase_order_create", "fields": {"supplier": 7}}]
        )
        result = await client.call_tool("apply_write_plan", binding(created))
        assert result.structured_content["completed"]
        changes = await plan(
            client,
            [
                {
                    "action": "purchase_order_update",
                    "object_id": 30,
                    "changes": {"description": "Order"},
                },
                {
                    "action": "purchase_line_create",
                    "fields": {"order": 30, "part": 8, "quantity": "2"},
                },
            ],
        )
        batch = await client.call_tool("apply_write_plan", binding(changes))
        assert batch.structured_content["completed"]
        edit = await plan(
            client,
            [
                {"action": "purchase_line_update", "object_id": 32, "changes": {"quantity": "3.5"}},
            ],
        )
        edited = await client.call_tool("apply_write_plan", binding(edit))
        assert edited.structured_content["completed"]
        assert edited.structured_content["steps"][0]["purchase"]["ordered"] == "3.5"
        deletion = await plan(client, [{"action": "purchase_line_delete", "object_id": 32}])
        refused = await client.call_tool("apply_write_plan", binding(deletion))
        assert refused.is_error
        deleted = await client.call_tool(
            "apply_write_plan",
            {**binding(deletion), "confirm_deletions": True},
        )
    assert deleted.structured_content["completed"]
    assert api.writes[2][2]["merge_items"] is False
    assert api.writes[2][2]["auto_pricing"] is False
    assert api.writes[3][2] == {"order": 30, "part": 8, "quantity": "3.5"}
    assert 32 not in api.lines


@pytest.mark.parametrize("rejected", [False, True])
async def test_purchase_line_reference_patch(make_settings: MakeSettings, rejected: bool) -> None:
    api = PurchaseAPI()
    api.reject_line_update = rejected
    async with api.session(make_settings) as client:
        edit = await plan(
            client,
            [
                {
                    "action": "purchase_line_update",
                    "object_id": 31,
                    "changes": {"reference": "Supplier line 4"},
                },
            ],
        )
        applied = await client.call_tool("apply_write_plan", binding(edit))

    assert api.writes == [
        (
            "PATCH",
            "/api/order/po-line/31/",
            {"order": 30, "part": 8, "reference": "Supplier line 4"},
        )
    ]
    assert applied.structured_content["completed"] is not rejected
    step = applied.structured_content["steps"][0]
    if rejected:
        assert step["status"] == "rejected"
        assert step["rejected_fields"] == ["reference"]
        assert step["error_details"] == [
            "InvenTree rejected reference. "
            "Check that the line reference meets InvenTree's validation rules."
        ]
        assert api.lines[31]["reference"] == ""
    else:
        assert step["verified"]
        assert step["purchase"]["reference"] == "Supplier line 4"
        assert step["purchase"]["ordered"] == "10"


async def test_purchase_line_pricing_create_update_and_clear(
    make_settings: MakeSettings,
) -> None:
    api = PurchaseAPI()
    api.order["order_currency"] = "EUR"
    async with api.session(make_settings) as client:
        created = await plan(
            client,
            [
                {
                    "action": "purchase_line_create",
                    "fields": {
                        "order": 30,
                        "part": 8,
                        "quantity": "2",
                        "purchase_price": "12.50",
                        "purchase_price_currency": "EUR",
                    },
                }
            ],
        )
        applied = await client.call_tool("apply_write_plan", binding(created))
        assert applied.structured_content["completed"], applied.content
        step = applied.structured_content["steps"][0]
        assert step["verified"]
        assert step["purchase"]["unit_price"] == "12.5"
        assert step["purchase"]["currency"] == "EUR"
        assert step["purchase"]["line_total"] == "25.0"
        assert step["purchase"]["order_total"] == "25.0"
        assert step["purchase"]["order_currency"] == "EUR"

        results = {}
        for price in ("13.75", "0", None):
            edit = await plan(
                client,
                [
                    {
                        "action": "purchase_line_update",
                        "object_id": 32,
                        "changes": {"purchase_price": price},
                    }
                ],
            )
            edited = await client.call_tool("apply_write_plan", binding(edit))
            assert edited.structured_content["steps"][0]["verified"], edited.content
            lines = await client.call_tool("list_purchase_order_lines", {"order_id": 30})
            results[price] = lines.structured_content["lines"][1]

    assert api.writes[0][2]["purchase_price"] == "12.50"
    assert api.writes[0][2]["purchase_price_currency"] == "EUR"
    assert api.writes[0][2]["auto_pricing"] is False
    assert api.writes[1][2] == {"order": 30, "part": 8, "purchase_price": "13.75"}
    assert api.writes[3][2] == {"order": 30, "part": 8, "purchase_price": None}
    assert results["13.75"]["unit_price"] == "13.75"
    assert results["13.75"]["currency"] == "EUR"  # a price-only update keeps the currency
    assert results["13.75"]["total_price"] == "27.5"
    # A zero price stays distinct from an unpriced line by its unit price. InvenTree 1.7.4
    # reports no line total for a zero price; the null total is passed through unchanged.
    assert (results["0"]["unit_price"], results["0"]["total_price"]) == ("0.0", None)
    assert (results[None]["unit_price"], results[None]["total_price"]) == (None, None)


async def test_price_only_update_that_changes_currency_is_not_verified(
    make_settings: MakeSettings,
) -> None:
    api = PurchaseAPI()
    api.lines[31].update(purchase_price="2", purchase_price_currency="EUR")
    original = api.handler

    def default_currency(request: httpx2.Request) -> httpx2.Response:
        result = original(request)
        if request.method == "PATCH":
            api.lines[31]["purchase_price_currency"] = "USD"
        return result

    api.handler = default_currency  # type: ignore[method-assign]
    async with api.session(make_settings) as client:
        edit = await plan(
            client,
            [
                {
                    "action": "purchase_line_update",
                    "object_id": 31,
                    "changes": {"purchase_price": "3"},
                }
            ],
        )
        applied = await client.call_tool("apply_write_plan", binding(edit))
    step = applied.structured_content["steps"][0]
    assert step["status"] == "updated"
    assert step["verified"] is False


@pytest.mark.parametrize("action", ["purchase_line_create", "purchase_line_update"])
@pytest.mark.parametrize("code", ["XXZ", "SEK"])
async def test_unsupported_currency_is_refused_before_mutation(
    make_settings: MakeSettings, action: str, code: str
) -> None:
    api = PurchaseAPI()
    change: dict[str, Any] = (
        {
            "action": action,
            "fields": {
                "order": 30,
                "part": 8,
                "quantity": "1",
                "purchase_price": "12.50",
                "purchase_price_currency": code,
            },
        }
        if action == "purchase_line_create"
        else {
            "action": action,
            "object_id": 31,
            "changes": {"purchase_price": "12.50", "purchase_price_currency": code},
        }
    )
    async with api.session(make_settings) as client:
        result = await client.call_tool("plan_structure_changes", {"changes": [change]})
    assert result.is_error
    assert "supported currency codes" in str(result.content[0].text)  # type: ignore[union-attr]
    assert ("/api/settings/global/CURRENCY_CODES/", {}) in api.queries
    assert not api.writes


async def test_currency_removed_after_planning_is_refused_at_apply(
    make_settings: MakeSettings,
) -> None:
    api = PurchaseAPI()
    async with api.session(make_settings) as client:
        edit = await plan(
            client,
            [
                {
                    "action": "purchase_line_update",
                    "object_id": 31,
                    "changes": {"purchase_price": "1", "purchase_price_currency": "EUR"},
                }
            ],
        )
        api.currency_codes = "USD"
        applied = await client.call_tool("apply_write_plan", binding(edit))
    assert applied.is_error or applied.structured_content["completed"] is False
    assert not api.writes


@pytest.mark.parametrize(
    ("setting", "codes"),
    [
        (" eur, USD ,EUR", ["EUR", "USD"]),
        ("", ["AUD", "CAD", "CNY", "EUR", "GBP", "JPY", "NZD", "USD"]),
        (None, ["AUD", "CAD", "CNY", "EUR", "GBP", "JPY", "NZD", "USD"]),
    ],
)
async def test_currencies_separate_supported_codes_from_exchange_rates(
    make_settings: MakeSettings, setting: str | None, codes: list[str]
) -> None:
    api = PurchaseAPI()
    api.currency_codes = setting
    async with api.session(make_settings) as client:
        result = await client.call_tool("get_currencies", {})
    assert result.is_error is False, result.content
    assert result.structured_content == {
        "supported_codes": codes,
        "base_currency": "USD",
        "exchange_rates": {"USD": "1.0", "EUR": "0.92"},
        "rates_updated": "2026-12-02T06:00:00Z",
    }


async def test_purchase_prices_and_totals_read_from_inventree(
    make_settings: MakeSettings,
) -> None:
    api = PurchaseAPI()
    api.lines[31].update(purchase_price="1.333333", purchase_price_currency="USD")
    api.lines[40] = {
        **api.lines[31],
        "pk": 40,
        "quantity": 3,
        "purchase_price": None,
        "purchase_price_currency": "",
    }
    async with api.session(make_settings) as client:
        order = await client.call_tool("get_purchase_order", {"order_id": 30})
        lines = await client.call_tool("list_purchase_order_lines", {"order_id": 30})
    priced, unpriced = lines.structured_content["lines"]
    assert (priced["unit_price"], priced["currency"], priced["total_price"]) == (
        "1.333333",
        "USD",
        "13.33333",
    )
    assert (unpriced["unit_price"], unpriced["currency"], unpriced["total_price"]) == (
        None,
        None,
        None,
    )
    assert order.structured_content["total_price"] == "13.33333"
    assert order.structured_content["order_currency"] is None


def test_schema_decimal_string_prices_are_accepted() -> None:
    line = parse_line(
        {
            "pk": 1,
            "order": 2,
            "reference": "",
            "quantity": 4,
            "received": 0,
            "purchase_price": "12.500000",
            "purchase_price_currency": "EUR",
            "total_price": "50.000000",
        }
    )
    assert (format_decimal(line.unit_price), format_decimal(line.total_price)) == (  # type: ignore[arg-type]
        "12.500000",
        "50.000000",
    )
    with pytest.raises(UnexpectedResponseError):
        parse_line(
            {
                "pk": 1,
                "order": 2,
                "reference": "",
                "quantity": 4,
                "received": 0,
                "purchase_price": "1e3",
            }
        )


async def test_unpriced_order_has_no_totals(make_settings: MakeSettings) -> None:
    api = PurchaseAPI()
    async with api.session(make_settings) as client:
        order = await client.call_tool("get_purchase_order", {"order_id": 30})
        lines = await client.call_tool("list_purchase_order_lines", {"order_id": 30})
    assert order.structured_content["total_price"] is None
    assert lines.structured_content["lines"][0]["unit_price"] is None


@pytest.mark.parametrize("part_id", [201, 205])
async def test_partial_and_complete_receipt_read_back_order_and_stock(
    make_settings: MakeSettings,
    part_id: int,
) -> None:
    api = PurchaseAPI(part_id=part_id)
    async with api.session(make_settings) as client:
        for amount, received, remaining, status in (
            ("3.25", "3.25", "6.75", 20),
            ("6.75", "10.0", "0", 30),
        ):
            receipt = await plan(
                client,
                [
                    {
                        "action": "purchase_order_receive",
                        "object_id": 30,
                        "line_id": 31,
                        "location": 2,
                        "quantity": amount,
                    }
                ],
            )
            applied = await client.call_tool("apply_write_plan", binding(receipt))
            assert applied.structured_content["completed"], applied.content
            step = applied.structured_content["steps"][0]
            assert step["http_status"] == 201
            inventory = step["purchase"]
            assert inventory["received"] == received
            assert inventory["outstanding"] == remaining
            assert inventory["status_code"] == status
            assert Decimal(inventory["received_stock"][0]["quantity"]) == Decimal(amount) * 2
            assert inventory["received_stock"][0]["location_id"] == 2
            stock_id = inventory["received_stock"][0]["stock_item_id"]
            stock = await client.call_tool("get_stock_item", {"stock_item_id": stock_id})
            assert stock.structured_content["part_id"] == part_id
    assert api.writes[0] == (
        "POST",
        "/api/order/po/30/receive/",
        {"items": [{"line_item": 31, "quantity": "3.25"}], "location": 2, "batch_code": ""},
    )


@pytest.mark.parametrize(
    ("action", "initial", "target"),
    [
        ("issue", 10, 20),
        ("hold", 20, 25),
        ("cancel", 25, 40),
        ("complete", 20, 30),
    ],
)
async def test_native_purchase_status_routes(
    make_settings: MakeSettings,
    action: str,
    initial: int,
    target: int,
) -> None:
    api = PurchaseAPI()
    api.order["status"] = initial
    api.lines[31]["received"] = 10
    async with api.session(make_settings) as client:
        change = await plan(client, [{"action": "purchase_order_" + action, "object_id": 30}])
        result = await client.call_tool("apply_write_plan", binding(change))
    assert result.structured_content["completed"]
    assert api.writes[0][1] == f"/api/order/po/30/{action}/"
    assert result.structured_content["steps"][0]["purchase"]["status_code"] == target


@pytest.mark.parametrize(
    "change",
    [
        {"action": "purchase_order_issue", "object_id": 30},
        {"action": "purchase_order_complete", "object_id": 30},
        {"action": "purchase_line_create", "fields": {"order": 30, "part": 9, "quantity": "2"}},
        *(
            {
                "action": "purchase_line_update",
                "object_id": 31,
                "changes": {"purchase_price": price},
            }
            for price in ("-1", "1.1234567", "12,50", "1e3", "12345678901234")
        ),
        {
            "action": "purchase_line_update",
            "object_id": 31,
            "changes": {"purchase_price_currency": "eur"},
        },
        {
            "action": "purchase_order_receive",
            "object_id": 30,
            "line_id": 31,
            "location": 2,
            "quantity": "11",
        },
    ],
)
async def test_invalid_purchase_plans_never_mutate(
    make_settings: MakeSettings,
    change: dict[str, Any],
) -> None:
    api = PurchaseAPI()
    async with api.session(make_settings) as client:
        result = await client.call_tool("plan_structure_changes", {"changes": [change]})
    assert result.is_error
    assert not api.writes


@pytest.mark.parametrize("change_before_apply", ["balance", "pack", "timeout"])
async def test_stale_or_uncertain_receipt(
    make_settings: MakeSettings,
    change_before_apply: str,
) -> None:
    api = PurchaseAPI()
    async with api.session(make_settings) as client:
        receipt = await plan(
            client,
            [
                {
                    "action": "purchase_order_receive",
                    "object_id": 30,
                    "line_id": 31,
                    "location": 2,
                    "quantity": "3.25",
                }
            ],
        )
        if change_before_apply == "balance":
            api.lines[31]["received"] = 1
        elif change_before_apply == "pack":
            api.pack = "3"
        else:
            api.timeout = True
        result = await client.call_tool("apply_write_plan", binding(receipt))
        replay = await client.call_tool("apply_write_plan", binding(receipt))
    assert replay.is_error
    assert result.structured_content["completed"] is False
    assert result.structured_content["steps"][0]["status"] == (
        "unknown" if api.timeout else "conflict"
    )
    assert len(api.writes) == int(api.timeout)


@pytest.mark.parametrize("tool", ["list_purchase_order_lines", "list_purchase_order_history"])
async def test_unknown_purchase_order_is_not_found_not_empty(
    make_settings: MakeSettings, tool: str
) -> None:
    api = PurchaseAPI()
    async with api.session(make_settings) as client:
        missing = await client.call_tool(tool, {"order_id": 99})
        existing = await client.call_tool(tool, {"order_id": 30})
    assert missing.is_error is True
    assert "[not_found]" in str(missing.content[0].text)  # type: ignore[union-attr]
    assert existing.is_error is False


async def test_existing_order_without_history_is_an_empty_result(
    make_settings: MakeSettings,
) -> None:
    api = PurchaseAPI()
    api.no_history = True
    async with api.session(make_settings) as client:
        result = await client.call_tool("list_purchase_order_history", {"order_id": 30})
    assert result.is_error is False, result.content
    assert result.structured_content is not None
    assert result.structured_content["entries"] == []
