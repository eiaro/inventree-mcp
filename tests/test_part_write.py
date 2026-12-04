"""Part management and parameter value changes, network-free.

One mock InvenTree handles reads and applies mutations to a private copy of the fixtures, so
read-back works and the shared fixtures are never changed.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from mcp import Client
from mcp.client._memory import InMemoryTransport
from mcp.types import ElicitResult

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import InvenTreeClient
from inventree_mcp.config import Settings
from inventree_mcp.errors import SecurityPolicyError
from inventree_mcp.server import create_server
from inventree_mcp.write.endpoints import MutationEndpoint, PartUpdateBody

from .helpers import RecordingTransport, json_response
from .part_fixtures import PART_BY_PK, MockInventory, encode_exact, part, part_payload

MakeSettings = Callable[..., Settings]
pytestmark = pytest.mark.anyio


class PartWriter:
    """Mock InvenTree: reads from the fixtures, applies mutations to a private copy."""

    def __init__(self) -> None:
        self.inventory = MockInventory()
        self.parts = {pk: dict(p) for pk, p in PART_BY_PK.items()}
        self.calls: list[tuple[str, str, Any]] = []
        self.denied: set[str] = set()  # "METHOD path" answered with 403
        # IPN generator plugin emulation: a part created without an IPN gets ``ipn`` after
        # ``delay`` reads of it (None: no automatic IPN generation).
        self.generator: tuple[int, str] | None = None
        self.awaiting: dict[int, int] = {}  # part id -> reads left before the IPN appears
        self.part_reads: dict[int, int] = {}
        self.delete_outcome = "deleted"
        self.dependency_counts: dict[tuple[str, str], int | None] = {}

    def mutations(self) -> list[tuple[str, str, Any]]:
        return self.calls

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        method, path = request.method, request.url.path
        part_match = re.fullmatch(r"/api/part/(\d+)/", path)
        if method == "GET":
            for (dependency_path, filter_name), count in self.dependency_counts.items():
                if path == dependency_path and filter_name in request.url.params:
                    assert dict(request.url.params) == {
                        filter_name: "206",
                        **(
                            {"include_variants": request.url.params["include_variants"]}
                            if path == "/api/stock/"
                            else {}
                        ),
                        "limit": "1",
                        "offset": "0",
                    }
                    if count is None:
                        return json_response(b"{}", 403)
                    return json_response(
                        encode_exact(
                            {
                                "count": count,
                                "results": [{"pk": 1}] if count else [],
                                "next": "/?limit=1&offset=1" if count > 1 else None,
                                "previous": None,
                            }
                        )
                    )
            if part_match and int(part_match.group(1)) == 206 and 206 not in self.parts:
                return json_response(b"{}", 404)
            if part_match and int(part_match.group(1)) in self.parts:
                pk = int(part_match.group(1))
                self.part_reads[pk] = self.part_reads.get(pk, 0) + 1
                if pk in self.awaiting and self.generator is not None:
                    self.awaiting[pk] -= 1
                    if self.awaiting[pk] < 0:
                        del self.awaiting[pk]
                        self.parts[pk]["IPN"] = self.generator[1]
                payload = part_payload(self.parts[pk])
                return json_response(encode_exact(payload))
            return self.inventory.handler(request)
        body: Any = json.loads(request.content) if request.content else None
        self.calls.append((method, path, body))
        if f"{method} {path}" in self.denied:
            return json_response(b'{"detail": "denied"}', 403)
        rows = self.inventory.parameter_rows
        if (method, path) == ("POST", "/api/part/"):
            pk = 300 + len(self.calls)
            fields = {k: v for k, v in body.items() if k not in ("name", "category")}
            self.parts[pk] = part(pk, body["name"], body.get("category"), **fields)
            if self.generator is not None and not self.parts[pk].get("IPN"):
                self.awaiting[pk] = self.generator[0]
            return json_response(encode_exact(self.parts[pk]), 201)
        if method == "PATCH" and part_match:
            self.parts[int(part_match.group(1))].update(body)
            return json_response(b"{}", 200)
        if method == "DELETE" and part_match:
            if self.delete_outcome == "rejected":
                return json_response(b'{"detail":"Cannot delete this part as it is locked"}', 400)
            if self.delete_outcome == "deleted":
                del self.parts[int(part_match.group(1))]
            return httpx2.Response(204)
        if (method, path) == ("POST", "/api/parameter/"):
            pk = 900 + len(self.calls)
            rows.append((pk, body["model_id"], body["template"], body["data"], Decimal("1")))
            return json_response(json.dumps({"pk": pk, **body}).encode(), 201)
        parameter = re.fullmatch(r"/api/parameter/(\d+)/", path)
        assert parameter, (method, path)
        index = next(i for i, r in enumerate(rows) if r[0] == int(parameter.group(1)))
        if method == "PATCH":
            row = rows[index]
            rows[index] = (row[0], row[1], row[2], body["data"], Decimal("1"))
            return json_response(b"{}", 200)
        assert method == "DELETE"
        del rows[index]
        return httpx2.Response(204)


def confirm(answer: bool) -> Any:
    async def callback(context: Any, params: Any) -> ElicitResult:
        return ElicitResult(action="accept", content={"confirm": answer})

    return callback


@asynccontextmanager
async def session(make_settings: MakeSettings, writer: PartWriter) -> AsyncIterator[Client]:
    server = create_server(
        make_settings(INVENTREE_MCP_WRITE_ENABLED="true"),
        transport=RecordingTransport(writer.handler),
        max_requests=40,
    )
    async with Client(InMemoryTransport(server), elicitation_callback=confirm(True)) as client:
        yield client


async def planned(client: Client, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    result = await client.call_tool(tool, args)
    assert result.is_error is False, result.content
    assert result.structured_content is not None
    return dict(result.structured_content)


@pytest.mark.parametrize(
    ("outcome", "status", "verified"),
    [
        ("deleted", "deleted", True),
        ("still_present", "deleted", False),
        ("rejected", "rejected", None),
        ("dependency_changed", "conflict", None),
    ],
)
async def test_part_delete_plan_and_readback(
    make_settings: MakeSettings, outcome: str, status: str, verified: bool | None
) -> None:
    writer = PartWriter()
    writer.delete_outcome = outcome
    writer.dependency_counts = {
        ("/api/stock/", "part"): 2,
        ("/api/bom/", "part"): 1,
        ("/api/bom/", "uses"): 0,
        ("/api/bom/substitute/", "part"): 0,
        ("/api/part/", "variant_of"): 1,
        ("/api/company/part/manufacturer/", "part"): 1,
        ("/api/company/part/", "part"): 1,
        ("/api/order/po-line/", "base_part"): 1,
        ("/api/order/so-line/", "part"): None,
        ("/api/build/", "part"): 1,
    }
    if outcome == "deleted":
        writer.dependency_counts = dict.fromkeys(writer.dependency_counts, 0)
    async with session(make_settings, writer) as client:
        plan = await planned(
            client,
            "plan_structure_changes",
            {
                "changes": [{"action": "part_delete", "object_id": 206}],
            },
        )
        before = plan["steps"][0]["before"]
        assert before["active"] is False
        assert before["stock_items"] == (0 if outcome == "deleted" else 2)
        assert before["where_used_bom_lines"] == 0
        assert before["child_variants"] == (0 if outcome == "deleted" else 1)
        assert before["purchase_order_lines"] == (0 if outcome == "deleted" else 1)
        assert before["sales_order_lines"] == (0 if outcome == "deleted" else None)
        assert "Part deletion is permanent" in plan["summary"]
        assert "Other links" in plan["summary"]
        assert plan["requires_delete_approval"] is True
        binding = {"plan_id": plan["plan_id"], "digest": plan["digest"]}
        denied = await client.call_tool("apply_write_plan", binding)
        assert denied.is_error
        assert writer.mutations() == []
        if outcome == "dependency_changed":
            writer.dependency_counts["/api/stock/", "part"] = 3
        result = await planned(
            client,
            "apply_write_plan",
            {
                **binding,
                "confirm_deletions": True,
            },
        )
    assert result["completed"] is (verified is True)
    assert result["steps"][0]["status"] == status
    assert result["steps"][0]["verified"] is verified
    assert writer.mutations() == (
        [] if outcome == "dependency_changed" else [("DELETE", "/api/part/206/", None)]
    )


async def test_active_part_cannot_be_planned_for_deletion(make_settings: MakeSettings) -> None:
    writer = PartWriter()
    async with session(make_settings, writer) as client:
        result = await client.call_tool(
            "plan_structure_changes",
            {
                "changes": [{"action": "part_delete", "object_id": 201}],
            },
        )
    assert result.is_error
    assert "deactivate the part" in str(result.content)
    assert writer.mutations() == []


async def apply(client: Client, plan: dict[str, Any]) -> dict[str, Any]:
    result = await client.call_tool(
        "apply_write_plan", {"plan_id": plan["plan_id"], "digest": plan["digest"]}
    )
    assert result.is_error is False, result.content
    assert result.structured_content is not None
    return dict(result.structured_content)


async def planning_error(client: Client, tool: str, args: dict[str, Any]) -> str:
    result = await client.call_tool(tool, args)
    assert result.is_error is True
    return str(result.content[0].text)  # type: ignore[union-attr]


# ------------------------------------------------------------------------ create a part


async def test_create_part_reports_duplicates_then_creates(
    make_settings: MakeSettings, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="inventree_mcp.audit")
    writer = PartWriter()
    async with session(make_settings, writer) as c:
        plan = await planned(
            c,
            "plan_create_part",
            {"part": {"name": "RC0402FR-0710KL", "ipn": "R-10K-0402", "category_id": 3}},
        )
        assert writer.mutations() == []  # planning changes nothing
        candidates = {d["part_id"]: d["match"] for d in plan["duplicate_candidates"]}
        assert candidates == {201: "ipn"}  # found by IPN first; the name hit is the same part
        assert "possible duplicate" in plan["summary"]
        result = await apply(c, plan)
    assert result["completed"] is True
    step = result["steps"][0]
    assert (step["action"], step["status"], step["verified"]) == ("create_part", "created", True)
    assert writer.mutations() == [
        ("POST", "/api/part/", {"name": "RC0402FR-0710KL", "IPN": "R-10K-0402", "category": 3})
    ]
    assert step["part_id"] == 301
    lines = [r.getMessage() for r in caplog.records if r.name == "inventree_mcp.audit"]
    assert lines
    assert all("RC0402FR" not in line and "R-10K-0402" not in line for line in lines)


async def test_create_part_needs_a_name_and_a_known_category(make_settings: MakeSettings) -> None:
    writer = PartWriter()
    async with session(make_settings, writer) as c:
        assert "[invalid_input]" in await planning_error(
            c, "plan_create_part", {"part": {"ipn": "X"}}
        )
        message = await planning_error(
            c, "plan_create_part", {"part": {"name": "New", "category_id": 9999}}
        )
        assert "not_found" in message
    assert writer.mutations() == []


# ------------------------------------------------- automatic IPN generation


@pytest.fixture
def no_ipn_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    from inventree_mcp.write import service

    monkeypatch.setattr(service, "IPN_RECHECK_DELAY_SECONDS", 0.0)


async def create(c: Client, fields: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    plan = await planned(c, "plan_create_part", {"part": fields})
    return plan, await apply(c, plan)


def binding(plan: dict[str, Any]) -> dict[str, Any]:
    return {"plan_id": plan["plan_id"], "digest": plan["digest"]}


@pytest.mark.usefixtures("no_ipn_delay")
@pytest.mark.parametrize(("delay", "reads"), [(0, 1), (1, 2), (2, 3)])
async def test_generated_ipn_found_by_bounded_recheck(
    make_settings: MakeSettings, delay: int, reads: int
) -> None:
    writer = PartWriter()
    writer.generator = (delay, "500152")  # assigned by the background worker after a delay
    async with session(make_settings, writer) as c:
        plan, result = await create(c, {"name": "Generated", "category_id": 3})
        step = result["steps"][0]
        assert (step["verified"], step["ipn"], step["ipn_pending"]) == (True, "500152", False)
        assert result["completed"] is True
        refused = await c.call_tool("verify_write_outcome", binding(plan))
        assert refused.is_error is True  # nothing is pending
    assert writer.part_reads[step["part_id"]] == reads  # read-back plus at most two rechecks
    assert len(writer.mutations()) == 1


@pytest.mark.usefixtures("no_ipn_delay")
async def test_late_generated_ipn_is_pending_then_read_without_resending(
    make_settings: MakeSettings,
) -> None:
    writer = PartWriter()
    writer.generator = (10, "500152")  # slower than the bounded rechecks
    async with session(make_settings, writer) as c:
        plan, result = await create(c, {"name": "Generated", "category_id": 3})
        step = result["steps"][0]
        # The creation itself is verified; only the server-generated IPN is outstanding.
        assert (step["status"], step["verified"]) == ("created", True)
        assert (step["ipn"], step["ipn_pending"]) == (None, True)
        assert result["completed"] is True
        part_id = step["part_id"]
        assert writer.part_reads[part_id] == 3  # read-back and two rechecks: no polling

        still = await planned(c, "verify_write_outcome", binding(plan))
        assert still["all_verified"] is False
        assert still["steps"][0]["action"] == "create_part"
        assert still["steps"][0]["object_id"] == part_id
        assert (still["steps"][0]["ipn"], still["steps"][0]["verification_pending"]) == (
            None, True,
        )  # fmt: skip
        assert writer.part_reads[part_id] == 4  # one read per call

        writer.awaiting[part_id] = 0  # the worker finishes before the next read
        done = await planned(c, "verify_write_outcome", binding(plan))
        assert done["all_verified"] is True
        assert done["steps"][0]["verified"] is True
        assert (done["steps"][0]["ipn"], done["steps"][0]["verification_pending"]) == (
            "500152", False,
        )  # fmt: skip
        again = await c.call_tool("verify_write_outcome", binding(plan))
        assert again.is_error is True  # resolved
    assert len(writer.mutations()) == 1  # the creation was never sent again


@pytest.mark.usefixtures("no_ipn_delay")
async def test_without_ipn_generation_creation_still_completes(
    make_settings: MakeSettings,
) -> None:
    writer = PartWriter()  # no generator: the IPN stays empty
    async with session(make_settings, writer) as c:
        plan, result = await create(c, {"name": "Plain", "category_id": 3})
        step = result["steps"][0]
        assert (step["verified"], step["ipn"], step["ipn_pending"]) == (True, None, True)
        assert result["completed"] is True
        assert result["verification_pending"] is False
        still = await planned(c, "verify_write_outcome", binding(plan))
        assert still["steps"][0]["verification_pending"] is True
    assert writer.mutations() == [("POST", "/api/part/", {"name": "Plain", "category": 3})]


@pytest.mark.usefixtures("no_ipn_delay")
async def test_explicit_ipn_is_verified_without_rechecks(make_settings: MakeSettings) -> None:
    writer = PartWriter()
    writer.generator = (0, "500152")  # a generator never overrides a requested IPN
    async with session(make_settings, writer) as c:
        plan, result = await create(c, {"name": "Explicit", "ipn": "MY-1", "category_id": 3})
        step = result["steps"][0]
        assert (step["verified"], step["ipn"], step["ipn_pending"]) == (True, "MY-1", False)
        assert (await c.call_tool("verify_write_outcome", binding(plan))).is_error is True
    assert writer.part_reads[step["part_id"]] == 1


@pytest.mark.usefixtures("no_ipn_delay")
async def test_explicitly_empty_ipn_accepts_a_generated_one(make_settings: MakeSettings) -> None:
    writer = PartWriter()
    writer.generator = (0, "500152")
    async with session(make_settings, writer) as c:
        _, result = await create(c, {"name": "Blank", "ipn": "", "category_id": 3})
    step = result["steps"][0]
    assert (step["verified"], step["ipn"], step["ipn_pending"]) == (True, "500152", False)


@pytest.mark.usefixtures("no_ipn_delay")
async def test_a_mismatched_creation_is_not_rechecked(make_settings: MakeSettings) -> None:
    writer = PartWriter()
    original = writer.handler

    def handler(request: httpx2.Request) -> httpx2.Response:
        response = original(request)
        if request.method == "POST":
            for row in writer.parts.values():
                if row["name"] == "Wanted":
                    row["name"] = "Other"  # InvenTree stored something else
        return response

    writer.handler = handler  # type: ignore[method-assign]
    async with session(make_settings, writer) as c:
        _, result = await create(c, {"name": "Wanted", "category_id": 3})
    step = result["steps"][0]
    assert (step["verified"], step["ipn_pending"]) == (False, False)
    assert writer.part_reads[step["part_id"]] == 1


# --------------------------------------------------------------------------- update parts


async def test_update_parts_moves_renames_and_deactivates_sending_only_changes(
    make_settings: MakeSettings,
) -> None:
    writer = PartWriter()
    async with session(make_settings, writer) as c:
        plan = await planned(
            c,
            "plan_update_parts",
            {
                "updates": [
                    {
                        "part_id": 207,
                        "fields": {"category_id": 3, "name": "Loose screw M3", "active": False},
                    },
                    # description already equals the current value: dropped from the request
                    {
                        "part_id": 201,
                        "fields": {"description": "Resistor 10k 1% 0402", "keywords": "res"},
                    },
                ]
            },
        )
        assert writer.mutations() == []
        result = await apply(c, plan)
    assert result["completed"] is True
    assert [s["status"] for s in result["steps"]] == ["updated", "updated"]
    assert writer.mutations() == [
        ("PATCH", "/api/part/207/", {"name": "Loose screw M3", "category": 3, "active": False}),
        ("PATCH", "/api/part/201/", {"keywords": "res"}),
    ]


async def test_update_parts_refuses_no_ops_and_duplicates(make_settings: MakeSettings) -> None:
    writer = PartWriter()
    async with session(make_settings, writer) as c:
        same = {"part_id": 201, "fields": {"name": "RC0402FR-0710KL"}}
        assert "[invalid_input]" in await planning_error(
            c, "plan_update_parts", {"updates": [same]}
        )
        assert "[invalid_input]" in await planning_error(
            c, "plan_update_parts", {"updates": [same, same]}
        )
        assert "[invalid_input]" in await planning_error(
            c, "plan_update_parts", {"updates": [{"part_id": 201, "fields": {"name": None}}]}
        )
    assert writer.mutations() == []


async def test_a_part_changed_after_planning_is_a_conflict(make_settings: MakeSettings) -> None:
    writer = PartWriter()
    async with session(make_settings, writer) as c:
        plan = await planned(
            c, "plan_update_parts", {"updates": [{"part_id": 201, "fields": {"keywords": "a"}}]}
        )
        writer.parts[201]["keywords"] = "someone else"
        # keywords were unset at planning (None); a concurrent edit makes the plan stale
        result = await apply(c, plan)
    assert result["completed"] is False
    assert result["steps"][0]["status"] == "conflict"
    assert writer.mutations() == []


# ------------------------------------------------------------------ parameter changes


async def test_batch_parameter_changes_across_parts(make_settings: MakeSettings) -> None:
    writer = PartWriter()
    async with session(make_settings, writer) as c:
        plan = await planned(
            c,
            "plan_parameter_changes",
            {
                "changes": [
                    {"part_id": 201, "template_id": 10, "value": "4k7"},  # update 507
                    {"part_id": 201, "template_id": 15, "value": "1"},  # create
                    {"part_id": 202, "template_id": 13, "action": "remove"},  # delete 505
                    {"part_id": 202, "template_id": 14, "value": "16V"},  # unchanged: skipped
                ]
            },
        )
        assert writer.mutations() == []
        assert len(plan["steps"]) == 3
        assert any("already has this value" in n for n in plan["notes"])
        assert "REMOVE" in plan["summary"]
        result = await apply(c, plan)
    assert result["completed"] is True
    assert [(s["action"], s["status"], s["verified"]) for s in result["steps"]] == [
        ("update_parameter", "updated", True),
        ("create_parameter", "created", True),
        ("delete_parameter", "deleted", True),
    ]
    assert writer.mutations() == [
        ("PATCH", "/api/parameter/507/", {"data": "4k7"}),
        (
            "POST",
            "/api/parameter/",
            {"template": 15, "model_type": "part.part", "model_id": 201, "data": "1"},
        ),
        ("DELETE", "/api/parameter/505/", None),
    ]


async def test_parameter_value_changed_after_planning_is_a_conflict(
    make_settings: MakeSettings,
) -> None:
    writer = PartWriter()
    async with session(make_settings, writer) as c:
        plan = await planned(
            c,
            "plan_parameter_changes",
            {
                "changes": [
                    {"part_id": 201, "template_id": 10, "value": "4k7"},
                    {"part_id": 201, "template_id": 12, "action": "remove"},
                ]
            },
        )
        rows = writer.inventory.parameter_rows
        index = next(i for i, r in enumerate(rows) if r[0] == 507)
        rows[index] = (507, 201, 10, "22k", Decimal("22000"))
        result = await apply(c, plan)
    assert [s["status"] for s in result["steps"]] == ["conflict", "not_attempted"]
    assert writer.mutations() == []


async def test_parameter_change_validation(make_settings: MakeSettings) -> None:
    writer = PartWriter()
    async with session(make_settings, writer) as c:
        for change in [
            {"part_id": 201, "template_id": 10},
            {"part_id": 201, "template_id": 10, "action": "remove", "value": "1"},
            {"part_id": 206, "template_id": 10, "value": "1"},
            {"part_id": 201, "template_id": 12, "value": "9999"},
            {"part_id": 201, "template_id": 15, "action": "remove"},
            {"part_id": 201, "template_id": 10, "value": "10k"},
        ]:
            assert "[invalid_input]" in await planning_error(
                c, "plan_parameter_changes", {"changes": [change]}
            )
    assert writer.mutations() == []


async def test_denied_mutation_stops_the_plan(make_settings: MakeSettings) -> None:
    writer = PartWriter()
    writer.denied.add("PATCH /api/parameter/507/")
    async with session(make_settings, writer) as c:
        plan = await planned(
            c,
            "plan_parameter_changes",
            {
                "changes": [
                    {"part_id": 201, "template_id": 10, "value": "4k7"},
                    {"part_id": 201, "template_id": 12, "action": "remove"},
                ]
            },
        )
        result = await apply(c, plan)
    assert result["completed"] is False
    assert [s["status"] for s in result["steps"]] == ["denied", "not_attempted"]
    assert len(writer.mutations()) == 1


# ------------------------------------------------------------------------- client rules


def test_part_body_is_strict() -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - pydantic ValidationError
        PartUpdateBody.model_validate({"name": "x", "stock": 1})
    with pytest.raises(ValueError):  # noqa: PT011
        PartUpdateBody.model_validate({"active": "yes"})
    assert PartUpdateBody.model_validate({"IPN": "x"}).model_dump(exclude_unset=True) == {
        "IPN": "x"
    }


async def test_client_checks_identifier_and_body_of_mutations(make_settings: MakeSettings) -> None:
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(204)

    client = InvenTreeClient(
        make_settings(INVENTREE_MCP_WRITE_ENABLED="true"),
        transport=httpx2.MockTransport(handler),
    )
    async with client:
        budget = OperationBudget()
        with pytest.raises(SecurityPolicyError):
            await client.mutate(
                MutationEndpoint.PART_UPDATE, PartUpdateBody(name="x"), budget=budget
            )
        for bad in (0, True, 2**31):
            with pytest.raises(SecurityPolicyError):
                await client.mutate(
                    MutationEndpoint.PARAMETER_DELETE, None, budget=budget, object_id=bad
                )
        with pytest.raises(TypeError):
            await client.mutate(
                MutationEndpoint.PARAMETER_DELETE,
                PartUpdateBody(name="x"),
                budget=budget,
                object_id=1,
            )
        outcome = await client.mutate(
            MutationEndpoint.PARAMETER_DELETE, None, budget=budget, object_id=5
        )
    assert outcome.status == "deleted"
    assert [(r.method, r.url.path) for r in requests] == [("DELETE", "/api/parameter/5/")]


class VariantWriter(PartWriter):
    def handler(self, request: httpx2.Request) -> httpx2.Response:
        query = request.url.params
        if request.method == "GET" and request.url.path == "/api/part/":
            if "is_template" in query:
                found = [p for p in self.parts.values() if p["is_template"]]
            elif "variant_of" in query:
                found = [
                    p for p in self.parts.values() if p["variant_of"] == int(query["variant_of"])
                ]
            elif "ancestor" in query:
                parent_id = int(query["ancestor"])
                found = []
                for p in self.parts.values():
                    parent = p["variant_of"]
                    while parent is not None:
                        if parent == parent_id:
                            found.append(p)
                            break
                        parent = self.parts[parent]["variant_of"]
            else:
                return super().handler(request)
            limit, offset = int(query["limit"]), int(query["offset"])
            return json_response(
                encode_exact(
                    {
                        "count": len(found),
                        "next": None,
                        "previous": None,
                        "results": [part_payload(p) for p in found[offset : offset + limit]],
                    }
                )
            )
        return super().handler(request)


async def test_variant_lifecycle_preserves_independent_part_fields(
    make_settings: MakeSettings,
) -> None:
    writer = VariantWriter()
    async with session(make_settings, writer) as client:

        async def create(name: str, **fields: Any) -> int:
            plan = await planned(
                client,
                "plan_create_part",
                {
                    "part": {
                        "name": name,
                        "ipn": name,
                        **fields,
                    }
                },
            )
            result = await planned(
                client,
                "apply_write_plan",
                {
                    "plan_id": plan["plan_id"],
                    "digest": plan["digest"],
                },
            )
            assert result["steps"][0]["verified"] is True
            part_id = result["steps"][0]["part_id"]
            assert type(part_id) is int
            return part_id

        root = await create("Root template", is_template=True)
        templates = await planned(client, "list_part_variants", {})
        assert root in {p["part_id"] for p in templates["parts"]}
        branch = await create("Branch template", variant_of=root, is_template=True)
        sibling = await create("Sibling variant", variant_of=root)
        leaf = await create("Leaf variant", variant_of=branch)
        direct = await planned(client, "list_part_variants", {"template_id": root})
        assert {p["part_id"] for p in direct["parts"]} == {branch, sibling}
        descendants = await planned(
            client,
            "list_part_variants",
            {
                "template_id": root,
                "include_descendants": True,
            },
        )
        assert {p["part_id"]: p["variant_of"] for p in descendants["parts"]} == {
            branch: root,
            sibling: root,
            leaf: branch,
        }
        association = await planned(
            client,
            "plan_update_parts",
            {
                "updates": [
                    {"part_id": leaf, "fields": {"variant_of": None}},
                ]
            },
        )
        result = await planned(
            client,
            "apply_write_plan",
            {
                "plan_id": association["plan_id"],
                "digest": association["digest"],
            },
        )
        assert result["steps"][0]["verified"] is True
        assert writer.mutations()[-1] == ("PATCH", f"/api/part/{leaf}/", {"variant_of": None})
        assert writer.parts[leaf]["IPN"] == "Leaf variant"
        assert writer.parts[branch]["is_template"] is True
        parameters = await planned(
            client,
            "plan_parameter_changes",
            {
                "changes": [
                    {"part_id": root, "template_id": 14, "value": "16V"},
                    {"part_id": sibling, "template_id": 14, "value": "25V"},
                ]
            },
        )
        result = await apply(client, parameters)
        assert result["completed"] is True
        for part_id, value in ((root, "16V"), (sibling, "25V")):
            report = await planned(client, "get_part_parameters", {"part_id": part_id})
            assert [param["stored_value"] for param in report["parameters"]] == [value]


async def test_variant_cycles_and_stale_ancestors_are_rejected(make_settings: MakeSettings) -> None:
    writer = VariantWriter()
    writer.parts[205]["is_template"] = True
    async with session(make_settings, writer) as client:
        for updates, reason in (
            ([{"part_id": 204, "fields": {"variant_of": 205}}], "cycle"),
            ([{"part_id": 204, "fields": {"variant_of": 201}}], "is_template=true"),
            ([{"part_id": 204, "fields": {"is_template": False}}], "detach child variants"),
        ):
            result = await client.call_tool("plan_update_parts", {"updates": updates})
            assert result.is_error
            assert reason in str(result.content)
        planned_update = await planned(
            client,
            "plan_update_parts",
            {
                "updates": [
                    {"part_id": 201, "fields": {"variant_of": 204}},
                ]
            },
        )
        writer.parts[204]["is_template"] = False
        applied = await planned(
            client,
            "apply_write_plan",
            {
                "plan_id": planned_update["plan_id"],
                "digest": planned_update["digest"],
            },
        )
        assert applied["steps"][0]["status"] == "conflict"
    assert not writer.mutations()


async def test_template_native_availability_and_stock_deletion_scope(
    make_settings: MakeSettings,
) -> None:
    class TemplateStockWriter(PartWriter):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/api/part/206/requirements/":
                return json_response(b'{"unallocated_stock": 43}')
            if request.url.path == "/api/stock/" and request.url.params.get("part") == "206":
                own = request.url.params["include_variants"] == "false"
                return json_response(
                    encode_exact(
                        {
                            "count": 2 if own else 5,
                            "results": [{"pk": 301}],
                            "next": "/?limit=1&offset=1",
                            "previous": None,
                        }
                    )
                )
            return super().handler(request)

    writer = TemplateStockWriter()
    writer.parts[206].update(is_template=True, unallocated_stock=Decimal("58"))
    writer.dependency_counts[("/api/part/", "variant_of")] = 1
    async with session(make_settings, writer) as client:
        detail = await planned(client, "get_part", {"part_id": 206})
        assert detail["unallocated_stock"] == detail["stock"]["unallocated_stock"] == "43"
        deletion = await planned(
            client,
            "plan_structure_changes",
            {
                "changes": [{"action": "part_delete", "object_id": 206}],
            },
        )
    snapshot = deletion["steps"][0]["before"]
    assert snapshot["stock_items"] == 2
    assert snapshot["retained_variant_stock_items"] == 3
    assert not writer.mutations()
