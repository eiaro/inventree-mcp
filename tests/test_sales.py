"""Mocked sales-order lifecycle through MCP."""

import json
import re
from decimal import Decimal
from typing import Any

import httpx2
import pytest

from .helpers import json_response
from .part_fixtures import PART_BY_PK, STOCK, encode_exact, part_payload, stock_payload
from .test_sourcing import MakeSettings, SourcingAPI, apply, call, plan, refused

pytestmark = pytest.mark.anyio
ORDER = "/api/order/so/"
LINE = "/api/order/so-line/"
SHIPMENT = "/api/order/so/shipment/"
ALLOCATION = "/api/order/so-allocation/"
EXTRA = "/api/order/so-extra-line/"


class SalesAPI(SourcingAPI):
    def __init__(self, *, variant_stock: bool = False) -> None:
        super().__init__()
        self.variant_stock = variant_stock
        self.companies[1]["is_customer"] = True
        self.records: dict[str, dict[int, dict[str, Any]]] = {
            path: {} for path in (ORDER, LINE, SHIPMENT, ALLOCATION, EXTRA)
        }
        self.next_pk = 1
        self.pending_shipment: int | None = None
        self.shipped_stock: dict[int, dict[str, int | None]] = {}

    def record(self, base: str, pk: int) -> dict[str, Any]:
        row = self.records[base][pk].copy()
        if base == ORDER:
            lines = [item for item in self.records[LINE].values() if item["order"] == pk]
            shipments = [item for item in self.records[SHIPMENT].values() if item["order"] == pk]
            row.update(
                line_items=len(lines),
                completed_lines=sum(
                    Decimal(line["shipped"]) >= Decimal(line["quantity"]) for line in lines
                ),
                shipments_count=len(shipments),
                completed_shipments_count=sum(
                    item["shipment_date"] is not None for item in shipments
                ),
            )
        if base == LINE:
            allocations = [
                item["quantity"] for item in self.records[ALLOCATION].values() if item["line"] == pk
            ]
            row["allocated"] = float(sum(map(Decimal, allocations), Decimal(0)))
            row["quantity"] = float(row["quantity"])
            row["shipped"] = float(row["shipped"])
            if row["sale_price"] is not None:
                row["sale_price"] = float(row["sale_price"])
        if base == SHIPMENT:
            row["allocated_items"] = sum(
                item["shipment"] == pk for item in self.records[ALLOCATION].values()
            )
        if base == ALLOCATION:
            row["quantity"] = float(row["quantity"])
        return row

    def finish_shipment(self) -> None:
        pk = self.pending_shipment
        assert pk is not None
        self.pending_shipment = None
        self.records[SHIPMENT][pk]["shipment_date"] = "2026-12-03"
        for row in self.records[ALLOCATION].values():
            if row["shipment"] == pk:
                line = self.records[LINE][row["line"]]
                line["shipped"] = str(Decimal(line["shipped"]) + Decimal(row["quantity"]))

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path == "/api/part/201/":
            part = part_payload(PART_BY_PK[201], path_detail=True)
            part["salable"] = True
            part["is_template"] = self.variant_stock
            return json_response(encode_exact(part))
        if path == "/api/part/202/" and self.variant_stock:
            part = part_payload(PART_BY_PK[202], path_detail=True)
            part.update(variant_of=201, salable=True)
            return json_response(encode_exact(part))
        if path == "/api/stock/301/":
            stock = stock_payload(STOCK[0])
            if self.variant_stock:
                stock["part"] = 202
            return json_response(encode_exact(stock))
        if path == "/api/settings/global/CURRENCY_CODES/":
            return json_response(b'{"key":"CURRENCY_CODES","value":"EUR,USD"}')
        if path == "/api/settings/global/SALESORDER_SHIPMENT_REQUIRES_CHECK/":
            return json_response(b'{"key":"SALESORDER_SHIPMENT_REQUIRES_CHECK","value":"False"}')
        if path == "/api/stock/":
            order_id = int(request.url.params["sales_order"])
            rows = [row for row in self.shipped_stock.values() if row["sales_order"] == order_id]
            return json_response(
                json.dumps(
                    {"count": len(rows), "results": rows, "next": None, "previous": None}
                ).encode()
            )
        if path == "/api/audit/":
            assert request.url.params["model_type"] == "order.salesorder"
            assert request.url.params["include_children"] == "false"
            return json_response(b'{"count":0,"results":[],"next":null,"previous":null}')
        match = re.fullmatch(
            r"(/api/order/(?:so/shipment|so-line|so-allocation|so-extra-line|so)/)"
            r"(?:(\d+)/(?:([a-z]+)/)?)?",
            path,
        )
        if not match:
            return super().handler(request)
        base, identifier, action = match.groups()
        pk = int(identifier) if identifier else None
        table = self.records[base]
        if request.method == "GET":
            if pk is not None:
                if pk not in table:
                    return json_response(b'{"detail":"Not found."}', 404)
                return json_response(json.dumps(self.record(base, pk)).encode())
            query = request.url.params
            matching = [
                self.record(base, key)
                for key, row in table.items()
                if all(
                    str(row.get(name)) == query[name]
                    for name in ("order", "line", "shipment", "customer")
                    if name in query
                )
            ]
            offset, limit = int(query["offset"]), int(query["limit"])
            return json_response(
                json.dumps(
                    {
                        "count": len(matching),
                        "results": matching[offset : offset + limit],
                        "next": None,
                        "previous": None,
                    }
                ).encode()
            )

        fields = json.loads(request.content) if request.content else {}
        self.writes.append((request.method, path, fields))
        if request.method == "DELETE":
            assert pk is not None
            del table[pk]
            if base == ORDER:
                for detail_path in (LINE, SHIPMENT, ALLOCATION, EXTRA):
                    self.records[detail_path] = {
                        key: row
                        for key, row in self.records[detail_path].items()
                        if row["order"] != pk
                    }
                for stock in self.shipped_stock.values():
                    if stock["sales_order"] == pk:
                        stock["sales_order"] = None
            return httpx2.Response(204)
        if action:
            assert pk is not None
            if action == "ship":
                self.pending_shipment = pk
                return json_response(b'{"task_id":"ship-task","complete":false}')
            if action == "allocate":
                entry = fields["items"][0]
                self.records[ALLOCATION][self.next_pk] = {
                    "pk": self.next_pk,
                    "order": pk,
                    "shipment": fields["shipment"],
                    "line": entry["line_item"],
                    "item": entry["stock_item"],
                    "quantity": entry["quantity"],
                }
                self.next_pk += 1
            else:
                table[pk]["status"] = {
                    "issue": 15,
                    "hold": 25,
                    "cancel": 40,
                    "complete": 30 if table[pk]["status"] == 20 else 20,
                }[action]
            return json_response(b"{}", 201)
        if request.method == "PATCH":
            assert pk is not None
            table[pk].update(fields)
            return json_response(json.dumps(self.record(base, pk)).encode())
        pk = self.next_pk
        self.next_pk += 1
        defaults: dict[str, dict[str, Any]] = {
            ORDER: {
                "reference": f"SO-{pk}",
                "description": "",
                "customer_reference": "",
                "status": 10,
                "status_custom_key": None,
                "target_date": None,
                "shipment_date": None,
                "order_currency": "EUR",
                "total_price": 0,
            },
            LINE: {
                "reference": "",
                "target_date": None,
                "shipped": "0",
                "available_stock": 10,
                "available_variant_stock": 0,
                "sale_price": None,
                "sale_price_currency": "EUR",
            },
            SHIPMENT: {
                "reference": "1",
                "tracking_number": "",
                "shipment_date": None,
                "delivery_date": None,
                "checked_by": None,
            },
        }
        table[pk] = {"pk": pk, **defaults[base], **fields}
        return json_response(json.dumps(self.record(base, pk)).encode(), 201)


