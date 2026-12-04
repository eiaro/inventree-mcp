"""Build order management, network-free.

A stateful in-memory InvenTree serves build orders, lines, allocations and stock, so the read
tools, validation, status transitions, allocation, outputs, completion, read-compare,
read-back and uncertain outcomes run through the real tools.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any, cast
from urllib.parse import parse_qs

import httpx2
import pytest
from mcp import Client

from inventree_mcp.write.endpoints import MutationEndpoint

from .helpers import json_response
from .part_fixtures import encode_exact, part, part_payload
from .test_stock_management import StockAPI, response
from .test_structure_management import MakeSettings, binding

pytestmark = pytest.mark.anyio

ASM, C1, C2, TRACKED, PLAIN = 701, 702, 703, 704, 705
PARTS = {
    ASM: part(ASM, "Board", None, assembly=True, component=True, IPN="BOARD"),
    C1: part(C1, "Resistor", None, component=True, IPN="R-10K"),
    C2: part(C2, "Capacitor", None, component=True, IPN="C-100N"),
    TRACKED: part(TRACKED, "Chip", None, component=True, trackable=True),
    PLAIN: part(PLAIN, "Cable", None, component=True),
}


def stock_row(api: StockAPI, pk: int, part_id: int, quantity: float, **extra: Any) -> None:
    api.items[pk] = {**api.row(pk), "part": part_id, "quantity": quantity, "allocated": 0}
    api.items[pk].update({"build": None, **extra})


class BuildAPI(StockAPI):
    """Build 1 (pending, 10 x Board) has lines for C1 (20 required), C2 (5 required, 3 in
    stock) and an optional tracked line."""

    def __init__(self) -> None:
        super().__init__()
        self.items.clear()
        stock_row(self, 90, C1, 50.0)
        stock_row(self, 91, C2, 3.0)
        stock_row(self, 92, C1, 5.0, location=1, consumed_by=1)
        self.builds: dict[int, dict[str, Any]] = {}
        self.lines: dict[int, dict[str, Any]] = {}
        self.next_pk = 200
        self.async_finish = False
        self.task_detail: dict[str, Any] = {"task_id": "t1", "exists": True, "pending": False}
        # Background worker emulation: build detail reads that still show the old state.
        self.defer: int | None = None
        self.task: Any = None
        self.countdown = 0
        self.build_reads = 0
        self.ignore_actions = False
        self.build(1, "BO-0001", 10)
        self.line(11, 1, C1, 20)
        self.line(12, 1, C2, 5)
        self.line(13, 1, TRACKED, 10, optional=True, trackable=True)

    def build(self, pk: int, reference: str, quantity: int, status: int = 10) -> None:
        self.builds[pk] = {
            "pk": pk, "reference": reference, "title": "", "part": ASM, "part_name": "Board",
            "quantity": quantity, "completed": 0, "status": status, "status_custom_key": None,
            "overdue": False, "creation_date": "2026-12-01", "start_date": None,
            "target_date": None, "completion_date": None, "batch": None, "destination": None,
            "parent": None, "sales_order": None, "take_from": None, "project_code": None,
            "responsible": None, "issued_by": None, "priority": 0, "external": False,
            "link": "",
        }  # fmt: skip

    def line(self, pk: int, build: int, part_id: int, quantity: int, **flags: Any) -> None:
        self.lines[pk] = {
            "pk": pk, "build": build, "bom_item": pk + 1000, "part": part_id,
            "quantity": quantity, "consumed": 0, "allocated": 0, "reference": f"R{pk}",
            "consumable": False, "optional": False, "testable": False, "trackable": False,
            "inherited": False, "allow_variants": False, "available_variant_stock": 0,
            "available_substitute_stock": 0, "external_stock": 0, "on_order": 0,
            "in_production": 0, **flags,
        }  # fmt: skip

    def render_build(self, row: dict[str, Any]) -> dict[str, Any]:
        return {**row, "part_detail": {"pk": row["part"], "name": "Board", "IPN": "BOARD"}}

    def render_line(self, row: dict[str, Any], query: dict[str, str]) -> dict[str, Any]:
        stock = sum(
            Decimal(str(i["quantity"])) - Decimal(str(i["allocated"]))
            for i in self.items.values()
            if i["part"] == row["part"] and i["in_stock"] and not i["is_building"]
        )
        out = {**row, "available_stock": float(stock)}
        out["part_detail"] = {"pk": row["part"], "name": PARTS[row["part"]]["name"], "IPN": None}
        if "allocations" in query:
            out["allocations"] = []
        return out

    @staticmethod
    def page(rows: list[dict[str, Any]], query: dict[str, str]) -> httpx2.Response:
        offset, limit = int(query.get("offset", 0)), int(query["limit"])
        window = rows[offset : offset + limit]
        return json_response(
            encode_exact({"count": len(rows), "next": None, "previous": None, "results": window})
        )

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        query = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        if request.method == "GET":
            if m := re.fullmatch(r"/api/part/(\d+)/", path):
                pk = int(m.group(1))
                if pk in PARTS:
                    return json_response(encode_exact(part_payload(PARTS[pk])))
            if path == "/api/build/":
                rows = [
                    r
                    for r in self.builds.values()
                    if all(
                        str(r[k]).lower() == query[k].lower()
                        for k in ("reference", "part", "status")
                        if k in query
                    )
                ]
                return self.page([self.render_build(r) for r in rows], query)
            if m := re.fullmatch(r"/api/build/(\d+)/", path):
                self.build_reads += 1
                if self.task is not None:
                    self.countdown -= 1
                    if self.countdown < 0:
                        self.task, task = None, self.task
                        task()
                row = self.builds.get(int(m.group(1)))
                return response(self.render_build(row)) if row else response({}, 404)
            if path == "/api/build/line/":
                rows = [r for r in self.lines.values() if r["build"] == int(query["build"])]
                return self.page([self.render_line(r, query) for r in rows], query)
            if path == "/api/build/item/":
                return self.page([], query)
            if path == "/api/stock/" and ("build" in query or "consumed_by" in query):
                key = "build" if "build" in query else "consumed_by"
                rows = [
                    self.item_payload(r)
                    for r in self.items.values()
                    if str(r.get(key)) == query[key]
                ]
                return self.page(rows, query)
            return super().handler(request)
        if not path.startswith("/api/build/"):
            return super().handler(request)
        body = json.loads(request.content) if request.content else None
        self.writes.append((request.method, path, body))
        if self.timeout:
            raise httpx2.ReadTimeout("synthetic uncertain outcome")
        return self.write(request.method, path, body)

    def write(self, method: str, path: str, body: Any) -> httpx2.Response:
        if path == "/api/build/":
            pk = self.next_pk
            self.next_pk += 1
            self.build(pk, body["reference"], body["quantity"])
            self.builds[pk].update({k: v for k, v in body.items() if k not in ("part",)})
            self.builds[pk]["part"] = body["part"]
            return response({"pk": pk}, 201)
        match = re.fullmatch(r"/api/build/(\d+)/(?:([a-z-]+)/)?", path)
        assert match, path
        build = self.builds[int(match.group(1))]
        action = match.group(2)
        if action is None:
            build.update(body)
            return response({})
        if self.ignore_actions:
            return response({} if action in ("issue", "hold") else (body or {}), 201)
        done = getattr(self, f"do_{action.replace('-', '_')}")(build, body)
        if isinstance(done, httpx2.Response):
            return done
        if action == "complete":
            return response(self.task_detail, 200)
        return response(body or {}, 201)

    def do_issue(self, build: dict[str, Any], body: Any) -> None:
        build["status"] = 20

    def do_hold(self, build: dict[str, Any], body: Any) -> None:
        build["status"] = 25

    def do_cancel(self, build: dict[str, Any], body: Any) -> None:
        def done() -> None:
            build["status"] = 30

        if self.defer is None:
            done()
        else:
            self.task, self.countdown = done, self.defer

    def do_finish(self, build: dict[str, Any], body: Any) -> None:
        if self.async_finish:
            return  # InvenTree's worker has not finished yet
        build["status"] = 40
        for line in self.lines.values():
            if line["build"] == build["pk"]:
                line["consumed"] += line["allocated"]
                line["allocated"] = 0

    def do_allocate(self, build: dict[str, Any], body: Any) -> None:
        for item in body["items"]:
            amount = float(item["quantity"])
            self.lines[item["build_line"]]["allocated"] += amount
            self.items[item["stock_item"]]["allocated"] += amount

    def do_unallocate(self, build: dict[str, Any], body: Any) -> None:
        self.lines[body["build_line"]]["allocated"] = 0

    def do_create_output(self, build: dict[str, Any], body: Any) -> httpx2.Response:
        pk = self.next_pk
        self.next_pk += 1
        stock_row(
            self, pk, ASM, float(body["quantity"]), is_building=True, build=build["pk"],
            batch=body.get("batch_code"),
        )  # fmt: skip
        self.items[pk]["location"] = body.get("location", 1)
        self.last_output = pk
        return response([{"pk": pk}], 201)

    def do_complete(self, build: dict[str, Any], body: Any) -> None:
        item = body["outputs"][0]
        row = self.items[item["output"]]
        amount = float(item["quantity"])
        build["completed"] += int(amount)
        if amount == row["quantity"]:
            row["is_building"] = False
            row["location"] = body["location"]
        else:
            row["quantity"] -= amount
            pk = self.next_pk
            self.next_pk += 1
            stock_row(self, pk, ASM, amount, build=build["pk"], location=body["location"])


async def call(client: Client, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    result = await client.call_tool(tool, args)
    assert result.is_error is False, result.content
    return cast("dict[str, Any]", result.structured_content)


async def plan(client: Client, changes: list[dict[str, Any]]) -> dict[str, Any]:
    return await call(client, "plan_structure_changes", {"changes": changes})


async def refused(client: Client, changes: list[dict[str, Any]]) -> str:
    result = await client.call_tool("plan_structure_changes", {"changes": changes})
    assert result.is_error is True
    return str(result.content[0].text)  # type: ignore[union-attr]


async def apply(client: Client, planned: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return await call(client, "apply_write_plan", {**binding(planned), **extra})


async def run(client: Client, change: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """Plan one change and apply it; return the one step outcome."""
    result = await apply(client, await plan(client, [change]), **extra)
    return cast("dict[str, Any]", result["steps"][0])


# ------------------------------------------------------------------------------ queries


async def test_build_queries(make_settings: MakeSettings) -> None:
    api = BuildAPI()
    api.build(2, "BO-0002", 3, status=40)
    stock_row(api, 95, ASM, 3.0, build=2)
    async with api.session(make_settings) as c:
        listed = await call(c, "list_build_orders", {})
        assert [b["reference"] for b in listed["items"]] == ["BO-0001", "BO-0002"]
        assert listed["items"][0]["status"] == "pending"
        done = await call(c, "list_build_orders", {"status": 40})
        assert [b["build_id"] for b in done["items"]] == [2]
        detail = await call(c, "get_build_order", {"build_id": 1})
        assert (detail["quantity"], detail["completed"], detail["part_ipn"]) == ("10", "0", "BOARD")
        lines = await call(c, "get_build_lines", {"build_id": 1})
        by_part = {x["part_id"]: x for x in lines["lines"]}
        assert Decimal(by_part[C1]["unallocated"]) == 20
        assert Decimal(by_part[C1]["shortfall"]) == 0  # 55 available (50 + 5), nothing allocated
        assert Decimal(by_part[C2]["shortfall"]) == 2  # 5 required, 3 available
        assert by_part[TRACKED]["kind"] == "optional"
        req = lines["requirements"]
        assert (req["mandatory_lines"], req["optional_lines"]) == (2, 1)
        assert req["mandatory_lines_short"] == 1
        assert req["assessment"] == "shortages_found"
        assert "not a statement that the build can be completed" in " ".join(req["caveats"])
        outputs = await call(c, "list_build_stock", {"build_id": 2})
        assert [i["stock_item_id"] for i in outputs["items"]] == [95]
        consumed = await call(c, "list_build_stock", {"build_id": 1, "kind": "consumed"})
        assert [i["stock_item_id"] for i in consumed["items"]] == [92]
        allocations = await call(c, "list_build_allocations", {"build_id": 1})
        assert allocations["allocations"] == []
        unknown = await c.call_tool("get_build_order", {"build_id": 999})
        assert unknown.is_error is True
    assert api.writes == []


# --------------------------------------------------------------------- create and update


async def test_empty_historical_build_lines_are_insufficient(make_settings: MakeSettings) -> None:
    api = BuildAPI()
    api.build(2, "BO-0002", 3, status=30)
    async with api.session(make_settings) as client:
        result = await call(client, "get_build_lines", {"build_id": 2})
    assert result["retrieval"]["complete"] is True
    assert result["lines"] == []
    assert result["requirements"]["assessment"] == "insufficient_information"


async def test_create_and_update(make_settings: MakeSettings) -> None:
    api = BuildAPI()
    new = {"part": ASM, "reference": "BO-0100", "quantity": 4, "target_date": "2026-12-24"}
    async with api.session(make_settings) as c:
        for bad, expected in (
            ({**new, "reference": "bo-0001"}, "invalid_input"),  # duplicate (case-insensitive)
            ({**new, "part": PLAIN}, "invalid_input"),  # not an assembly
            ({**new, "start_date": "2027-01-01"}, "invalid_input"),  # after the target date
            ({**new, "destination": 4}, "invalid_input"),  # structural location
            ({**new, "quantity": 0}, "validation error"),
            ({**new, "status": 20}, "validation error"),  # status is never writable
        ):
            assert expected in await refused(c, [{"action": "build_create", "fields": bad}])
        assert api.writes == []
        step = await run(c, {"action": "build_create", "fields": new})
        assert (step["status"], step["verified"], step["object_id"]) == ("created", True, 200)
        assert step["build"]["quantity"] == "4"
        assert api.writes == [("POST", "/api/build/", new)]
        too_low = {"action": "build_update", "object_id": 200, "changes": {"quantity": 1}}
        assert (await run(c, too_low))["verified"] is True  # nothing completed yet
        api.builds[200]["completed"] = 3
        assert "invalid_input" in await refused(c, [too_low])
        ok = {"action": "build_update", "object_id": 1, "changes": {"title": "Run", "priority": 2}}
        step = await run(c, ok)
        assert (step["status"], step["verified"]) == ("updated", True)
        assert api.builds[1]["title"] == "Run"
        # state changed after planning: nothing is sent
        planned = await plan(c, [ok])
        api.builds[1]["target_date"] = "2026-12-31"
        before = len(api.writes)
        outcome = (await apply(c, planned))["steps"][0]
        assert outcome["status"] == "conflict"
        assert len(api.writes) == before


# ------------------------------------------------------------------------ transitions


async def test_status_transitions_are_validated(make_settings: MakeSettings) -> None:
    api = BuildAPI()
    api.build(2, "BO-0002", 3, status=40)
    api.build(3, "BO-0003", 3, status=30)
    async with api.session(make_settings) as c:
        for action, build in (
            ("build_hold", 2), ("build_issue", 2), ("build_cancel", 2), ("build_finish", 1),
            ("build_issue", 3), ("build_hold", 3), ("build_finish", 3),
        ):  # fmt: skip
            assert "invalid_input" in await refused(c, [{"action": action, "object_id": build}])
        assert api.writes == []
        steps = [
            await run(c, {"action": "build_issue", "object_id": 1}),
            await run(c, {"action": "build_hold", "object_id": 1}),
            await run(c, {"action": "build_issue", "object_id": 1}),
        ]
        assert [s["build"]["status_code"] for s in steps] == [20, 25, 20]
        assert all(s["verified"] and s["status"] == "updated" for s in steps)
        assert [w[1] for w in api.writes] == [
            "/api/build/1/issue/", "/api/build/1/hold/", "/api/build/1/issue/",
        ]  # fmt: skip
        assert all(w[2] is None for w in api.writes)
        # InvenTree ignored the action: reported, not retried
        api.ignore_actions = True
        planned = await plan(c, [{"action": "build_hold", "object_id": 1}])
        result = await apply(c, planned)
    assert result["completed"] is False
    assert result["steps"][0]["verified"] is False
    assert len(api.writes) == 4


async def test_cancel_with_removal_needs_deletion_confirmation(make_settings: MakeSettings) -> None:
    api = BuildAPI()
    async with api.session(make_settings) as c:
        plain = await plan(c, [{"action": "build_cancel", "object_id": 1}])
        assert plain["requires_delete_approval"] is False
        assert "cannot be undone" in plain["summary"]
        removal = await plan(
            c, [{"action": "build_cancel", "object_id": 1, "remove_allocated_stock": True}]
        )
        assert removal["requires_delete_approval"] is True
        denied = await c.call_tool("apply_write_plan", binding(removal))
        assert denied.is_error is True
        assert api.writes == []
        result = await apply(c, removal, confirm_deletions=True)
    assert result["steps"][0]["build"]["status_code"] == 30
    assert api.writes[0][2] == {"remove_allocated_stock": True, "remove_incomplete_outputs": False}


# ------------------------------------------------------------------------- allocation


async def test_allocation_and_deallocation(make_settings: MakeSettings) -> None:
    api = BuildAPI()
    async with api.session(make_settings) as c:
        base = {"action": "build_allocate", "object_id": 1}
        good = {"build_line": 11, "stock_item": 90, "quantity": "12.5"}
        for bad in (
            [{**good, "quantity": "25"}],  # beyond the line's requirement (20)
            [{**good, "stock_item": 91}],  # stock of another part
            [{**good, "build_line": 13}],  # tracked line
            [{**good, "build_line": 99}],  # not a line of this build
            [good, good],  # the same pair twice
            [{**good, "quantity": "0"}],
        ):
            assert "invalid_input" in await refused(c, [{**base, "allocations": bad}])
        stock_row(api, 96, C1, 4.0)
        too_much = [{"build_line": 11, "stock_item": 96, "quantity": "5"}]
        assert "invalid_input" in await refused(c, [{**base, "allocations": too_much}])
        assert api.writes == []
        step = await run(c, {**base, "allocations": [good]})
        assert (step["status"], step["verified"]) == ("updated", True)
        assert api.writes[0] == ("POST", "/api/build/1/allocate/", {"items": [good]})
        assert api.lines[11]["allocated"] == 12.5
        # only the 7.5 still required can be allocated
        assert "invalid_input" in await refused(
            c, [{**base, "allocations": [{**good, "quantity": "8"}]}]
        )
        undone = await run(c, {"action": "build_unallocate", "object_id": 1, "build_line": 11})
        assert undone["verified"] is True
        assert api.writes[-1] == ("POST", "/api/build/1/unallocate/", {"build_line": 11})
        assert "invalid_input" in await refused(
            c, [{"action": "build_unallocate", "object_id": 1, "build_line": 11}]
        )  # nothing left to deallocate
        api.ignore_actions = True
        result = await apply(c, await plan(c, [{**base, "allocations": [good]}]))
    assert result["completed"] is False  # the allocation did not appear: not verified
    assert result["steps"][0]["verified"] is False


# ----------------------------------------------------------- outputs and completion


@pytest.mark.parametrize("status", [10, 20, 25, 40])
async def test_build_order_delete_requires_cancelled(
    make_settings: MakeSettings, status: int
) -> None:
    api = BuildAPI()
    api.builds[1]["status"] = status
    async with api.session(make_settings) as client:
        error = await refused(client, [{"action": "build_order_delete", "object_id": 1}])
    assert "must be cancelled before permanent deletion" in error
    assert api.writes == []


@pytest.mark.parametrize(
    ("scenario", "status", "verified"),
    [
        ("deleted", "deleted", True),
        ("partial_preview", "deleted", True),
        ("retained", "deleted", False),
        ("denied", "denied", None),
        ("dependency_changed", "conflict", None),
        ("status_changed", "conflict", None),
    ],
)
async def test_build_order_delete_preview_and_verification(
    make_settings: MakeSettings, scenario: str, status: str, verified: bool | None
) -> None:
    class DeleteAPI(BuildAPI):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            path, query = request.url.path, dict(request.url.params)
            if request.method == "GET" and path == "/api/build/item/":
                assert query == {"build": "1", "limit": "25", "offset": "0"}
                count = 26 if scenario == "partial_preview" else 1
                return self.page([{"pk": 70 + i, "build": 1} for i in range(count)], query)
            if request.method == "GET" and path == "/api/build/" and "parent" in query:
                assert query == {"parent": "1", "limit": "25", "offset": "0"}
                return self.page([{"pk": 2, "parent": 1}], query)
            if (
                request.method == "GET"
                and path == "/api/stock/"
                and "consumed_by" in query
                and scenario == "partial_preview"
            ):
                return response({}, 403)
            return super().handler(request)

        def write(self, method: str, path: str, body: Any) -> httpx2.Response:
            assert (method, path, body) == ("DELETE", "/api/build/1/", None)
            assert self.builds[1]["status"] == 30
            if scenario == "denied":
                return response({}, 403)
            if scenario != "retained":
                del self.builds[1]
            return httpx2.Response(204)

    api = DeleteAPI()
    api.builds[1]["status"] = 30
    stock_row(api, 95, ASM, 1, build=1, is_building=True)
    partial = scenario == "partial_preview"
    async with api.session(make_settings) as client:
        planned = await plan(client, [{"action": "build_order_delete", "object_id": 1}])
        before = planned["steps"][0]["before"]
        assert before["status"] == 30
        assert before["build_lines_ids"] == "11,12,13"
        assert before["allocations_ids"] == (
            ",".join(str(pk) for pk in range(70, 95)) if partial else "70"
        )
        assert before["allocations_reported_count"] == (26 if partial else 1)
        assert before["allocations_complete"] is not partial
        assert before["outputs_ids"] == "95"
        assert before["consumed_stock_ids"] == (None if partial else "92")
        assert before["consumed_stock_complete"] is not partial
        assert before["child_builds_ids"] == "2"
        assert "allocations and consumed stock" in planned["summary"]
        assert "parent link on child builds" in planned["summary"]
        assert ("dependency lookup was incomplete" in planned["summary"]) is partial
        assert planned["requires_delete_approval"] is True

        denied = await client.call_tool("apply_write_plan", binding(planned))
        assert denied.is_error
        assert api.writes == []
        if scenario == "dependency_changed":
            stock_row(api, 96, ASM, 1, build=1, is_building=True)
        elif scenario == "status_changed":
            api.builds[1]["status"] = 20

        applied = await apply(client, planned, confirm_deletions=True)
    assert applied["completed"] is (verified is True)
    assert (applied["steps"][0]["status"], applied["steps"][0]["verified"]) == (status, verified)
    assert api.writes == ([] if status == "conflict" else [("DELETE", "/api/build/1/", None)])


async def test_outputs_and_completion(make_settings: MakeSettings) -> None:
    api = BuildAPI()
    api.lines.pop(13)  # no tracked line: outputs are in scope
    async with api.session(make_settings) as c:
        output = {"action": "build_output_create", "object_id": 1, "quantity": "10"}
        assert "invalid_input" in await refused(c, [output])  # still pending
        await run(c, {"action": "build_issue", "object_id": 1})
        assert "validation error" in await refused(c, [{**output, "quantity": "2.5"}])
        assert "remaining capacity of 10" in await refused(c, [{**output, "quantity": "11"}])
        planned = await plan(c, [{**output, "quantity": "5"}])
        created = await run(c, {**output, "batch_code": "B1", "location": 2})
        assert (await apply(c, planned))["steps"][0]["status"] == "conflict"
        assert "remaining capacity of 0" in await refused(c, [output])
        assert (created["status"], created["verified"], created["object_id"]) == (
            "created", True, 1,
        )  # fmt: skip
        out_id = created["build"]["output_id"]
        assert api.writes[-1][2] == {"quantity": "10", "batch_code": "B1", "location": 2}
        complete = {
            "action": "build_output_complete", "object_id": 1, "output": out_id,
            "quantity": "4", "location": 2,
        }  # fmt: skip
        assert "invalid_input" in await refused(c, [{**complete, "quantity": "11"}])
        assert "invalid_input" in await refused(c, [{**complete, "location": 4}])
        partial = await run(c, complete)
        assert (partial["status"], partial["verified"]) == ("updated", True)
        assert partial["build"]["completed"] == "4"
        assert api.writes[-1][2] == {
            "outputs": [{"output": out_id, "quantity": "4"}],
            "location": 2,
            "status_custom_key": 10,
            "accept_incomplete_allocation": False,
            "notes": "",
        }
        # finishing needs every output: native checks stay authoritative
        finish = {"action": "build_finish", "object_id": 1}
        assert "invalid_input" in await refused(c, [finish])
        rest = await run(c, {**complete, "quantity": "6"})
        assert rest["build"]["completed"] == "10"
        assert rest["verified"] is True
        assert "remaining capacity of 0" in await refused(c, [output])
        assert "build line 11 needs 20 more allocated" in await refused(c, [finish])
        api.lines[11].update(allocated=12, consumed=8)
        api.lines[12].update(allocated=5)
        planned = await plan(c, [finish])
        api.lines[12]["allocated"] = 4
        assert (await apply(c, planned))["steps"][0]["status"] == "conflict"
        api.lines[12]["allocated"] = 5
        done = await run(c, finish)
        assert (done["status"], done["verified"], done["build"]["status_code"]) == (
            "updated", True, 40,
        )  # fmt: skip
        assert api.writes[-1][1:] == (
            "/api/build/1/finish/",
            {
                "accept_overallocated": "reject",
                "accept_unallocated": False,
                "accept_incomplete": False,
            },
        )
        outputs = await call(c, "list_build_stock", {"build_id": 1})
        assert sorted(Decimal(i["quantity"]) for i in outputs["items"]) == [4, 6]
        assert not any(i["is_building"] for i in outputs["items"])


async def test_oversized_existing_output_can_only_complete_remaining_quantity(
    make_settings: MakeSettings,
) -> None:
    api = BuildAPI()
    api.builds[1].update(status=20, completed=9)
    stock_row(api, 95, ASM, 2, build=1, is_building=True)
    async with api.session(make_settings) as c:
        complete = {
            "action": "build_output_complete",
            "object_id": 1,
            "output": 95,
            "quantity": "2",
            "location": 2,
        }
        assert "remaining build quantity of 1" in await refused(c, [complete])
        planned = await plan(c, [{**complete, "quantity": "1"}])
        api.builds[1]["completed"] = 10
        assert (await apply(c, planned))["steps"][0]["status"] == "conflict"
        assert api.writes == []
        api.builds[1]["completed"] = 9
        assert (await run(c, {**complete, "quantity": "1"}))["verified"]


async def test_finish_can_explicitly_accept_unallocated_stock(make_settings: MakeSettings) -> None:
    api = BuildAPI()
    api.builds[1].update(status=20, completed=10)
    async with api.session(make_settings) as c:
        result = await run(
            c,
            {
                "action": "build_finish",
                "object_id": 1,
                "accept_unallocated": True,
            },
        )
    assert result["verified"]
    assert api.writes[-1][2]["accept_unallocated"] is True


@pytest.fixture
def no_recheck_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    from inventree_mcp.write import builds

    monkeypatch.setattr(builds, "RECHECK_DELAY_SECONDS", 0.0)


@pytest.mark.usefixtures("no_recheck_delay")
async def test_background_completion_is_pending_then_verified_without_resending(
    make_settings: MakeSettings,
) -> None:
    api = BuildAPI()
    api.builds[1].update(status=20, completed=10)
    api.lines[11]["allocated"] = 20
    api.lines[12]["allocated"] = 5
    api.async_finish = True
    async with api.session(make_settings) as c:
        planned = await plan(c, [{"action": "build_finish", "object_id": 1}])
        assert "background" in planned["summary"]
        result = await apply(c, planned)
        step = result["steps"][0]
        assert (step["status"], step["verified"], step["verification_pending"]) == (
            "updated", None, True,
        )  # fmt: skip
        assert step["build"]["status_code"] == 20
        assert result["completed"] is False
        assert result["verification_pending"] is True
        assert result["verification_unavailable"] is False  # pending is not a read failure
        assert api.build_reads == 3 + 2  # plan + apply snapshot, then one read and two rechecks
        reads = api.build_reads

        still = await call(c, "verify_write_outcome", binding(planned))
        assert still["all_verified"] is False
        assert still["steps"][0]["verification_pending"] is True
        assert api.build_reads == reads + 1  # one read per call: no polling

        api.builds[1]["status"] = 40  # InvenTree's worker finished
        for line in api.lines.values():
            line["consumed"], line["allocated"] = line["allocated"], 0
        done = await call(c, "verify_write_outcome", binding(planned))
        assert done["all_verified"] is True
        assert done["steps"][0]["verified"] is True
        assert done["steps"][0]["verification_pending"] is False
        assert done["steps"][0]["build"]["status_code"] == 40

        again = await c.call_tool("verify_write_outcome", binding(planned))
        assert again.is_error is True  # resolved: nothing left to verify
    assert len(api.writes) == 1  # the mutation was never sent again


@pytest.mark.usefixtures("no_recheck_delay")
@pytest.mark.parametrize(("defer", "pending"), [(0, False), (1, False), (2, False), (3, True)])
async def test_bounded_recheck_during_apply(
    make_settings: MakeSettings, defer: int, pending: bool
) -> None:
    api = BuildAPI()
    api.defer = defer  # build reads after the cancel that still show the old status
    async with api.session(make_settings) as c:
        result = await apply(c, await plan(c, [{"action": "build_cancel", "object_id": 1}]))
    step = result["steps"][0]
    assert step["verification_pending"] is pending
    assert step["verified"] is (None if pending else True)
    assert result["completed"] is not pending
    assert len(api.writes) == 1


@pytest.mark.usefixtures("no_recheck_delay")
async def test_finished_task_without_effect_is_a_genuine_failure(
    make_settings: MakeSettings,
) -> None:
    api = BuildAPI()
    api.lines.pop(13)
    async with api.session(make_settings) as c:
        await run(c, {"action": "build_issue", "object_id": 1})
        created = await run(c, {"action": "build_output_create", "object_id": 1, "quantity": "10"})
        api.do_complete = lambda build, body: None  # type: ignore[method-assign]
        api.task_detail = {"task_id": "t1", "exists": True, "complete": True, "success": False}
        complete = {
            "action": "build_output_complete", "object_id": 1,
            "output": created["build"]["output_id"], "quantity": "10", "location": 2,
        }  # fmt: skip
        step = await run(c, complete)
    assert (step["status"], step["verified"], step["verification_pending"]) == (
        "updated", False, False,
    )  # fmt: skip


async def test_verify_requires_a_pending_plan(make_settings: MakeSettings) -> None:
    api = BuildAPI()
    async with api.session(make_settings) as c:
        planned = await plan(c, [{"action": "build_issue", "object_id": 1}])
        await apply(c, planned)
        result = await c.call_tool("verify_write_outcome", binding(planned))
    assert result.is_error is True  # verified at apply time: nothing is pending
    assert len(api.writes) == 1


async def pending_finish(c: Client, api: BuildAPI) -> dict[str, Any]:
    """Plan and apply a build finish whose background task has not run yet."""
    api.builds[1].update(status=20, completed=10)
    api.lines[11]["allocated"] = 20
    api.lines[12]["allocated"] = 5
    api.async_finish = True
    planned = await plan(c, [{"action": "build_finish", "object_id": 1}])
    assert (await apply(c, planned))["verification_pending"] is True
    return planned


async def verify_refused(c: Client, args: dict[str, Any]) -> str:
    result = await c.call_tool("verify_write_outcome", args)
    assert result.is_error is True
    return str(result.content[0].text)  # type: ignore[union-attr]


@pytest.mark.usefixtures("no_recheck_delay")
async def test_pending_outcome_resolving_without_effect_is_verified_false(
    make_settings: MakeSettings,
) -> None:
    api = BuildAPI()
    async with api.session(make_settings) as c:
        planned = await pending_finish(c, api)
        api.builds[1]["status"] = 25  # the worker ended without completing the build
        result = await call(c, "verify_write_outcome", binding(planned))
        step = result["steps"][0]
        assert (step["verified"], step["verification_pending"]) == (False, False)
        assert step["build"]["status_code"] == 25
        assert result["all_verified"] is False
        # A genuine mismatch is final: the record is resolved, not kept as pending.
        assert "no pending verification" in await verify_refused(c, binding(planned))
    assert len(api.writes) == 1


@pytest.mark.usefixtures("no_recheck_delay")
async def test_completed_status_with_remaining_allocations_is_verified_false(
    make_settings: MakeSettings,
) -> None:
    api = BuildAPI()
    async with api.session(make_settings) as c:
        planned = await pending_finish(c, api)
        api.builds[1]["status"] = 40  # complete, but the allocations were not consumed
        result = await call(c, "verify_write_outcome", binding(planned))
    assert (result["steps"][0]["verified"], result["steps"][0]["verification_pending"]) == (
        False, False,
    )  # fmt: skip
    assert len(api.writes) == 1


@pytest.mark.usefixtures("no_recheck_delay")
async def test_consecutive_follow_up_calls_stay_pending_without_resending(
    make_settings: MakeSettings,
) -> None:
    api = BuildAPI()
    async with api.session(make_settings) as c:
        planned = await pending_finish(c, api)
        for _ in range(4):
            reads = api.build_reads
            result = await call(c, "verify_write_outcome", binding(planned))
            step = result["steps"][0]
            assert (step["verified"], step["verification_pending"]) == (None, True)
            assert result["all_verified"] is False
            assert api.build_reads == reads + 1  # one read per call, no rechecks or polling
        api.builds[1]["status"] = 40
        for line in api.lines.values():
            line["consumed"], line["allocated"] = line["allocated"], 0
        assert (await call(c, "verify_write_outcome", binding(planned)))["all_verified"] is True
    assert len(api.writes) == 1
    assert all(method == "POST" for method, _, _ in api.writes)


@pytest.mark.usefixtures("no_recheck_delay")
async def test_pending_verification_records_expire(
    make_settings: MakeSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inventree_mcp import server
    from inventree_mcp.write.plans import PENDING_TTL_SECONDS, PlanStores

    now = [1000.0]
    monkeypatch.setattr(server, "PlanStores", lambda: PlanStores(clock=lambda: now[0]))
    api = BuildAPI()
    async with api.session(make_settings) as c:
        planned = await pending_finish(c, api)
        now[0] += PENDING_TTL_SECONDS - 1
        still = await call(c, "verify_write_outcome", binding(planned))
        assert still["steps"][0]["verification_pending"] is True
        now[0] += 2  # past the retention period
        api.builds[1]["status"] = 40
        reads = api.build_reads
        assert "no pending verification" in await verify_refused(c, binding(planned))
        assert api.build_reads == reads  # an expired record reads nothing
    assert len(api.writes) == 1


@pytest.mark.usefixtures("no_recheck_delay")
async def test_verify_refuses_unknown_plans_and_wrong_digests(
    make_settings: MakeSettings,
) -> None:
    api = BuildAPI()
    async with api.session(make_settings) as c:
        planned = await pending_finish(c, api)
        reads = api.build_reads
        unknown = {"plan_id": "A" * 16, "digest": planned["digest"]}
        assert "no pending verification" in await verify_refused(c, unknown)
        wrong = {**binding(planned), "digest": "sha256:" + "0" * 64}
        assert wrong["digest"] != planned["digest"]
        assert "no pending verification" in await verify_refused(c, wrong)
        assert api.build_reads == reads  # refused before any read
        # A wrong digest neither consumes nor alters the record.
        result = await call(c, "verify_write_outcome", binding(planned))
        assert result["steps"][0]["verification_pending"] is True
    assert len(api.writes) == 1


# ------------------------------------------------------------------- plan rules


def issue(pk: int) -> dict[str, Any]:
    return {"action": "build_issue", "object_id": pk}


async def test_plan_limits_and_uncertain_outcomes(make_settings: MakeSettings) -> None:
    api = BuildAPI()
    api.build(2, "BO-0002", 3)
    api.build(3, "BO-0003", 3)
    async with api.session(make_settings) as c:
        assert "invalid_input" in await refused(
            c, [issue(1), {"action": "build_cancel", "object_id": 1}]
        )
        assert "invalid_input" in await refused(c, [issue(1), issue(2), issue(3)])
        planned = await plan(c, [issue(1), issue(2)])
        assert [s["change"]["action"] for s in planned["steps"]] == ["build_issue"] * 2
        api.timeout = True
        result = await apply(c, planned)
    assert result["steps"][0]["status"] == "not_sent" or result["steps"][0]["status"] == "unknown"
    assert result["steps"][1]["status"] == "not_attempted"
    assert len(api.writes) == 1  # a mutation is sent once and never retried
    assert result["completed"] is False


def test_build_mutation_allowlist() -> None:
    names = {e.name: (e.value.method, e.value.path) for e in MutationEndpoint if "BUILD" in e.name}
    assert names == {
        "BUILD_CREATE": ("POST", "/api/build/"),
        "BUILD_UPDATE": ("PATCH", "/api/build/{id}/"),
        "BUILD_ISSUE": ("POST", "/api/build/{id}/issue/"),
        "BUILD_HOLD": ("POST", "/api/build/{id}/hold/"),
        "BUILD_CANCEL": ("POST", "/api/build/{id}/cancel/"),
        "BUILD_ORDER_DELETE": ("DELETE", "/api/build/{id}/"),
        "BUILD_FINISH": ("POST", "/api/build/{id}/finish/"),
        "BUILD_ALLOCATE": ("POST", "/api/build/{id}/allocate/"),
        "BUILD_UNALLOCATE": ("POST", "/api/build/{id}/unallocate/"),
        "BUILD_OUTPUT_CREATE": ("POST", "/api/build/{id}/create-output/"),
        "BUILD_OUTPUT_COMPLETE": ("POST", "/api/build/{id}/complete/"),
    }  # no deletion, scrapping, consumption or auto-allocation endpoint exists


async def test_allocation_accepts_an_eligible_build_component_variant(
    make_settings: MakeSettings,
) -> None:
    class VariantBuildAPI(BuildAPI):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            if request.method == "GET" and request.url.path == f"/api/part/{C2}/":
                payload = part_payload(PARTS[C2])
                payload["variant_of"] = C1
                return json_response(encode_exact(payload))
            return super().handler(request)

    api = VariantBuildAPI()
    api.lines[11]["allow_variants"] = True
    entry = {"build_line": 11, "stock_item": 91, "quantity": "2"}
    async with api.session(make_settings) as client:
        step = await run(
            client, {"action": "build_allocate", "object_id": 1, "allocations": [entry]}
        )
    assert step["verified"] is True
    assert api.writes == [("POST", "/api/build/1/allocate/", {"items": [entry]})]
