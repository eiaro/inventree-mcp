"""Bill of materials management, network-free.

A stateful in-memory InvenTree serves parts and BOM data, so validation, cycle detection,
read-compare, deletion confirmation, read-back and the read-only calculations run through the
real tools.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any, cast
from urllib.parse import parse_qs

import httpx2
import pytest
from mcp import Client
from mcp.client._memory import InMemoryTransport

from inventree_mcp.config import Settings
from inventree_mcp.server import create_server

from .helpers import RecordingTransport, json_response
from .inventree_fixtures import info_payload
from .part_fixtures import encode_exact, part, part_payload
from .test_stock_management import StockAPI

pytestmark = pytest.mark.anyio
MakeSettings = Callable[..., Settings]

A, B, C, D, E, F, L = 301, 302, 303, 304, 305, 306, 307

PARTS = {
    A: part(A, "Board", None, assembly=True, component=True, IPN="BOARD"),
    B: part(B, "Subboard", None, assembly=True, component=True, IPN="SUB"),
    C: part(C, "Resistor", None, component=True, IPN="R-10K"),
    D: part(D, "Capacitor", None, component=True, IPN="C-100N"),
    E: part(E, "Glue", None, component=True, virtual=True),
    F: part(F, "Enclosure (not a component)", None, component=False),
    L: part(L, "Locked board", None, assembly=True, locked=True),
}


def brief(pk: int) -> dict[str, Any]:
    return {
        k: part_payload(PARTS[pk], path_detail=False)[k]
        for k in (
            "pk", "name", "IPN", "revision", "description", "units",
            "active", "assembly", "component", "virtual",
        )
    }  # fmt: skip


class BomAPI:
    """Parts are fixed; BOM items and substitutes are mutable. Stock is per component."""

    def __init__(self) -> None:
        self.items: dict[int, dict[str, Any]] = {}
        self.subs: dict[int, dict[str, Any]] = {}
        self.stock: dict[int, Decimal | None] = {
            B: Decimal("15"),
            C: Decimal("70"),
            D: Decimal("1000"),
            E: None,
        }
        self.writes: list[tuple[str, str, Any]] = []
        self.ignore_patch = False
        self.next_id = 100
        self.add(1, A, B, "2")
        self.add(2, A, C, "4", reference="R1-R4", attrition="10", setup_quantity="2")
        self.add(3, A, D, "1", optional=True)
        self.add(4, A, E, "0.5", consumable=True)
        self.add(5, B, C, "3")
        self.add(6, B, D, "2")
        self.subs[50] = {"pk": 50, "bom_item": 2, "part": D}

    def add(self, pk: int, parent: int, child: int, qty: str, **extra: Any) -> None:
        self.items[pk] = {
            "pk": pk,
            "part": parent,
            "sub_part": child,
            "quantity": qty,
            "piece_count": 1,
            "reference": "",
            "note": "",
            "optional": False,
            "consumable": False,
            "allow_variants": False,
            "inherited": False,
            "validated": False,
            "setup_quantity": "0",
            "attrition": "0",
            "rounding_multiple": None,
            **extra,
        }

    def render(self, item: dict[str, Any], query: dict[str, str]) -> dict[str, Any]:
        out = dict(item)
        for key in ("quantity", "setup_quantity", "attrition", "rounding_multiple"):
            if out[key] is not None:
                out[key] = float(Decimal(str(out[key])))
        stock = self.stock.get(item["sub_part"])
        out.update(
            available_stock=None if stock is None else float(stock),
            available_variant_stock=None,
            available_substitute_stock=None,
            external_stock=None,
            on_order=None,
            building=None,
        )
        if "sub_part_detail" in query:
            out["sub_part_detail"] = brief(item["sub_part"])
        if "part_detail" in query:
            out["part_detail"] = brief(item["part"])
        if "substitutes" in query:
            out["substitutes"] = [
                self.render_sub(s) for s in self.subs.values() if s["bom_item"] == item["pk"]
            ]
        return out

    @staticmethod
    def render_sub(sub: dict[str, Any]) -> dict[str, Any]:
        return {**sub, "part_detail": brief(sub["part"])}

    def used_by(self, part_id: int) -> list[dict[str, Any]]:
        related = {s["bom_item"] for s in self.subs.values() if s["part"] == part_id}
        return [i for i in self.items.values() if i["sub_part"] == part_id or i["pk"] in related]

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        query = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        if path == "/api/":
            return json_response(json.dumps(info_payload()).encode())
        if request.method == "GET":
            return self.read(path, query)
        body: Any = json.loads(request.content) if request.content else None
        self.writes.append((request.method, path, body))
        match = re.fullmatch(r"/api/bom/(substitute/)?(\d+)/", path)
        table = (
            self.subs
            if (match and match.group(1)) or path == "/api/bom/substitute/"
            else self.items
        )
        if request.method == "POST":
            row = {"pk": self.next_id, **body}
            if table is self.items:
                template = self.items[1]
                row = {**template, "reference": "", "note": "", "optional": False, **row}
                row.update(body)
            table[self.next_id] = row
            self.next_id += 1
            return json_response(json.dumps({"pk": row["pk"]}).encode(), 201)
        assert match
        pk = int(match.group(2))
        if request.method == "DELETE":
            del table[pk]
            return httpx2.Response(204)
        if not self.ignore_patch:
            table[pk].update(body)
        return json_response(b"{}", 200)

    def read(self, path: str, query: dict[str, str]) -> httpx2.Response:
        missing = json_response(b'{"detail": "Not found."}', 404)
        if path == "/api/build/line/":
            return self.page([], query)
        if m := re.fullmatch(r"/api/part/(\d+)/", path):
            pk = int(m.group(1))
            return json_response(encode_exact(part_payload(PARTS[pk]))) if pk in PARTS else missing
        if path == "/api/bom/":
            if "uses" in query:
                rows = self.used_by(int(query["uses"]))
            else:
                rows = [i for i in self.items.values() if i["part"] == int(query["part"])]
            return self.page([self.render(r, query) for r in rows], query)
        if m := re.fullmatch(r"/api/bom/(\d+)/", path):
            item = self.items.get(int(m.group(1)))
            return (
                missing if item is None else json_response(encode_exact(self.render(item, query)))
            )
        if path == "/api/bom/substitute/":
            rows = [
                self.render_sub(s)
                for s in self.subs.values()
                if s["bom_item"] == int(query["bom_item"])
            ]
            return self.page(rows, query)
        if m := re.fullmatch(r"/api/bom/substitute/(\d+)/", path):
            sub = self.subs.get(int(m.group(1)))
            return (
                missing if sub is None else json_response(json.dumps(self.render_sub(sub)).encode())
            )
        return missing

    @staticmethod
    def page(rows: list[dict[str, Any]], query: dict[str, str]) -> httpx2.Response:
        offset, limit = int(query.get("offset", 0)), int(query["limit"])
        body = {
            "count": len(rows),
            "next": None,
            "previous": None,
            "results": rows[offset : offset + limit],
        }
        return json_response(encode_exact(body))

    @asynccontextmanager
    async def session(self, settings: MakeSettings) -> AsyncIterator[Client]:
        server = create_server(
            settings(INVENTREE_MCP_WRITE_ENABLED="true"), transport=RecordingTransport(self.handler)
        )
        async with Client(InMemoryTransport(server)) as client:
            yield client


async def call(client: Client, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    result = await client.call_tool(tool, args)
    assert result.is_error is False, result.content
    return cast("dict[str, Any]", result.structured_content)


async def plan(client: Client, changes: list[dict[str, Any]]) -> dict[str, Any]:
    return await call(client, "plan_structure_changes", {"changes": changes})


async def apply(client: Client, planned: dict[str, Any], **extra: Any) -> dict[str, Any]:
    args = {"plan_id": planned["plan_id"], "digest": planned["digest"], **extra}
    return await call(client, "apply_write_plan", args)


async def refused(client: Client, changes: list[dict[str, Any]]) -> str:
    result = await client.call_tool("plan_structure_changes", {"changes": changes})
    assert result.is_error is True
    return str(result.content[0].text)  # type: ignore[union-attr]


def required(result: dict[str, Any]) -> dict[tuple[int, str], Decimal]:
    return {
        (c["part_id"], c["kind"]): Decimal(c["required_quantity"]) for c in result["components"]
    }


# ------------------------------------------------------------------------------ queries


async def test_bom_queries(make_settings: MakeSettings) -> None:
    api = BomAPI()
    async with api.session(make_settings) as c:
        bom = await call(c, "list_bom_items", {"part_id": A, "include_substitutes": True})
        assert bom["assembly_flag"] is True
        kinds = {i["component_id"]: i["kind"] for i in bom["items"]}
        assert kinds == {B: "mandatory", C: "mandatory", D: "optional", E: "consumable"}
        with_sub = next(i for i in bom["items"] if i["component_id"] == C)
        assert [s["part_id"] for s in with_sub["substitutes"]] == [D]
        assert with_sub["component"]["name"] == "Resistor"  # no per-part request needed
        assert (await call(c, "get_bom_item", {"bom_item_id": 2}))["reference"] == "R1-R4"
        subs = await call(c, "list_bom_substitutes", {"bom_item_id": 2})
        assert [(s["substitute_id"], s["part_id"]) for s in subs["substitutes"]] == [(50, D)]
        used = await call(c, "where_used", {"part_id": D})
        found = {(u["item"]["assembly_id"], u["relation"]) for u in used["usages"]}
        assert found == {(A, "direct"), (B, "direct")} | {(A, "related")}
        assert used["usages"][0]["assembly"]["name"] in ("Board", "Subboard")
        unknown = await c.call_tool("list_bom_items", {"part_id": 9999})
        assert unknown.is_error is True
    assert api.writes == []


async def test_tree_is_bounded_and_detects_cycles(make_settings: MakeSettings) -> None:
    api = BomAPI()
    async with api.session(make_settings) as c:
        tree = await call(c, "get_bom_tree", {"part_id": A})
        assert [(r["level"], r["item"]["component_id"]) for r in tree["rows"]] == [
            (1, B), (2, C), (2, D), (1, C), (1, D), (1, E),
        ]  # fmt: skip
        assert tree["complete"] is True
        assert tree["assemblies_read"] == 2
        shallow = await call(c, "get_bom_tree", {"part_id": A, "max_depth": 1})
        assert shallow["complete"] is False
        assert shallow["rows"][0]["not_expanded_reason"] == "depth"
        api.add(9, B, A, "1")  # the board now contains itself through the sub-board
        cyclic = await call(c, "get_bom_tree", {"part_id": A, "max_depth": 6})
    assert cyclic["cycles_detected"] is True
    assert cyclic["complete"] is False
    assert any(r["not_expanded_reason"] == "cycle" for r in cyclic["rows"])


async def test_material_requirements(make_settings: MakeSettings) -> None:
    api = BomAPI()
    async with api.session(make_settings) as c:
        single = await call(
            c, "calculate_material_requirements", {"part_id": A, "build_quantity": 10}
        )
        # C: 4 x 10, +10 % attrition, +2 setup = 46; B is taken as a component (2 x 10)
        assert required(single)[(C, "mandatory")] == 46
        assert required(single)[(B, "mandatory")] == 20
        assert (D, "optional") in required(single)
        assert (E, "consumable") in required(single)
        by_part = {x["part_id"]: x for x in single["components"] if x["kind"] == "mandatory"}
        assert by_part[B]["status"] == "shortage"  # 15 available < 20
        assert Decimal(by_part[B]["shortage"]) == 5
        assert single["assessment"] == "shortages_found"

        multi = await call(
            c,
            "calculate_material_requirements",
            {"part_id": A, "build_quantity": 10, "multilevel": True},
        )
        # sub-board built entirely from components: 2 x 10 = 20 boards -> C 60, D 40
        assert required(multi)[(C, "mandatory")] == 106  # 46 + 20 x 3
        assert required(multi)[(D, "optional")] == 10
        assert multi["subassemblies"][0]["part_id"] == B
        assert {x["status"] for x in multi["components"] if x["part_id"] == E} == {"virtual"}
        assert multi["assessment"] == "shortages_found"  # C: 106 required, 70 available

        netted = await call(
            c,
            "calculate_material_requirements",
            {"part_id": A, "build_quantity": 10, "multilevel": True, "use_subassembly_stock": True},
        )
        assert Decimal(netted["subassemblies"][0]["quantity_to_build"]) == 5
        assert required(netted)[(C, "mandatory")] == 61  # 46 + 5 x 3
        assert netted["assessment"] == "no_shortages_in_available_stock"  # 61 <= 70
        for result in (single, multi, netted):
            assert result["caveats"]
            assert result["assessment"] != "feasible"


async def test_unknown_stock_is_insufficient_information(make_settings: MakeSettings) -> None:
    api = BomAPI()
    api.stock = {B: Decimal("1000"), C: Decimal("1000"), D: Decimal("1000"), E: None}
    del api.items[1]  # A: C, D (optional), E (consumable, virtual)
    async with api.session(make_settings) as c:
        ok = await call(c, "calculate_material_requirements", {"part_id": A})
        assert ok["assessment"] == "no_shortages_in_available_stock"
        api.stock[C] = None
        unknown = await call(c, "calculate_material_requirements", {"part_id": A})
    assert unknown["assessment"] == "insufficient_information"


@pytest.mark.parametrize(("part_id", "assessment"), [(L, "no_bom"), (C, "not_an_assembly")])
async def test_empty_material_requirements_assessment(
    make_settings: MakeSettings, part_id: int, assessment: str
) -> None:
    async with BomAPI().session(make_settings) as client:
        result = await call(client, "calculate_material_requirements", {"part_id": part_id})
    assert result["components"] == []
    assert result["subassemblies"] == []
    assert result["complete"] is True
    assert result["incomplete_reasons"] == []
    assert result["assessment"] == assessment


async def test_incomplete_bom_read_cannot_establish_empty_bom(make_settings: MakeSettings) -> None:
    class IncompleteBomAPI(BomAPI):
        def read(self, path: str, query: dict[str, str]) -> httpx2.Response:
            if path == "/api/bom/":
                body: dict[str, Any] = {"count": 1, "next": None, "previous": None, "results": []}
                return json_response(encode_exact(body))
            return super().read(path, query)

    async with IncompleteBomAPI().session(make_settings) as client:
        result = await call(client, "calculate_material_requirements", {"part_id": A})
    assert result["components"] == []
    assert result["complete"] is False
    assert result["assessment"] == "insufficient_information"


async def test_fully_stocked_subassembly_still_counts_as_populated_bom(
    make_settings: MakeSettings,
) -> None:
    api = BomAPI()
    for item_id in (2, 3, 4):
        del api.items[item_id]
    async with api.session(make_settings) as client:
        result = await call(
            client,
            "calculate_material_requirements",
            {"part_id": A, "multilevel": True, "use_subassembly_stock": True},
        )
    assert result["components"] == []
    assert result["subassemblies"][0]["quantity_to_build"] == "0"
    assert result["complete"] is True
    assert result["assessment"] == "no_shortages_in_available_stock"


# ---------------------------------------------------------------------------- BOM writes


async def test_batch_cannot_create_a_bom_cycle(make_settings: MakeSettings) -> None:
    api = BomAPI()
    api.items.clear()
    api.subs.clear()
    async with api.session(make_settings) as client:
        message = await refused(
            client,
            [
                {
                    "action": "bom_item_create",
                    "fields": {"part": A, "sub_part": B, "quantity": "1"},
                },
                {
                    "action": "bom_item_create",
                    "fields": {"part": B, "sub_part": A, "quantity": "1"},
                },
            ],
        )
    assert "[invalid_input]" in message
    assert api.writes == []


async def test_stock_and_bom_changes_share_a_plan(make_settings: MakeSettings) -> None:
    bom_api, stock_api = BomAPI(), StockAPI()

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.startswith("/api/stock/"):
            return stock_api.handler(request)
        return bom_api.handler(request)

    server = create_server(
        make_settings(INVENTREE_MCP_WRITE_ENABLED="true"), transport=RecordingTransport(handler)
    )
    async with Client(InMemoryTransport(server)) as client:
        planned = await plan(
            client,
            [
                {"action": "stock_count", "object_id": 10, "quantity": "8.5"},
                {"action": "bom_item_update", "object_id": 2, "changes": {"quantity": "6"}},
            ],
        )
        result = await apply(client, planned)
    assert result["completed"] is True
    assert [(step["status"], step["verified"]) for step in result["steps"]] == [
        ("updated", True),
        ("updated", True),
    ]
    assert len(stock_api.writes) == len(bom_api.writes) == 1


@pytest.mark.parametrize("apply_tool", ["apply_write_plan", "apply_structure_plan"])
async def test_bom_failure_reports_diagnostics_and_partial_results(
    make_settings: MakeSettings, apply_tool: str
) -> None:
    class DenyingAPI(BomAPI):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            if request.method == "PATCH" and request.url.path == "/api/bom/3/":
                self.writes.append((request.method, request.url.path, None))
                return json_response(
                    b'{"detail":"You do not have permission to perform this action.",'
                    b'"debug":"private"}',
                    403,
                )
            return super().handler(request)

    api = DenyingAPI()
    async with api.session(make_settings) as client:
        planned = await plan(
            client,
            [
                {"action": "bom_item_update", "object_id": 2, "changes": {"note": "first"}},
                {"action": "bom_item_update", "object_id": 3, "changes": {"note": "second"}},
                {"action": "bom_item_update", "object_id": 4, "changes": {"note": "last"}},
            ],
        )
        result = await call(
            client, apply_tool, {"plan_id": planned["plan_id"], "digest": planned["digest"]}
        )
    assert result["completed"] is False
    first, failed, later = result["steps"]
    assert (first["status"], first["verified"]) == ("updated", True)
    assert (failed["status"], failed["action"], failed["object_id"], failed["http_status"]) == (
        "denied",
        "bom_item_update",
        3,
        403,
    )
    assert failed["error_details"] == ["InvenTree denied this action."]
    assert "private" not in str(result)
    assert later["status"] == "not_attempted"


@pytest.mark.parametrize("apply_tool", ["apply_write_plan", "apply_structure_plan"])
async def test_bom_unavailable_readback_is_reported(
    make_settings: MakeSettings, apply_tool: str
) -> None:
    class NoReadbackAPI(BomAPI):
        changed = False

        def handler(self, request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/api/bom/2/":
                if request.method == "GET" and self.changed:
                    return json_response(b'{"detail":"denied"}', 403)
                if request.method == "PATCH":
                    response = super().handler(request)
                    self.changed = True
                    return response
            return super().handler(request)

    api = NoReadbackAPI()
    async with api.session(make_settings) as client:
        planned = await plan(
            client, [{"action": "bom_item_update", "object_id": 2, "changes": {"note": "x"}}]
        )
        result = await call(
            client, apply_tool, {"plan_id": planned["plan_id"], "digest": planned["digest"]}
        )
    assert result["completed"] is False
    assert result["steps"][0]["verified"] is None
    if apply_tool == "apply_write_plan":
        assert result["verification_unavailable"] is True


async def test_create_update_and_delete_bom_items(make_settings: MakeSettings) -> None:
    api = BomAPI()
    async with api.session(make_settings) as c:
        planned = await plan(
            c,
            [
                {
                    "action": "bom_item_create",
                    "fields": {
                        "part": B,
                        "sub_part": E,
                        "quantity": "2.5",
                        "reference": "G1",
                        "optional": True,
                        "note": "glue",
                    },
                },
                {
                    "action": "bom_item_update",
                    "object_id": 2,
                    "changes": {"quantity": "6", "reference": "R1-R6"},
                },
            ],
        )
        assert api.writes == []
        result = await apply(c, planned)
        assert result["completed"] is True
        assert [(s["status"], s["verified"]) for s in result["steps"]] == [
            ("created", True),
            ("updated", True),
        ]
        assert api.writes[0] == (
            "POST",
            "/api/bom/",
            {
                "part": B, "sub_part": E, "quantity": "2.5", "reference": "G1",
                "optional": True, "note": "glue",
            },
        )  # fmt: skip
        assert api.writes[1] == ("PATCH", "/api/bom/2/", {"quantity": "6", "reference": "R1-R6"})

        doomed = await plan(c, [{"action": "bom_item_delete", "object_id": 6}])
        assert doomed["requires_delete_approval"] is True
        assert doomed["steps"][0]["build_dependencies"] == {
            "active_build_ids": [],
            "historical_build_ids": [],
            "complete": True,
        }
        refusal = await c.call_tool(
            "apply_write_plan", {"plan_id": doomed["plan_id"], "digest": doomed["digest"]}
        )
        assert refusal.is_error is True
        gone = await apply(c, doomed, confirm_deletions=True)
    assert [(s["status"], s["verified"]) for s in gone["steps"]] == [("deleted", True)]
    assert 6 not in api.items
    assert api.writes[-1] == ("DELETE", "/api/bom/6/", None)


@pytest.mark.parametrize("historical_lookup", ["complete", "denied", "truncated"])
async def test_bom_delete_plan_reports_build_dependencies(
    make_settings: MakeSettings, historical_lookup: str
) -> None:
    class LinkedBuildsAPI(BomAPI):
        def read(self, path: str, query: dict[str, str]) -> httpx2.Response:
            if path != "/api/build/line/":
                return super().read(path, query)
            assert query["bom_item"] == "6"
            if query["order_outstanding"] == "true":
                return self.page([{"pk": 101, "build": 20, "bom_item": 6}], query)
            assert query["order_outstanding"] == "false"
            if historical_lookup == "denied":
                return json_response(b"{}", 403)
            count = 26 if historical_lookup == "truncated" else 1
            return self.page(
                [{"pk": 102 + i, "build": 21 + i, "bom_item": 6} for i in range(count)], query
            )

    api = LinkedBuildsAPI()
    async with api.session(make_settings) as client:
        planned = await plan(client, [{"action": "bom_item_delete", "object_id": 6}])
    expected_ids = {"complete": [21], "denied": [], "truncated": list(range(21, 46))}
    complete = historical_lookup == "complete"
    assert planned["steps"][0]["build_dependencies"] == {
        "active_build_ids": [20],
        "historical_build_ids": expected_ids[historical_lookup],
        "complete": complete,
    }
    assert "deletes its linked build lines and any allocations" in planned["summary"]
    assert ("Additional affected builds are unknown" in planned["summary"]) is not complete
    assert planned["requires_delete_approval"] is True
    assert api.writes == []


async def test_invalid_bom_changes_are_refused_without_requests(
    make_settings: MakeSettings,
) -> None:
    api = BomAPI()
    bad: list[dict[str, Any]] = [
        {
            "action": "bom_item_create",
            "fields": {"part": C, "sub_part": D, "quantity": "1"},
        },  # C not an assembly
        {
            "action": "bom_item_create",
            "fields": {"part": A, "sub_part": F, "quantity": "1"},
        },  # F not a component
        {
            "action": "bom_item_create",
            "fields": {"part": L, "sub_part": C, "quantity": "1"},
        },  # locked
        {
            "action": "bom_item_create",
            "fields": {"part": A, "sub_part": C, "quantity": "1"},
        },  # duplicate
        {
            "action": "bom_item_create",
            "fields": {"part": A, "sub_part": A, "quantity": "1"},
        },  # itself
        {
            "action": "bom_item_create",
            "fields": {"part": B, "sub_part": A, "quantity": "1"},
        },  # cycle
        {
            "action": "bom_item_create",
            "fields": {"part": B, "sub_part": E, "quantity": "0"},
        },  # quantity
        {
            "action": "bom_item_create",
            "fields": {"part": B, "sub_part": E, "quantity": "1", "attrition": "101"},
        },
        {"action": "bom_item_update", "object_id": 5, "changes": {"sub_part": D}},  # duplicate
        {"action": "bom_item_update", "object_id": 5, "changes": {"sub_part": A}},  # cycle
        {
            "action": "bom_substitute_create",
            "fields": {"bom_item": 2, "part": D},
        },  # already a substitute
        {
            "action": "bom_substitute_create",
            "fields": {"bom_item": 2, "part": C},
        },  # the component itself
        {
            "action": "bom_substitute_create",
            "fields": {"bom_item": 5, "part": A},
        },  # the sub-board uses it: cycle
        {
            "action": "bom_substitute_create",
            "fields": {"bom_item": 2, "part": F},
        },  # not a component
    ]
    strict: list[dict[str, Any]] = [
        {"action": "bom_item_create", "fields": {"part": A, "sub_part": E, "quantity": "1e3"}},
        {
            "action": "bom_item_create",
            "fields": {"part": A, "sub_part": E, "quantity": "1", "validated": True},
        },
        {
            "action": "bom_item_create",
            "fields": {"part": A, "sub_part": E, "quantity": "1", "note": "a\nb"},
        },
    ]
    async with api.session(make_settings) as c:
        for change in bad:
            assert "[invalid_input]" in await refused(c, [change]), change
        for change in strict:
            assert "validation error" in await refused(c, [change]), change
        too_many: list[dict[str, Any]] = [
            {"action": "bom_item_update", "object_id": i, "changes": {"note": "n"}}
            for i in range(1, 7)
        ]
        extra: list[dict[str, Any]] = [
            {"action": "bom_substitute_delete", "object_id": 50},
            {"action": "bom_item_create", "fields": {"part": B, "sub_part": E, "quantity": "1"}},
            {"action": "bom_item_create", "fields": {"part": B, "sub_part": F, "quantity": "1"}},
        ]
        assert "[invalid_input]" in await refused(c, too_many + extra)
    assert api.writes == []


async def test_substitutes_and_stale_state(make_settings: MakeSettings) -> None:
    api = BomAPI()
    async with api.session(make_settings) as c:
        planned = await plan(
            c,
            [
                {"action": "bom_substitute_create", "fields": {"bom_item": 5, "part": E}},
                {"action": "bom_substitute_update", "object_id": 50, "changes": {"part": E}},
            ],
        )
        result = await apply(c, planned)
        assert [(s["status"], s["verified"]) for s in result["steps"]] == [
            ("created", True),
            ("updated", True),
        ]
        assert api.writes == [
            ("POST", "/api/bom/substitute/", {"bom_item": 5, "part": E}),
            ("PATCH", "/api/bom/substitute/50/", {"part": E}),
        ]
        removal = await plan(c, [{"action": "bom_substitute_delete", "object_id": 50}])
        assert removal["requires_delete_approval"] is True
        api.subs[50]["part"] = D  # changed after planning
        stale = await apply(c, removal, confirm_deletions=True)
        assert stale["steps"][0]["status"] == "conflict"
        again = await plan(
            c, [{"action": "bom_item_update", "object_id": 3, "changes": {"note": "x"}}]
        )
        api.ignore_patch = True  # 200 but nothing stored
        unverified = await apply(c, again)
    assert unverified["steps"][0]["verified"] is False
    assert unverified["completed"] is False
    assert 50 in api.subs


async def test_native_inherited_bom_keeps_its_template_owner(make_settings: MakeSettings) -> None:
    class VariantBomAPI(BomAPI):
        def read(self, path: str, query: dict[str, str]) -> httpx2.Response:
            if path == f"/api/part/{B}/":
                payload = part_payload(PARTS[B])
                payload["variant_of"] = A
                return json_response(encode_exact(payload))
            if path == "/api/bom/" and query.get("part") == str(B):
                inherited = {**self.items[4], "inherited": True}
                return self.page(
                    [self.render(item, query) for item in (inherited, self.items[5])], query
                )
            return super().read(path, query)

    api = VariantBomAPI()
    async with api.session(make_settings) as client:
        listed = await call(client, "list_bom_items", {"part_id": B})
    by_owner = {item["assembly_id"]: item["inherited"] for item in listed["items"]}
    assert by_owner == {A: True, B: False}
    assert not api.writes