@pytest.mark.parametrize("variant_stock", [False, True])
async def test_sales_order_partial_delivery_and_completion(
    make_settings: MakeSettings,
    variant_stock: bool,
) -> None:
    api = SalesAPI(variant_stock=variant_stock)
    async with api.session(make_settings) as client:

        async def perform(action: str, **data: Any) -> int:
            result = await apply(client, await plan(client, [{"action": action, **data}]))
            assert result["completed"], result
            assert result["steps"][0]["verified"] is True
            object_id = result["steps"][0]["object_id"]
            assert type(object_id) is int
            return object_id

        order = await perform("sales_order_create", fields={"customer": 1, "order_currency": "EUR"})
        detail = await call(client, "get_sales_order", {"order_id": order})
        assert detail["customer_detail"]["is_customer"] is True
        listed = await call(client, "list_sales_orders", {"customer_id": 1, "search": "SO"})
        assert [row["pk"] for row in listed["orders"]] == [order]
        line = await perform(
            "sales_line_create",
            fields={
                "order": order,
                "part": 201,
                "quantity": "3.5",
                "sale_price": "1.125",
                "sale_price_currency": "EUR",
            },
        )
        await perform("sales_order_issue", object_id=order)
        assert "invalid sales order status transition" in await refused(
            client, [{"action": "sales_order_issue", "object_id": order}]
        )
        for number, amount, shipped in (("1", "1.25", "1.25"), ("2", "2.25", "3.5")):
            shipment = await perform(
                "sales_shipment_create", fields={"order": order, "reference": number}
            )
            await perform(
                "sales_order_allocate",
                object_id=order,
                fields={
                    "shipment": shipment,
                    "items": [{"line_item": line, "stock_item": 301, "quantity": amount}],
                },
            )
            planned = await plan(client, [{"action": "sales_shipment_ship", "object_id": shipment}])
            result = await apply(client, planned)
            assert result["verification_pending"] is True
            api.finish_shipment()
            checked = await call(
                client,
                "verify_write_outcome",
                {
                    "plan_id": planned["plan_id"],
                    "digest": planned["digest"],
                },
            )
            assert checked["steps"][0]["verified"] is True
            lines = await call(
                client, "list_sales_order_records", {"order_id": order, "kind": "lines"}
            )
            assert lines["records"][0]["shipped"] == shipped
            assert lines["records"][0]["sale_price"] == "1.125"
            await perform(
                "sales_shipment_update",
                object_id=shipment,
                changes={"tracking_number": f"TRACK-{number}", "delivery_date": "2026-12-04"},
            )

        await perform("sales_order_complete", object_id=order)
        await perform("sales_order_complete", object_id=order)
        completed = await call(client, "get_sales_order", {"order_id": order})
        assert completed["status"] == 30
        audit = await call(
            client, "list_sales_order_records", {"order_id": order, "kind": "history"}
        )
        assert audit["records"] == []


