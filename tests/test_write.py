"""Controlled write infrastructure, network-free.

One mock InvenTree handles reads and records mutations so read-back works.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from mcp import Client
from mcp.client._memory import InMemoryTransport
from mcp.types import ElicitResult

from inventree_mcp.config import Settings
from inventree_mcp.server import create_server
from inventree_mcp.write.endpoints import MutationEndpoint, ParameterCreateBody
from inventree_mcp.write.models import PlannedStep
from inventree_mcp.write.plans import PlanError, PlanStore, PlanStores

from .conftest import SENTINEL_TOKEN
from .helpers import RecordingTransport, json_response
from .part_fixtures import MockInventory
from .test_stdio import READ_TOOLS, WRITE_TOOLS

MakeSettings = Callable[..., Settings]
pytestmark = pytest.mark.anyio


class WriteServer:
    """The mock InvenTree for read and write requests."""

    def __init__(self, inventory: MockInventory) -> None:
        self.inventory = inventory
        self.posts: list[dict[str, Any]] = []
        self.auth: list[str | None] = []
        self.fail_with: Exception | None = None
        self.status = 201
        self.success_body: bytes | None = None
        self.fail_readback = False

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.auth.append(request.headers.get("authorization"))
        if request.method == "GET":
            return self.inventory.handler(request)
        assert (request.method, request.url.path) == ("POST", "/api/parameter/")
        body = json.loads(request.content)
        self.posts.append(body)
        if self.fail_with is not None:
            raise self.fail_with
        if self.status != 201:
            return json_response(b'{"data": ["synthetic rejection"]}', self.status)
        pk = 900 + len(self.posts)
        self.inventory.parameter_rows.append(
            (pk, body["model_id"], body["template"], body["data"], Decimal("1"))
        )
        if self.fail_readback:
            self.inventory.status_override["/api/parameter/"] = 403
        response_body = self.success_body
        if response_body is None:
            response_body = json.dumps({"pk": pk, **body}).encode()
        return json_response(response_body, 201)


def confirm(answer: bool) -> Any:
    async def callback(context: Any, params: Any) -> ElicitResult:
        return ElicitResult(action="accept", content={"confirm": answer})

    return callback


@asynccontextmanager
async def session(
    make_settings: MakeSettings,
    writer: WriteServer,
    *,
    max_requests: int = 30,
    **client_options: Any,
) -> AsyncIterator[Client]:
    server = create_server(
        make_settings(INVENTREE_MCP_WRITE_ENABLED="true"),
        transport=RecordingTransport(writer.handler),
        max_requests=max_requests,
    )
    async with Client(InMemoryTransport(server), **client_options) as client:
        yield client


async def plan(client: Client, values: list[dict[str, Any]], part_id: int = 201) -> Any:
    return await client.call_tool(
        "plan_part_parameter_values", {"part_id": part_id, "values": values}
    )


# ------------------------------------------------------------------ end to end (mocked)


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_plan_and_apply_with_client_confirmation(
    make_settings: MakeSettings, mode: str
) -> None:
    # "auto" negotiates 2026-07-28 (InputRequiredResult round trip); "legacy" uses the
    # 2025-11-25 mid-call elicitation request, as stdio clients of that era do.
    writer = WriteServer(MockInventory())
    async with session(make_settings, writer, mode=mode, elicitation_callback=confirm(True)) as c:
        planned = await plan(
            c, [{"template_id": 14, "value": "25V"}, {"template_id": 16, "value": "X5R"}]
        )
        assert planned.is_error is False, planned.content
        p = planned.structured_content
        assert writer.posts == []  # planning changes nothing
        applied = await c.call_tool(
            "apply_write_plan", {"plan_id": p["plan_id"], "digest": p["digest"]}
        )
    result = applied.structured_content
    assert result["approval"] == "client_confirmation"
    assert result["completed"] is True
    assert [(s["status"], s["verified"]) for s in result["steps"]] == [("created", True)] * 2
    assert writer.posts == [
        {"template": 14, "model_type": "part.part", "model_id": 201, "data": "25V"},
        {"template": 16, "model_type": "part.part", "model_id": 201, "data": "X5R"},
    ]
    assert set(writer.auth) == {f"Token {SENTINEL_TOKEN}"}


async def test_without_a_confirmation_dialog_the_result_says_so(
    make_settings: MakeSettings,
) -> None:
    writer = WriteServer(MockInventory())
    async with session(make_settings, writer) as c:  # no elicitation capability
        p = (await plan(c, [{"template_id": 14, "value": "25V"}])).structured_content
        applied = await c.call_tool(
            "apply_write_plan", {"plan_id": p["plan_id"], "digest": p["digest"]}
        )
    assert applied.structured_content["approval"] == "client_tool_approval_only"


async def test_declined_confirmation_sends_nothing_and_discards_the_plan(
    make_settings: MakeSettings,
) -> None:
    writer = WriteServer(MockInventory())
    async with session(make_settings, writer, elicitation_callback=confirm(False)) as c:
        p = (await plan(c, [{"template_id": 14, "value": "25V"}])).structured_content
        args = {"plan_id": p["plan_id"], "digest": p["digest"]}
        declined = await c.call_tool("apply_write_plan", args)
        again = await c.call_tool("apply_write_plan", args)
    assert declined.is_error is True
    assert "[not_approved]" in getattr(declined.content[0], "text", "")
    assert again.is_error is True
    assert writer.posts == []


async def test_replay_and_tampered_digest_are_refused(make_settings: MakeSettings) -> None:
    writer = WriteServer(MockInventory())
    async with session(make_settings, writer, elicitation_callback=confirm(True)) as c:
        p = (await plan(c, [{"template_id": 14, "value": "25V"}])).structured_content
        tampered = await c.call_tool(
            "apply_write_plan", {"plan_id": p["plan_id"], "digest": "sha256:" + "0" * 64}
        )
        first = await c.call_tool(
            "apply_write_plan", {"plan_id": p["plan_id"], "digest": p["digest"]}
        )
        replay = await c.call_tool(
            "apply_write_plan", {"plan_id": p["plan_id"], "digest": p["digest"]}
        )
    assert tampered.is_error is True
    assert first.is_error is False
    assert replay.is_error is True
    assert len(writer.posts) == 1


@pytest.mark.parametrize(
    ("values", "part_id"),
    [
        ([{"template_id": 12, "value": "0603"}], 201),  # already set on the part
        ([{"template_id": 17, "value": "X"}], 201),  # disabled template
        ([{"template_id": 20, "value": "A1"}], 201),  # applies to stock locations
        ([{"template_id": 13, "value": "yes"}], 201),  # checkbox needs true/false
        ([{"template_id": 16, "value": "C0G"}], 201),  # inactive selection entry
        ([{"template_id": 14, "value": "1V"}, {"template_id": 14, "value": "2V"}], 201),
        ([{"template_id": 14, "value": "25V"}], 206),  # inactive part
    ],
)
async def test_invalid_plans_are_refused_without_echoing_values(
    make_settings: MakeSettings, values: list[dict[str, Any]], part_id: int
) -> None:
    writer = WriteServer(MockInventory())
    async with session(make_settings, writer) as c:
        result = await plan(c, values, part_id)
    assert result.is_error is True
    text = result.content[0].text
    assert all(v["value"] not in text for v in values)
    assert writer.posts == []


@pytest.mark.parametrize(
    ("failure", "status", "expected"),
    [
        (httpx2.ReadTimeout("synthetic"), 201, "unknown"),
        (httpx2.RemoteProtocolError("synthetic"), 201, "unknown"),
        (httpx2.ConnectError("synthetic"), 201, "not_sent"),
        (None, 500, "unknown"),
        (None, 400, "rejected"),
        (None, 403, "denied"),
    ],
)
async def test_failed_mutations_are_never_retried(
    make_settings: MakeSettings, failure: Exception | None, status: int, expected: str
) -> None:
    writer = WriteServer(MockInventory())
    async with session(make_settings, writer) as c:
        p = (
            await plan(c, [{"template_id": 14, "value": "25V"}, {"template_id": 15, "value": "1%"}])
        ).structured_content
        writer.fail_with, writer.status = failure, status
        applied = await c.call_tool(
            "apply_write_plan", {"plan_id": p["plan_id"], "digest": p["digest"]}
        )
    steps = applied.structured_content["steps"]
    assert [s["status"] for s in steps] == [expected, "not_attempted"]
    assert applied.structured_content["completed"] is False
    assert len(writer.posts) == 1  # exactly one attempt, no retry, later steps not sent
    if expected == "rejected":
        assert steps[0]["rejected_fields"] == ["data"]


@pytest.mark.parametrize("failure", ["readback_denied", "budget_exhausted"])
async def test_readback_failure_preserves_confirmed_creation(
    make_settings: MakeSettings, failure: str
) -> None:
    writer = WriteServer(MockInventory())
    writer.fail_readback = failure == "readback_denied"
    max_requests = 4 if failure == "budget_exhausted" else 30
    async with session(make_settings, writer, max_requests=max_requests) as c:
        info = await c.call_tool("get_server_info", {})
        assert info.structured_content["ordinary_operations_allowed"] is True
        p = (await plan(c, [{"template_id": 14, "value": "25V"}])).structured_content
        applied = await c.call_tool(
            "apply_write_plan", {"plan_id": p["plan_id"], "digest": p["digest"]}
        )
    assert applied.is_error is False
    result = applied.structured_content
    assert result["completed"] is False
    assert result["verification_unavailable"] is True
    assert len(writer.posts) == 1
    step = result["steps"][0]
    assert (step["status"], step["parameter_id"], step["verified"]) == ("created", 901, None)


async def test_created_status_survives_an_invalid_post_response_body(
    make_settings: MakeSettings,
) -> None:
    writer = WriteServer(MockInventory())
    writer.success_body = b"invalid JSON"
    async with session(make_settings, writer) as c:
        p = (await plan(c, [{"template_id": 14, "value": "25V"}])).structured_content
        applied = await c.call_tool(
            "apply_write_plan", {"plan_id": p["plan_id"], "digest": p["digest"]}
        )
    assert applied.is_error is False
    step = applied.structured_content["steps"][0]
    assert (step["status"], step["parameter_id"], step["verified"]) == ("created", None, False)
    assert len(writer.posts) == 1


async def test_apply_revalidates_the_template_before_posting(make_settings: MakeSettings) -> None:
    writer = WriteServer(MockInventory())
    async with session(make_settings, writer) as c:
        p = (await plan(c, [{"template_id": 14, "value": "25V"}])).structured_content
        writer.inventory.status_override["/api/parameter/template/14/"] = 404
        applied = await c.call_tool(
            "apply_write_plan", {"plan_id": p["plan_id"], "digest": p["digest"]}
        )
    assert applied.is_error is True
    assert writer.posts == []


async def test_a_parameter_that_appears_after_planning_is_a_conflict(
    make_settings: MakeSettings,
) -> None:
    writer = WriteServer(MockInventory())
    async with session(make_settings, writer) as c:
        p = (await plan(c, [{"template_id": 14, "value": "25V"}])).structured_content
        writer.inventory.parameter_rows.append((990, 201, 14, "50V", Decimal("50")))
        applied = await c.call_tool(
            "apply_write_plan", {"plan_id": p["plan_id"], "digest": p["digest"]}
        )
    assert applied.structured_content["steps"][0]["status"] == "conflict"
    assert writer.posts == []


async def test_inventree_enforces_write_permissions(make_settings: MakeSettings) -> None:
    writer = WriteServer(MockInventory())
    writer.status = 403
    async with session(make_settings, writer) as c:
        planned = await plan(c, [{"template_id": 14, "value": "25V"}])
        assert planned.is_error is False
        p = planned.structured_content
        applied = await c.call_tool(
            "apply_write_plan", {"plan_id": p["plan_id"], "digest": p["digest"]}
        )
    assert applied.is_error is False
    assert applied.structured_content["steps"][0]["status"] == "denied"
    assert len(writer.posts) == 1


def test_plans_are_bound_single_use_and_expire() -> None:
    clock = [0.0]
    store = PlanStore(clock=lambda: clock[0], ttl_seconds=10)
    steps = (
        PlannedStep(
            index=0,
            action="create_parameter",
            endpoint="POST /api/parameter/",
            part_id=201,
            template_id=14,
            template_name="Voltage",
            units=None,
            value="a",
            precondition="absent",
        ),
    )
    plan_ = store.create("op", steps)
    with pytest.raises(PlanError):
        store.consume(plan_.plan_id, "sha256:" + "f" * 64)
    assert store.consume(plan_.plan_id, plan_.digest).steps == steps
    with pytest.raises(PlanError):
        store.consume(plan_.plan_id, plan_.digest)  # replay
    other = store.create("op", steps)
    assert other.digest == plan_.digest
    assert other.plan_id != plan_.plan_id
    clock[0] = 11
    with pytest.raises(PlanError):
        store.consume(other.plan_id, other.digest)  # expired


def test_request_model_is_strict() -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - pydantic ValidationError
        ParameterCreateBody.model_validate(
            {"template": 1, "model_id": 2, "data": "x", "updated_by": 1}
        )
    with pytest.raises(ValueError):  # noqa: PT011
        ParameterCreateBody.model_validate(
            {"template": 1, "model_id": 2, "data": "x", "model_type": "stock.stockitem"}
        )
    assert MutationEndpoint.PARAMETER_CREATE.value.method == "POST"
    assert {e.value.path for e in MutationEndpoint if e.value.method == "DELETE"} == {
        "/api/parameter/{id}/",
        "/api/part/{id}/",  # permanent part deletion
        "/api/company/{id}/",  # permanent company deletion
        "/api/part/category/{id}/",
        "/api/parameter/template/{id}/",
        "/api/part/category/parameters/{id}/",
        "/api/selection/{list_id}/entry/{id}/",
        "/api/stock/location/{id}/",
        "/api/stock/{id}/",  # stock items
        "/api/order/po-line/{id}/",
        "/api/order/po/{id}/",
        "/api/order/so/{id}/",
        "/api/order/so-line/{id}/",
        "/api/order/so/shipment/{id}/",
        "/api/order/so-allocation/{id}/",
        "/api/build/{id}/",
        "/api/company/part/manufacturer/{id}/",  # never a company
        "/api/company/part/{id}/",
        "/api/company/price-break/{id}/",
        "/api/pricing/internal-price/{id}/",
        "/api/pricing/sale-price/{id}/",
        "/api/bom/{id}/",
        "/api/bom/substitute/{id}/",
    }
    assert {e.value.method for e in MutationEndpoint} == {"POST", "PATCH", "DELETE"}


async def test_write_mode_is_available_with_remote_auth(make_settings: MakeSettings) -> None:
    """Write mode is opt-in on every transport, including authenticated HTTP."""
    from mcp.server.auth.settings import AuthSettings

    auth = AuthSettings(
        issuer_url="https://auth.example.test",  # type: ignore[arg-type]
        resource_server_url="https://mcp.example.test/mcp",  # type: ignore[arg-type]
        validate_token_resource=False,
    )

    class Verifier:
        async def verify_token(self, token: str) -> None:
            return None

    server = create_server(
        make_settings(INVENTREE_MCP_WRITE_ENABLED="true"), auth=auth, token_verifier=Verifier()
    )
    assert [tool.name for tool in await server.list_tools()] == READ_TOOLS + WRITE_TOOLS


async def test_write_tools_are_absent_by_default(make_settings: MakeSettings) -> None:
    writer = WriteServer(MockInventory())
    server = create_server(make_settings(), transport=RecordingTransport(writer.handler))
    async with Client(InMemoryTransport(server)) as client:
        names = [t.name for t in (await client.list_tools()).tools]
        info = await client.call_tool("get_server_info", {})
        result = await client.call_tool("get_part", {"part_id": 201})
    assert "apply_write_plan" not in names
    assert "plan_structure_changes" not in names
    assert "apply_structure_plan" not in names
    assert len(names) == 50
    assert info.structured_content["ordinary_operations_allowed"] is True
    assert result.is_error is False
    assert writer.posts == []


async def test_combined_write_tool_inventory(make_settings: MakeSettings) -> None:
    writer = WriteServer(MockInventory())
    async with session(make_settings, writer) as client:
        names = [tool.name for tool in (await client.list_tools()).tools]
    assert names[:50] == READ_TOOLS
    assert names[50:] == WRITE_TOOLS


async def test_audit_lines_carry_no_values_or_tokens(
    make_settings: MakeSettings, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="inventree_mcp.audit")
    writer = WriteServer(MockInventory())
    async with session(make_settings, writer, elicitation_callback=confirm(True)) as c:
        p = (await plan(c, [{"template_id": 14, "value": "SECRETVALUE99"}])).structured_content
        await c.call_tool("apply_write_plan", {"plan_id": p["plan_id"], "digest": p["digest"]})
    lines = [r.getMessage() for r in caplog.records if r.name == "inventree_mcp.audit"]
    events = [json.loads(line.removeprefix("AUDIT "))["event"] for line in lines]
    assert events == ["plan_created", "apply_started", "step", "apply_finished"]
    assert all("SECRETVALUE99" not in line and SENTINEL_TOKEN not in line for line in lines)


def test_plan_stores_bound_clients_and_reuse_idle_slots() -> None:
    now = [0.0]
    stores = PlanStores(clock=lambda: now[0], max_clients=2)
    step = PlannedStep(
        index=0,
        action="create_part",
        endpoint="/api/part/",
        changes={"name": "R1"},
        precondition="none",
    )
    stores.for_client("a").create("op", (step,))
    stores.for_client("b").create("op", (step,))
    assert stores.for_client("a") is stores.for_client("a")
    with pytest.raises(PlanError, match="too many clients"):
        stores.for_client("c")
    now[0] += 10_000  # both plans expire: their slots become idle and are reused
    assert len(stores.for_client("c")) == 0
