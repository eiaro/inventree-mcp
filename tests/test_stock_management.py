"""API 570 stock tools with a network-isolated, stateful InvenTree double."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import httpx2
import pytest

from inventree_mcp.client import Endpoint, InvenTreeClient
from inventree_mcp.errors import SecurityPolicyError

from .helpers import RecordingTransport, json_response
from .test_structure_management import MakeSettings, StructureAPI, binding, plan

pytestmark = pytest.mark.anyio


def response(value: Any, status: int = 200) -> httpx2.Response:
    return json_response(json.dumps(value).encode(), status)


class StockAPI(StructureAPI):
    def __init__(self) -> None:
        super().__init__()
        self.locations: dict[int, dict[str, Any]] = {
            pk: {
                "pk": pk,
                "name": f"Location {pk}",
                "description": "",
                "parent": None,
                "level": 0,
                "structural": pk == 4,
                "external": False,
                "sublocations": 0,
            }
            for pk in (1, 2, 3, 4)
        }
        self.items: dict[int, dict[str, Any]] = {10: self.row(10)}
        self.timeout = False
        self.mismatch = False
        self.status_readback: dict[str, Any] = {}
        self.queries: list[tuple[str, dict[str, str]]] = []

    def row(self, pk: int) -> dict[str, Any]:
        return {
            "pk": pk,
            "part": 201,
            "quantity": 10,
            "allocated": 2,
            "location": 1,
            "serial": "",
            "batch": "B",
            "packaging": "reel",
            "in_stock": True,
            "status": 10,
            "status_custom_key": None,
            "expiry_date": None,
            "expired": False,
            "owner": None,
            "delete_on_deplete": False,
            "sales_order": None,
            "customer": None,
            "belongs_to": None,
            "consumed_by": None,
            "is_building": False,
            "parent": None,
            "installed_items": 0,
            "child_items": 0,
            "purchase_order": None,
            "build": None,
        }

    def history(self) -> list[dict[str, Any]]:
        return [
            {
                "pk": 1,
                "object_pk": "10",
                "model_type": "stock.stockitem",
                "timestamp": "2026-11-30T12:00:00Z",
                "action_label": "Update",
                "event_type": 25,
                "event_label": "Moved stock",
                "notes": "Bin transfer",
                "changes": {"quantity": ["10.00000", "8.00000"], "location": ["1", "2"]},
                "deltas": {
                    "removed": 2,
                    "stockitem": {"model_type": "stock.stockitem", "pk": 11},
                    "salesorder": {"model_type": "order.salesorder", "pk": None},
                },
                "additional_data": {"internal": "sensitive debug"},
            }
        ]

    def item_payload(self, row: dict[str, Any]) -> dict[str, Any]:
        if row["location"] is None:  # consumed stock has no location
            return {**row, "location_path": None}
        location = self.locations[row["location"]]
        return {**row, "location_path": [{"pk": location["pk"], "name": location["name"]}]}

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path == "/api/":
            return super().handler(request)
        pieces = path.strip("/").split("/")
        is_location = pieces[:3] == ["api", "stock", "location"]
        if request.method == "GET":
            query = dict(request.url.params)
            self.queries.append((path, query))
            if path == "/api/build/":
                return response({"count": 0, "results": [], "next": None, "previous": None})
            if is_location:
                pk = int(pieces[-1])
                row = self.locations.get(pk)
                if row is None:
                    return response({"detail": "Not found."}, 404)
                return response(
                    {
                        **row,
                        "path": [{"pk": pk, "name": row["name"]}],
                        "items": sum(item["location"] == pk for item in self.items.values()),
                    }
                )
            if path in ("/api/stock/", "/api/audit/"):
                rows = (
                    self.history()
                    if path == "/api/audit/"
                    else [
                        self.item_payload(row)
                        for row in self.items.values()
                        if all(
                            str(row[key]) == query[key]
                            for key in ("parent", "location")
                            if key in query
                        )
                    ]
                )
                return response(
                    {"count": len(rows), "results": rows, "next": None, "previous": None}
                )
            pk = int(pieces[-1])
            item = self.items.get(pk)
            return response(self.item_payload(item)) if item is not None else response({}, 404)

        if request.method == "DELETE" and not is_location:
            self.writes.append(("DELETE", path, None))
            if self.timeout:
                raise httpx2.ReadTimeout("synthetic uncertain outcome")
            if not self.mismatch:
                del self.items[int(pieces[-1])]
            return httpx2.Response(204)
        body = json.loads(request.content)
        self.writes.append((request.method, path, body))
        if self.timeout:
            raise httpx2.ReadTimeout("synthetic uncertain outcome")
        if is_location:
            if request.method == "POST":
                self.locations[5] = {**self.locations[3], **body, "pk": 5}
                return response({"pk": 5}, 201)
            pk = int(pieces[-1])
            if request.method == "DELETE":
                del self.locations[pk]
                return httpx2.Response(204)
            self.locations[pk].update(body)
            return response({"pk": pk})
        if request.method == "PATCH":
            pk = int(pieces[-1])
            self.items[pk].update(body)
            return response({"pk": pk})
        if path == "/api/stock/":
            self.items[11] = {
                **self.row(11),
                **body,
                "quantity": float(body["quantity"]),
                "allocated": 0,
            }
            return response([{"pk": 11}], 201)
        if path == "/api/stock/change_status/":
            self.items[body["items"][0]].update(
                {
                    "status": body["status"],
                    "status_custom_key": body["status"],
                    **self.status_readback,
                }
            )
            return response(body, 201)
        data = body["items"][0]
        row = self.items[data["pk"]]
        quantity = Decimal(str(row["quantity"]))
        amount = Decimal(data["quantity"])
        if not self.mismatch:
            if path == "/api/stock/transfer/":
                if amount == quantity:
                    row["location"] = body["location"]
                else:
                    self.items[11] = {
                        **row,
                        "pk": 11,
                        "quantity": float(amount),
                        "parent": row["pk"],
                        "location": body["location"],
                        "allocated": 0,
                    }
                    row["quantity"] = float(quantity - amount)
            else:
                balances = {
                    "/api/stock/add/": quantity + amount,
                    "/api/stock/remove/": quantity - amount,
                    "/api/stock/count/": amount,
                }
                row["quantity"] = float(balances[path])
        return response(body, 201)


@pytest.mark.parametrize(
    ("action", "quantity", "suffix", "balance"),
    [
        ("stock_add", "1.125", "add", "11.125"),
        ("stock_remove", "3.25", "remove", "6.75"),
        ("stock_count", "8.75", "count", "8.75"),
    ],
)
async def test_native_quantity_operations(
    make_settings: MakeSettings, action: str, quantity: str, suffix: str, balance: str
) -> None:
    api = StockAPI()
    async with api.session(make_settings) as client:
        planned = await plan(client, [{"action": action, "object_id": 10, "quantity": quantity}])
        assert not api.writes
        result = await client.call_tool("apply_write_plan", binding(planned))
    assert result.structured_content is not None, result.content
    step = result.structured_content["steps"][0]
    assert step["status"] == "updated"
    assert step["verified"] is True
    assert step["http_status"] == 201
    assert step["stock"]["quantity"] == balance
    assert step["stock"]["location_id"] == 1
    assert api.writes == [
        (
            "POST",
            f"/api/stock/{suffix}/",
            {"items": [{"pk": 10, "quantity": quantity}], "notes": ""},
        )
    ]


@pytest.mark.parametrize("partial", [False, True])
async def test_stock_transfer_reads_back_result(make_settings: MakeSettings, partial: bool) -> None:
    api = StockAPI()
    quantity = "2.5" if partial else "10"
    async with api.session(make_settings) as client:
        planned = await plan(
            client,
            [
                {
                    "action": "stock_transfer",
                    "object_id": 10,
                    "location": 2,
                    "quantity": quantity,
                }
            ],
        )
        result = await client.call_tool("apply_structure_plan", binding(planned))
    assert result.structured_content is not None, result.content
    step = result.structured_content["steps"][0]
    assert step["verified"]
    assert api.writes[0][2]["items"] == [{"pk": 10, "quantity": quantity, "merge": False}]
    if partial:
        assert step["stock"]["location_id"] == 1
        assert step["stock"]["quantity"] == "7.5"
        assert step["transferred_stock"]["stock_item_id"] == 11
        assert step["transferred_stock"]["location_id"] == 2
        assert step["transferred_stock"]["quantity"] == "2.5"
    else:
        assert step["stock"]["location_id"] == 2
        assert step["transferred_stock"] is None


@pytest.mark.parametrize("field", ["quantity", "allocated"])
async def test_changed_inventory_prevents_mutation(make_settings: MakeSettings, field: str) -> None:
    api = StockAPI()
    async with api.session(make_settings) as client:
        planned = await plan(client, [{"action": "stock_remove", "object_id": 10, "quantity": "8"}])
        api.items[10][field] = 5
        result = await client.call_tool("apply_write_plan", binding(planned))
    assert result.structured_content["steps"][0]["status"] == "conflict"
    assert not api.writes


@pytest.mark.parametrize("uncertain", [False, True])
async def test_uncertain_or_unverified_stock_stops_batch(
    make_settings: MakeSettings,
    uncertain: bool,
) -> None:
    api = StockAPI()
    api.timeout = uncertain
    api.mismatch = not uncertain
    async with api.session(make_settings) as client:
        planned = await plan(
            client,
            [
                {"action": "stock_add", "object_id": 10, "quantity": "2"},
                {"action": "stock_location_create", "fields": {"name": "Later"}},
            ],
        )
        result = await client.call_tool("apply_write_plan", binding(planned))
    assert result.structured_content is not None
    assert result.structured_content["completed"] is False
    assert [step["status"] for step in result.structured_content["steps"]] == [
        "unknown" if uncertain else "updated",
        "not_attempted",
    ]
    assert len(api.writes) == 1


async def test_location_create_update_and_explicit_empty_delete(
    make_settings: MakeSettings,
) -> None:
    api = StockAPI()
    async with api.session(make_settings) as client:
        planned = await plan(
            client,
            [
                {"action": "stock_location_create", "fields": {"name": "New"}},
                {"action": "stock_location_update", "object_id": 2, "changes": {"name": "Transit"}},
                {"action": "stock_location_delete", "object_id": 3},
            ],
        )
        assert planned["steps"][2]["build_dependencies"] == {
            "active_build_ids": [],
            "historical_build_ids": [],
            "complete": True,
        }
        denied = await client.call_tool("apply_write_plan", binding(planned))
        assert denied.is_error
        message = str(denied.content[0].text)  # type: ignore[union-attr]
        assert "confirm_deletions=true" in message
        assert "InvenTree rejected" not in message
        assert not api.writes
        result = await client.call_tool(
            "apply_write_plan",
            {**binding(planned), "confirm_deletions": True},
        )
    assert result.structured_content["completed"]
    assert api.writes == [
        ("POST", "/api/stock/location/", {"name": "New"}),
        ("PATCH", "/api/stock/location/2/", {"name": "Transit"}),
        (
            "DELETE",
            "/api/stock/location/3/",
            {"delete_stock_items": False, "delete_sub_locations": False},
        ),
    ]


@pytest.mark.parametrize("lookup", ["complete", "truncated", "denied", "missing_destination"])
async def test_location_delete_plan_reports_build_destinations(
    make_settings: MakeSettings, lookup: str
) -> None:
    class BuildDestinationsAPI(StockAPI):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            if request.url.path != "/api/build/":
                return super().handler(request)
            limit = int(request.url.params["limit"])
            assert dict(request.url.params) == {"limit": str(limit), "offset": "0"}
            if lookup == "denied":
                return response({}, 403)
            rows: list[dict[str, Any]] = [
                {"pk": 4, "status": 20, "destination": 3, "take_from": 2},
                {"pk": 5, "status": 40, "destination": 3},
                {"pk": 6, "status": 30, "destination": 3},
                {"pk": 7, "status": 10, "destination": 2, "take_from": 3},
                {"pk": 8, "status": 25, "destination": None},
            ]
            next_page = None
            if lookup == "truncated":
                rows.extend(
                    {"pk": 100 + i, "status": 10, "destination": None}
                    for i in range(limit + 1 - len(rows))
                )
                next_page = f"/api/build/?limit={limit}&offset={limit}"
            if lookup == "missing_destination":
                del rows[-1]["destination"]
            return response(
                {"count": len(rows), "results": rows[:limit], "next": next_page, "previous": None}
            )

    api = BuildDestinationsAPI()
    async with api.session(make_settings) as client:
        planned = await plan(client, [{"action": "stock_location_delete", "object_id": 3}])
        assert planned["steps"][0]["build_dependencies"] == {
            "active_build_ids": [] if lookup == "denied" else [4],
            "historical_build_ids": [] if lookup == "denied" else [5, 6],
            "complete": lookup == "complete",
        }
        assert "clears destination references" in planned["summary"]
        assert ("Additional affected builds are unknown" in planned["summary"]) == (
            lookup != "complete"
        )
        assert planned["requires_delete_approval"] is True
        assert api.writes == []
        result = await client.call_tool(
            "apply_write_plan", {**binding(planned), "confirm_deletions": True}
        )
    assert result.structured_content["completed"]
    assert len(api.writes) == 1


async def test_stock_create_array_response_metadata_and_native_status(
    make_settings: MakeSettings,
) -> None:
    api = StockAPI()
    async with api.session(make_settings) as client:
        planned = await plan(
            client,
            [
                {
                    "action": "stock_item_create",
                    "fields": {"location": 2, "part": 201, "quantity": "3.5"},
                },
                {"action": "stock_item_update", "object_id": 10, "changes": {"packaging": "tray"}},
            ],
        )
        result = await client.call_tool("apply_write_plan", binding(planned))
        assert result.structured_content["completed"]
        assert result.structured_content["steps"][0]["stock"]["stock_item_id"] == 11
        status_plan = await plan(
            client, [{"action": "stock_change_status", "object_id": 11, "status": 75}]
        )
        status_result = await client.call_tool("apply_write_plan", binding(status_plan))
    assert status_result.structured_content["completed"]
    assert status_result.structured_content["steps"][0]["stock"]["status_code"] == 75
    assert api.writes[1] == ("PATCH", "/api/stock/10/", {"packaging": "tray"})
    assert api.writes[2] == (
        "POST",
        "/api/stock/change_status/",
        {"items": [11], "status": 75, "note": ""},
    )


@pytest.mark.parametrize(
    ("readback", "verified"),
    [
        ({}, True),
        ({"status_custom_key": None}, True),
        ({"status_custom_key": 100}, False),
        ({"status": 10, "status_custom_key": 10}, False),
        ({"quantity": 9}, False),
        ({"location": 2}, False),
    ],
)
async def test_stock_status_verifies_readback_without_retrying(
    make_settings: MakeSettings, readback: dict[str, Any], verified: bool
) -> None:
    api = StockAPI()
    api.status_readback = readback
    async with api.session(make_settings) as client:
        planned = await plan(
            client, [{"action": "stock_change_status", "object_id": 10, "status": 50}]
        )
        result = await client.call_tool("apply_write_plan", binding(planned))

    assert result.structured_content is not None, result.content
    assert result.structured_content["completed"] is verified
    step = result.structured_content["steps"][0]
    assert step["verified"] is verified
    assert step["status"] == "updated"
    assert step["http_status"] == 201
    assert api.writes == [
        ("POST", "/api/stock/change_status/", {"items": [10], "status": 50, "note": ""})
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"action": "stock_location_delete", "object_id": 1},
        {"action": "stock_transfer", "object_id": 10, "location": 4, "quantity": "1"},
        {"action": "stock_remove", "object_id": 10, "quantity": "9"},
        {"action": "stock_count", "object_id": 10, "quantity": "0"},
        {"action": "stock_add", "object_id": 10, "quantity": 2},
        {"action": "stock_item_update", "object_id": 10, "changes": {"quantity": "2"}},
    ],
)
async def test_stock_plan_rejects_unsafe_requests(
    make_settings: MakeSettings, change: dict[str, Any]
) -> None:
    api = StockAPI()
    async with api.session(make_settings) as client:
        result = await client.call_tool("plan_structure_changes", {"changes": [change]})
    assert result.is_error
    assert not api.writes


async def test_stock_discovery_and_history_use_scoped_filters(make_settings: MakeSettings) -> None:
    api = StockAPI()
    async with api.session(make_settings) as client:
        listed = await client.call_tool(
            "list_stock_items",
            {
                "search": "reel",
                "part_id": 201,
                "category_id": 5,
                "location_id": 1,
                "status_code": 10,
                "include_descendants": True,
            },
        )
        item = await client.call_tool("get_stock_item", {"stock_item_id": 10})
        location = await client.call_tool("get_stock_location", {"location_id": 1})
        history = await client.call_tool(
            "list_stock_history", {"stock_item_id": 10, "event_type": 25}
        )
    assert listed.structured_content["items"][0] == item.structured_content
    assert item.structured_content["available"] == "8"
    assert item.structured_content["allocated"] == "2"
    assert location.structured_content["location_path_ids"] == [1]
    record = history.structured_content["records"][0]
    assert record["quantity_after"] == "8.00000"
    assert record["location_before_id"] == 1
    assert record["location_after_id"] == 2
    assert record["references"] == {"stockitem": 11}
    assert "sensitive debug" not in str(history.content)
    assert (
        "/api/stock/",
        {
            "search": "reel",
            "part": "201",
            "include_variants": "false",
            "category": "5",
            "location": "1",
            "cascade": "true",
            "status": "10",
            "path_detail": "true",
            "limit": "50",
            "offset": "0",
        },
    ) in api.queries
    assert api.queries[-1] == (
        "/api/audit/",
        {
            "model_type": "stock.stockitem",
            "model_id": "10",
            "include_children": "false",
            "event_type": "25",
            "limit": "50",
            "offset": "0",
        },
    )


async def test_audit_endpoint_cannot_read_outside_stock_scope(make_settings: MakeSettings) -> None:
    api = StockAPI()
    transport = RecordingTransport(api.handler)
    async with InvenTreeClient(make_settings(), transport=transport) as client:
        with pytest.raises(SecurityPolicyError, match="single stock item scope"):
            await client.get_json(
                Endpoint.STOCK_HISTORY,
                {"model_type": "part.part", "model_id": 10, "include_children": False},
            )
        with pytest.raises(SecurityPolicyError, match="single stock item scope"):
            await client.get_json(
                Endpoint.STOCK_HISTORY,
                {"model_type": "stock.stockitem", "model_id": 10, "include_children": True},
            )
    assert not transport.requests


async def test_duplicate_stock_target_across_native_routes_is_rejected(
    make_settings: MakeSettings,
) -> None:
    api = StockAPI()
    async with api.session(make_settings) as client:
        result = await client.call_tool(
            "plan_structure_changes",
            {
                "changes": [
                    {"action": "stock_add", "object_id": 10, "quantity": "1"},
                    {"action": "stock_remove", "object_id": 10, "quantity": "1"},
                ]
            },
        )
    assert result.is_error
    assert not api.writes
    assert not api.queries


async def test_stock_item_delete_requires_confirmation_and_verifies_absence(
    make_settings: MakeSettings,
) -> None:
    api = StockAPI()
    api.items[10]["allocated"] = 0
    async with api.session(make_settings) as client:
        planned = await plan(client, [{"action": "stock_item_delete", "object_id": 10}])
        assert planned["requires_delete_approval"] is True
        before = planned["steps"][0]["before"]
        assert before["installed_items"] == 0
        assert before["child_items"] == 0
        assert "test_results" in before["unverified_dependencies"]
        denied = await client.call_tool("apply_write_plan", binding(planned))
        assert denied.is_error
        assert not api.writes
        result = await client.call_tool(
            "apply_write_plan", {**binding(planned), "confirm_deletions": True}
        )
    assert result.structured_content is not None, result.content
    assert result.structured_content["completed"] is True
    step = result.structured_content["steps"][0]
    assert (step["status"], step["verified"], step["http_status"]) == ("deleted", True, 204)
    assert api.writes == [("DELETE", "/api/stock/10/", None)]
    assert 10 not in api.items


@pytest.mark.parametrize(("timeout", "status"), [(False, "deleted"), (True, "unknown")])
async def test_stock_item_delete_reports_unverified_or_uncertain_without_retry(
    make_settings: MakeSettings, timeout: bool, status: str
) -> None:
    api = StockAPI()
    api.items[10]["allocated"] = 0
    api.mismatch = True  # the item is still readable after the request
    async with api.session(make_settings) as client:
        planned = await plan(client, [{"action": "stock_item_delete", "object_id": 10}])
        api.timeout = timeout
        result = await client.call_tool(
            "apply_write_plan", {**binding(planned), "confirm_deletions": True}
        )
    assert result.structured_content is not None, result.content
    assert result.structured_content["completed"] is False
    step = result.structured_content["steps"][0]
    assert step["status"] == status
    assert step["verified"] is (False if status == "deleted" else None)
    assert api.writes == [("DELETE", "/api/stock/10/", None)]


async def test_stock_item_delete_conflicts_when_dependencies_change(
    make_settings: MakeSettings,
) -> None:
    api = StockAPI()
    api.items[10]["allocated"] = 0
    async with api.session(make_settings) as client:
        planned = await plan(client, [{"action": "stock_item_delete", "object_id": 10}])
        api.items[10]["quantity"] = 4
        result = await client.call_tool(
            "apply_write_plan", {**binding(planned), "confirm_deletions": True}
        )
    assert result.structured_content["steps"][0]["status"] == "conflict"
    assert not api.writes


@pytest.mark.parametrize(
    "changes",
    [
        {"allocated": 2},
        {"allocated": None},
        {"serial": "SN1"},
        {"installed_items": 1},
        {"child_items": 1},
        {"child_items": None},
        {"belongs_to": 7},
        {"sales_order": 3},
        {"customer": 4},
        {"consumed_by": 5, "belongs_to": 7},  # consumed by installation into an output
        {"consumed_by": 5, "allocated": 1},
        {"consumed_by": 5, "child_items": 2},
        {"is_building": True},
    ],
)
async def test_stock_item_delete_refuses_dependencies(
    make_settings: MakeSettings, changes: dict[str, Any]
) -> None:
    api = StockAPI()
    api.items[10].update({"allocated": 0, **changes})
    async with api.session(make_settings) as client:
        result = await client.call_tool(
            "plan_structure_changes",
            {"changes": [{"action": "stock_item_delete", "object_id": 10}]},
        )
    assert result.is_error
    assert not api.writes


async def test_consumed_stock_item_can_be_deleted(make_settings: MakeSettings) -> None:
    # InvenTree deletes consumed stock natively; consumption history is disclosed.
    api = StockAPI()
    api.items[10].update({"allocated": 0, "consumed_by": 5, "location": None, "parent": 9})
    async with api.session(make_settings) as client:
        planned = await plan(client, [{"action": "stock_item_delete", "object_id": 10}])
        before = planned["steps"][0]["before"]
        assert (before["consumed_by"], before["parent"], before["child_items"]) == (5, 9, 0)
        assert "consumed quantity is stored separately" in planned["summary"]
        assert planned["requires_delete_approval"] is True
        denied = await client.call_tool("apply_write_plan", binding(planned))
        assert denied.is_error
        assert not api.writes
        result = await client.call_tool(
            "apply_write_plan", {**binding(planned), "confirm_deletions": True}
        )
    assert result.structured_content is not None, result.content
    step = result.structured_content["steps"][0]
    assert (step["status"], step["verified"]) == ("deleted", True)
    assert result.structured_content["completed"] is True
    assert api.writes == [("DELETE", "/api/stock/10/", None)]


async def test_consumed_stock_remains_outside_other_stock_changes(
    make_settings: MakeSettings,
) -> None:
    api = StockAPI()
    api.items[10].update({"allocated": 0, "consumed_by": 5})
    async with api.session(make_settings) as client:
        result = await client.call_tool(
            "plan_structure_changes",
            {"changes": [{"action": "stock_remove", "object_id": 10, "quantity": "1"}]},
        )
    assert result.is_error
    assert "consumption is outside scope" in str(result.content)
    assert not api.writes