async def test_sales_validation_and_explicit_deletion(make_settings: MakeSettings) -> None:
    api = SalesAPI()
    async with api.session(make_settings) as client:
        assert "must be a customer" in await refused(
            client,
            [
                {
                    "action": "sales_order_create",
                    "fields": {"customer": 2},
                }
            ],
        )
        created = await apply(
            client,
            await plan(
                client,
                [
                    {
                        "action": "sales_order_create",
                        "fields": {"customer": 1},
                    }
                ],
            ),
        )
        order = created["steps"][0]["object_id"]
        for quantity in ("0", "0.000001"):
            await refused(
                client,
                [
                    {
                        "action": "sales_line_create",
                        "fields": {"order": order, "part": 201, "quantity": quantity},
                    }
                ],
            )
        deletion = await plan(client, [{"action": "sales_order_delete", "object_id": order}])
        assert deletion["requires_delete_approval"] is True
        result = await client.call_tool(
            "apply_structure_plan",
            {
                "plan_id": deletion["plan_id"],
                "digest": deletion["digest"],
            },
        )
        assert result.is_error is True
        assert len(api.writes) == 1
        deleted = await apply(client, deletion, confirm_deletions=True)
    assert deleted["steps"][0]["verified"] is True


async def test_unallocation_and_dependency_cleanup(make_settings: MakeSettings) -> None:
    api = SalesAPI()
    async with api.session(make_settings) as client:

        async def perform(action: str, **data: Any) -> int:
            result = await apply(
                client,
                await plan(client, [{"action": action, **data}]),
                confirm_deletions=True,
            )
            assert result["completed"], result
            object_id = result["steps"][0]["object_id"]
            assert type(object_id) is int
            return object_id

        order = await perform("sales_order_create", fields={"customer": 1})
        await perform("sales_order_update", object_id=order, changes={"description": "Test order"})
        line = await perform(
            "sales_line_create", fields={"order": order, "part": 201, "quantity": "2"}
        )
        await perform(
            "sales_line_update", object_id=line, changes={"quantity": "3", "sale_price": "0"}
        )
        shipment = await perform("sales_shipment_create", fields={"order": order, "reference": "1"})
        allocation: dict[str, Any] = {
            "action": "sales_order_allocate",
            "object_id": order,
            "fields": {
                "shipment": shipment,
                "items": [{"line_item": line, "stock_item": 301, "quantity": "4"}],
            },
        }
        assert "unallocated sales line quantity" in await refused(client, [allocation])
        allocation["fields"]["items"][0]["quantity"] = "1"
        await perform("sales_order_allocate", object_id=order, fields=allocation["fields"])
        listed = await call(
            client, "list_sales_order_records", {"order_id": order, "kind": "allocations"}
        )
        allocation_id = listed["records"][0]["pk"]
        assert "allocated or shipped" in await refused(
            client, [{"action": "sales_line_delete", "object_id": line}]
        )
        planned = await plan(client, [{"action": "sales_order_delete", "object_id": order}])
        assert planned["steps"][0]["before"]["delete_lines"] == f"[{line}]"
        assert planned["steps"][0]["before"]["delete_allocations"] == f"[{allocation_id}]"
        await perform("sales_allocation_delete", object_id=allocation_id)
        await perform("sales_shipment_delete", object_id=shipment)
        await perform("sales_line_delete", object_id=line)
        await perform("sales_order_delete", object_id=order)
    assert not any(api.records.values())


async def test_customer_only_company_can_create_sales_order(make_settings: MakeSettings) -> None:
    api = SalesAPI()
    async with api.session(make_settings) as client:
        created = await apply(
            client,
            await plan(
                client,
                [
                    {
                        "action": "company_create",
                        "fields": {"name": "Customer only", "is_customer": True},
                    }
                ],
            ),
        )
        company_id = created["steps"][0]["object_id"]
        assert created["steps"][0]["verified"] is True
        company = await call(client, "get_company", {"company_id": company_id})
        assert company["is_customer"] is True
        assert company["is_supplier"] is company["is_manufacturer"] is False
        order = await apply(
            client,
            await plan(
                client,
                [
                    {
                        "action": "sales_order_create",
                        "fields": {"customer": company_id},
                    }
                ],
            ),
        )
        assert order["steps"][0]["verified"] is True
        detail = await call(client, "get_sales_order", {"order_id": order["steps"][0]["object_id"]})
        assert detail["customer_detail"]["company_id"] == company_id


async def test_customer_role_updates_are_verified(make_settings: MakeSettings) -> None:
    api = SalesAPI()
    async with api.session(make_settings) as client:

        async def set_customer(value: bool) -> dict[str, Any]:
            return await apply(
                client,
                await plan(
                    client,
                    [
                        {
                            "action": "company_update",
                            "object_id": 2,
                            "changes": {"is_customer": value},
                        }
                    ],
                ),
            )

        assert (await set_customer(True))["steps"][0]["verified"] is True
        company = await call(client, "get_company", {"company_id": 2})
        assert company["is_customer"] is company["is_manufacturer"] is True
        api.ignore_patch = True
        assert (await set_customer(False))["steps"][0]["verified"] is False
        api.ignore_patch = False
        assert (await set_customer(False))["steps"][0]["verified"] is True
        company = await call(client, "get_company", {"company_id": 2})
        assert company["is_customer"] is False
        assert company["is_manufacturer"] is True


async def test_sales_customer_diagnostic_and_order_id_schema(make_settings: MakeSettings) -> None:
    async with SalesAPI().session(make_settings) as client:
        result = await client.call_tool("list_sales_orders", {"customer_id": 2})
        assert result.is_error
        assert "[invalid_input]" in str(result.content)
        assert "is_customer=true" in str(result.content)
        unknown = await client.call_tool("list_sales_orders", {"customer_id": 999})
        assert unknown.is_error
        assert "[not_found]" in str(unknown.content)
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        definitions = tools["plan_structure_changes"].input_schema["$defs"]
        for name in ("CompanyCreateBody", "CompanyPatch"):
            assert definitions[name]["properties"]["is_customer"]["type"] == "boolean"
        for name in ("get_sales_order", "list_sales_order_records"):
            schema = tools[name].input_schema["properties"]["order_id"]
            assert schema["description"] == "InvenTree sales order identifier."


async def test_cancelled_sales_order_can_be_deleted_with_shipped_dependencies(
    make_settings: MakeSettings,
) -> None:
    api = SalesAPI()
    async with api.session(make_settings) as client:
        created = await apply(
            client,
            await plan(
                client,
                [
                    {
                        "action": "sales_order_create",
                        "fields": {"customer": 1},
                    }
                ],
            ),
        )
        order = created["steps"][0]["object_id"]
        api.records[ORDER][order]["status"] = 40
        api.records[LINE][10] = {
            "pk": 10,
            "order": order,
            "quantity": "2",
            "shipped": "2",
            "sale_price": "1.25",
            "total_price": 2.5,
        }
        api.records[SHIPMENT][11] = {"pk": 11, "order": order, "shipment_date": "2026-12-03"}
        api.records[EXTRA][12] = {"pk": 12, "order": order}
        api.shipped_stock[301] = {"pk": 301, "sales_order": order, "customer": 1}
        lines = await call(client, "list_sales_order_records", {"order_id": order, "kind": "lines"})
        assert lines["records"][0]["total_price"] == "2.5"
        planned = await plan(client, [{"action": "sales_order_delete", "object_id": order}])
        state = planned["steps"][0]["before"]
        assert (state["delete_lines"], state["delete_shipments"], state["delete_extra_lines"]) == (
            "[10]",
            "[11]",
            "[12]",
        )
        assert state["unlink_shipped_stock"] == "[301]"
        assert planned["requires_delete_approval"] is True
        result = await apply(client, planned, confirm_deletions=True)
    assert result["steps"][0]["verified"] is True
    assert not any(api.records.values())
    assert api.shipped_stock[301] == {"pk": 301, "sales_order": None, "customer": 1}


@pytest.mark.parametrize("external_shipment", [False, True])
async def test_shipment_batch_accounts_for_only_its_own_creates(
    make_settings: MakeSettings,
    external_shipment: bool,
) -> None:
    class ConcurrentSalesAPI(SalesAPI):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            response = super().handler(request)
            if external_shipment and request.method == "POST" and request.url.path == SHIPMENT:
                created = self.records[SHIPMENT][self.next_pk - 1]
                self.records[SHIPMENT][99] = {**created, "pk": 99, "reference": "external"}
            return response

    api = ConcurrentSalesAPI()
    async with api.session(make_settings) as client:
        created = await apply(
            client,
            await plan(
                client,
                [
                    {
                        "action": "sales_order_create",
                        "fields": {"customer": 1},
                    }
                ],
            ),
        )
        order = created["steps"][0]["object_id"]
        planned = await plan(
            client,
            [
                {
                    "action": "sales_shipment_create",
                    "fields": {"order": order, "reference": reference},
                }
                for reference in ("1", "2")
            ],
        )
        result = await apply(client, planned)
    assert result["steps"][0]["verified"] is True
    assert result["steps"][1]["status"] == ("conflict" if external_shipment else "created")
    assert result["completed"] is not external_shipment
    assert len(
        [path for method, path, _ in api.writes if method == "POST" and path == SHIPMENT]
    ) == (1 if external_shipment else 2)


@pytest.mark.parametrize("external_line", [False, True])
async def test_line_and_shipment_batch_compares_verified_record_ids(
    make_settings: MakeSettings,
    external_line: bool,
) -> None:
    class ConcurrentSalesAPI(SalesAPI):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            response = super().handler(request)
            if external_line and request.method == "POST" and request.url.path == LINE:
                created = self.records[LINE][self.next_pk - 1]
                self.records[LINE][99] = {**created, "pk": 99}
            return response

    api = ConcurrentSalesAPI()
    async with api.session(make_settings) as client:
        created = await apply(
            client,
            await plan(
                client,
                [
                    {
                        "action": "sales_order_create",
                        "fields": {"customer": 1},
                    }
                ],
            ),
        )
        order = created["steps"][0]["object_id"]
        batch = await plan(
            client,
            [
                {
                    "action": "sales_line_create",
                    "fields": {
                        "order": order,
                        "part": 201,
                        "quantity": "1",
                        "reference": reference,
                    },
                }
                for reference in ("1", "2")
            ]
            + [{"action": "sales_shipment_create", "fields": {"order": order, "reference": "1"}}],
        )
        result = await apply(client, batch)
    expected = ["created", "conflict", "not_attempted"] if external_line else ["created"] * 3
    assert [step["status"] for step in result["steps"]] == expected
    assert result["completed"] is not external_line
