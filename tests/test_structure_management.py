"""Protocol-level tests for category and parameter structure management.

Only an in-memory InvenTree transport is used.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, cast

import httpx2
import pytest
from mcp import Client
from mcp.client._memory import InMemoryTransport
from mcp.types import ElicitResult

from inventree_mcp.config import Settings
from inventree_mcp.server import create_server

from .helpers import RecordingTransport, json_response
from .inventree_fixtures import info_payload

pytestmark = pytest.mark.anyio
MakeSettings = Callable[..., Settings]

CATEGORY = {
    "pk": 1,
    "name": "Passives",
    "parent": 2,
    "description": "",
    "structural": False,
    "part_count": 3,
    "subcategories": 1,
    "level": 1,
    "path": [{"pk": 2, "name": "Root"}, {"pk": 1, "name": "Passives"}],
}
TEMPLATE = {
    "pk": 2,
    "name": "Tolerance",
    "units": "",
    "description": "",
    "choices": "",
    "checkbox": False,
    "enabled": True,
    "unique": 0,
    "model_type": "part.part",
    "selectionlist": None,
}
ASSIGNMENT = {"pk": 3, "category": 1, "template": 2, "default_value": "5%"}
ENTRY = {
    "id": 5,
    "list": 4,
    "value": "5%",
    "label": "Five percent",
    "description": "",
    "active": True,
}
SELECTION = {
    "pk": 4,
    "name": "Tolerances",
    "description": "",
    "active": True,
    "locked": False,
    "entry_count": 1,
}
CATEGORY_PATH = "/api/part/category/"
TEMPLATE_PATH = "/api/parameter/template/"
ASSIGNMENT_PATH = "/api/part/category/parameters/"
SELECTION_PATH = "/api/selection/"
ENTRY_PATH = "/api/selection/4/entry/"


class StructureAPI:
    def __init__(self) -> None:
        self.category = CATEGORY.copy()
        self.writes: list[tuple[str, str, Any]] = []
        self.rejected = False
        self.ambiguous = False
        self.prompts: list[str] = []
        # Categories, templates and assignments are stateful, so read-back sees what was written.
        self.objects: dict[str, dict[str, Any]] = {
            CATEGORY_PATH + "1/": self.category,
            TEMPLATE_PATH + "2/": TEMPLATE.copy(),
            ASSIGNMENT_PATH + "3/": ASSIGNMENT.copy(),
        }
        self.stored: dict[str, Any] = {}  # InvenTree stores these values instead
        self.keep_deleted = False  # a DELETE answered 204 that did not take effect
        self.unreadable = False  # read-back after a write fails (HTTP 500)

    def persist(self, method: str, path: str, body: Any) -> None:
        if not path.startswith((CATEGORY_PATH, TEMPLATE_PATH)):
            return
        if method == "POST":
            path += "30/"
            defaults = (
                ASSIGNMENT
                if path.startswith(ASSIGNMENT_PATH)
                else TEMPLATE
                if path.startswith(TEMPLATE_PATH)
                else {**CATEGORY, "parent": None}
            )
            self.objects[path] = {**defaults, **body, "pk": 30}
        elif method == "PATCH":
            self.objects[path].update(body)
        elif not self.keep_deleted:
            self.objects.pop(path, None)
            return
        if path in self.objects:
            self.objects[path].update(self.stored)

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if request.method == "GET":
            if self.unreadable and self.writes and path in self.objects:
                return json_response(b'{"detail": "error"}', 500)
            if path in self.objects:
                return json_response(json.dumps(self.objects[path]).encode())
            if path == SELECTION_PATH:
                assert request.url.params["choices"] == "false"
                assert request.url.params["ordering"] == "name"
                return json_response(
                    json.dumps(
                        {
                            "count": 1,
                            "next": None,
                            "previous": None,
                            "results": [SELECTION],
                        }
                    ).encode()
                )
            payload = {
                "/api/": info_payload(),
                SELECTION_PATH + "4/": {**SELECTION, "choices": [ENTRY]},
            }.get(path)
            return json_response(json.dumps(payload).encode(), 200 if payload else 404)

        body = json.loads(request.content) if request.content else None
        self.writes.append((request.method, path, body))
        if self.ambiguous and len(self.writes) == 2:
            raise httpx2.ReadTimeout("synthetic timeout")
        if self.rejected:
            return json_response(
                b'{"name": ["synthetic private error"], "unknown_field": ["x"]}', 400
            )
        self.persist(request.method, path, body)
        if request.method == "DELETE":
            return httpx2.Response(204)
        key = "id" if path.startswith(ENTRY_PATH) else "pk"
        return json_response(
            json.dumps({key: 30}).encode(), 201 if request.method == "POST" else 200
        )

    async def confirm(self, _context: Any, params: Any) -> ElicitResult:
        self.prompts.append(params.message)
        return ElicitResult(action="accept", content={"confirm": True})

    @asynccontextmanager
    async def session(self, settings: MakeSettings, **options: Any) -> AsyncIterator[Client]:
        server = create_server(
            settings(INVENTREE_MCP_WRITE_ENABLED="true"), transport=RecordingTransport(self.handler)
        )
        async with Client(InMemoryTransport(server), **options) as client:
            yield client


async def plan(client: Client, changes: list[dict[str, Any]]) -> dict[str, Any]:
    result = await client.call_tool("plan_structure_changes", {"changes": changes})
    assert result.is_error is False, result.content
    assert result.structured_content is not None
    return cast("dict[str, Any]", result.structured_content)


def binding(planned: dict[str, Any]) -> dict[str, Any]:
    return {"plan_id": planned["plan_id"], "digest": planned["digest"]}


async def test_apply_write_plan_accepts_structure_plans_and_requires_delete_approval(
    make_settings: MakeSettings,
) -> None:
    api = StructureAPI()
    async with api.session(make_settings, elicitation_callback=api.confirm) as client:
        planned = await plan(client, [{"action": "category_delete", "object_id": 1}])
        missing = await client.call_tool("apply_write_plan", binding(planned))
        assert missing.is_error
        assert not api.writes
        result = await client.call_tool(
            "apply_write_plan", {**binding(planned), "confirm_deletions": True}
        )
    assert result.is_error is False, result.content
    assert result.structured_content is not None
    assert result.structured_content["completed"]
    step = result.structured_content["steps"][0]
    assert (step["action"], step["status"], step["object_id"]) == (
        "category_delete",
        "deleted",
        1,
    )
    assert api.writes == [
        ("DELETE", CATEGORY_PATH + "1/", {"delete_child_categories": False, "delete_parts": False})
    ]


@pytest.mark.parametrize(
    ("change", "method", "path", "payload"),
    [
        (
            {"action": "category_create", "fields": {"name": "New", "structural": True}},
            "POST",
            CATEGORY_PATH,
            {"name": "New", "structural": True},
        ),
        (
            {"action": "category_update", "object_id": 1, "changes": {"parent": None}},
            "PATCH",
            CATEGORY_PATH + "1/",
            {"parent": None},
        ),
        (
            {"action": "category_delete", "object_id": 1},
            "DELETE",
            CATEGORY_PATH + "1/",
            {"delete_child_categories": False, "delete_parts": False},
        ),
        (
            {"action": "template_create", "fields": {"name": "Rating", "unique": 2, "units": "V"}},
            "POST",
            TEMPLATE_PATH,
            {"name": "Rating", "unique": 2, "units": "V"},
        ),
        (
            {
                "action": "template_update",
                "object_id": 2,
                "changes": {"selectionlist": None, "choices": "A,B", "model_type": None},
            },
            "PATCH",
            TEMPLATE_PATH + "2/",
            {"selectionlist": None, "choices": "A,B", "model_type": None},
        ),
        ({"action": "template_delete", "object_id": 2}, "DELETE", TEMPLATE_PATH + "2/", None),
        (
            {"action": "assignment_create", "fields": {"category": 1, "template": 2}},
            "POST",
            ASSIGNMENT_PATH,
            {"category": 1, "template": 2},
        ),
        (
            {"action": "assignment_update", "object_id": 3, "changes": {"default_value": ""}},
            "PATCH",
            ASSIGNMENT_PATH + "3/",
            {"default_value": ""},
        ),
        ({"action": "assignment_delete", "object_id": 3}, "DELETE", ASSIGNMENT_PATH + "3/", None),
        (
            {"action": "selection_list_create", "fields": {"name": "New"}},
            "POST",
            SELECTION_PATH,
            {"name": "New"},
        ),
        (
            {"action": "selection_list_update", "object_id": 4, "changes": {"active": False}},
            "PATCH",
            SELECTION_PATH + "4/",
            {"active": False},
        ),
        (
            {
                "action": "selection_entry_create",
                "list_id": 4,
                "fields": {"value": "1%", "label": "One"},
            },
            "POST",
            ENTRY_PATH,
            {"list": 4, "value": "1%", "label": "One"},
        ),
        (
            {
                "action": "selection_entry_update",
                "list_id": 4,
                "object_id": 5,
                "changes": {"label": "Five"},
            },
            "PATCH",
            ENTRY_PATH + "5/",
            {"label": "Five"},
        ),
        (
            {"action": "selection_entry_delete", "list_id": 4, "object_id": 5},
            "DELETE",
            ENTRY_PATH + "5/",
            None,
        ),
    ],
)
async def test_structure_wire_contracts(
    make_settings: MakeSettings,
    change: dict[str, Any],
    method: str,
    path: str,
    payload: dict[str, Any] | None,
) -> None:
    api = StructureAPI()
    async with api.session(make_settings) as client:
        planned = await plan(client, [change])
        assert not api.writes
        assert planned["steps"][0]["change"] == change
        args = binding(planned)
        if method == "DELETE":
            assert planned["requires_delete_approval"]
            missing = await client.call_tool("apply_structure_plan", args)
            assert missing.is_error
            assert not api.writes
            args["confirm_deletions"] = True
        result = await client.call_tool("apply_structure_plan", args)
    assert result.is_error is False, result.content
    assert result.structured_content is not None
    assert result.structured_content["completed"]
    assert api.writes == [(method, path, payload)]


VERIFIED_DETAIL_CHANGES = [
    {"action": "category_create", "fields": {"name": "New", "parent": 1, "structural": True}},
    {"action": "category_update", "object_id": 1, "changes": {"name": "Renamed", "parent": None}},
    {"action": "category_delete", "object_id": 1},
    {"action": "template_create", "fields": {"name": "Rating", "unique": 2, "units": "V"}},
    {"action": "template_update", "object_id": 2, "changes": {"choices": "A,B", "enabled": False}},
    {"action": "template_delete", "object_id": 2},
    {"action": "assignment_create", "fields": {"category": 1, "template": 2}},
    {"action": "assignment_update", "object_id": 3, "changes": {"default_value": "1%"}},
    {"action": "assignment_delete", "object_id": 3},
]


async def apply_one(api: StructureAPI, make_settings: MakeSettings, change: dict[str, Any]) -> Any:
    """Plan and apply one change through apply_write_plan; return the structured result."""
    async with api.session(make_settings) as client:
        planned = await plan(client, [change])
        result = await client.call_tool(
            "apply_write_plan", {**binding(planned), "confirm_deletions": True}
        )
    assert result.is_error is False, result.content
    assert len(api.writes) == 1  # read-back never resends the mutation
    return result.structured_content


@pytest.mark.parametrize("change", VERIFIED_DETAIL_CHANGES)
async def test_detail_mutations_are_verified(
    make_settings: MakeSettings, change: dict[str, Any]
) -> None:
    api = StructureAPI()
    result = await apply_one(api, make_settings, change)
    step = result["steps"][0]
    assert (step["verified"], step["verification_pending"]) == (True, False)
    assert result["completed"] is True
    assert result["verification_unavailable"] is False
    if change["action"].endswith("_create"):
        assert step["object_id"] == 30


@pytest.mark.parametrize("change", VERIFIED_DETAIL_CHANGES)
async def test_detail_mismatches_are_reported(
    make_settings: MakeSettings, change: dict[str, Any]
) -> None:
    api = StructureAPI()
    if change["action"].endswith("_delete"):
        api.keep_deleted = True  # answered 204, but the object is still there
    elif change["action"].startswith("category_"):
        api.stored = {"name": "Other", "parent": 2, "structural": False}
    elif change["action"].startswith("template_"):
        api.stored = {"units": "mV", "choices": "A", "enabled": True}
    else:
        api.stored = {"default_value": "other", "category": 2}
    result = await apply_one(api, make_settings, change)
    step = result["steps"][0]
    assert step["status"] in ("created", "updated", "deleted")
    assert step["verified"] is False
    assert result["completed"] is False
    assert result["verification_unavailable"] is False  # a genuine mismatch, not inconclusive


@pytest.mark.parametrize("change", VERIFIED_DETAIL_CHANGES)
async def test_inconclusive_detail_read_back(
    make_settings: MakeSettings, change: dict[str, Any]
) -> None:
    api = StructureAPI()
    api.unreadable = True
    if change["action"].endswith("_delete"):
        api.keep_deleted = True  # an error read is never taken as confirmed absence
    result = await apply_one(api, make_settings, change)
    step = result["steps"][0]
    assert step["status"] in ("created", "updated", "deleted")  # the mutation still succeeded
    assert step["verified"] is None
    assert result["completed"] is False
    assert result["verification_unavailable"] is True


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_one_confirmation_and_partial_ambiguous_outcome(
    make_settings: MakeSettings,
    mode: str,
) -> None:
    api = StructureAPI()
    api.ambiguous = True
    async with api.session(make_settings, mode=mode, elicitation_callback=api.confirm) as client:
        planned = await plan(
            client,
            [
                {"action": "category_create", "fields": {"name": "New"}},
                {"action": "category_delete", "object_id": 1},
                {"action": "template_create", "fields": {"name": "New"}},
            ],
        )
        args = {**binding(planned), "confirm_deletions": True}
        applied = await client.call_tool("apply_structure_plan", args)
        replay = await client.call_tool("apply_structure_plan", args)
    assert replay.is_error
    assert applied.structured_content is not None, applied.content
    assert not applied.structured_content["completed"]
    assert [s["status"] for s in applied.structured_content["steps"]] == [
        "created",
        "unknown",
        "not_attempted",
    ]
    assert len(api.prompts) == 1
    assert "moves direct parts and child categories" in api.prompts[0]
    assert len(api.writes) == 2


async def test_compare_rejects_stale_update(make_settings: MakeSettings) -> None:
    api = StructureAPI()
    async with api.session(make_settings) as client:
        planned = await plan(
            client,
            [
                {"action": "category_update", "object_id": 1, "changes": {"name": "Replacement"}},
            ],
        )
        api.category["name"] = "Concurrent edit"
        result = await client.call_tool("apply_structure_plan", binding(planned))
    assert result.structured_content is not None
    assert result.structured_content["steps"][0]["status"] == "conflict"
    assert not api.writes


async def test_bounded_selection_list_discovery(make_settings: MakeSettings) -> None:
    async with StructureAPI().session(make_settings) as client:
        result = await client.call_tool("list_selection_lists", {"limit": 1})
    assert result.structured_content is not None, result.content
    assert result.structured_content["selection_lists"] == [
        {
            "selection_list_id": 4,
            "name": "Tolerances",
            "description": "",
            "active": True,
            "locked": False,
            "entry_count": 1,
        }
    ]
    assert result.structured_content["retrieval"]["complete"]


@pytest.mark.parametrize(
    "change",
    [
        {"action": "category_delete", "object_id": True},
        {"action": "category_delete", "object_id": 1, "fields": {"delete_parts": True}},
        {"action": "category_create", "fields": {}},
        {"action": "category_update", "object_id": 1, "changes": {}},
        {"action": "assignment_update", "object_id": 3, "changes": {"template": 4}},
        {
            "action": "selection_entry_update",
            "list_id": "4",
            "object_id": 5,
            "changes": {"active": False},
        },
    ],
)
async def test_invalid_structure_input_sends_no_requests(
    make_settings: MakeSettings,
    change: dict[str, Any],
) -> None:
    api = StructureAPI()
    transport = RecordingTransport(api.handler)
    server = create_server(make_settings(INVENTREE_MCP_WRITE_ENABLED="true"), transport=transport)
    async with Client(InMemoryTransport(server)) as client:
        result = await client.call_tool("plan_structure_changes", {"changes": [change]})
    assert result.is_error
    assert not transport.requests


async def test_rejection_reports_only_allowlisted_field_names(make_settings: MakeSettings) -> None:
    api = StructureAPI()
    api.rejected = True
    async with api.session(make_settings) as client:
        planned = await plan(client, [{"action": "category_create", "fields": {"name": "New"}}])
        result = await client.call_tool("apply_structure_plan", binding(planned))
    assert result.structured_content is not None
    assert result.structured_content["steps"][0]["status"] == "rejected"
    assert result.structured_content["steps"][0]["rejected_fields"] == ["name"]
    assert "synthetic private error" not in str(result.content)


@pytest.mark.parametrize("order", [(3, 1, 2), (2, 1, 3)])
async def test_nested_empty_deletions_accept_only_predicted_tree_changes(
    make_settings: MakeSettings,
    order: tuple[int, ...],
) -> None:
    class EmptyTreeAPI(StructureAPI):
        def __init__(self) -> None:
            super().__init__()
            self.parents: dict[int, int | None] = {2: None, 1: 2, 3: 1}

        def path(self, pk: int) -> list[int]:
            parent = self.parents[pk]
            return [*self.path(parent), pk] if parent is not None else [pk]

        def handler(self, request: httpx2.Request) -> httpx2.Response:
            path = request.url.path
            if not path.startswith(CATEGORY_PATH):
                return super().handler(request)
            pk = int(path.removeprefix(CATEGORY_PATH).strip("/"))
            if request.method == "GET":
                if pk not in self.parents:
                    return json_response(b'{"detail": "Not found."}', 404)
                ancestry = self.path(pk)
                return json_response(
                    json.dumps(
                        {
                            **CATEGORY,
                            "pk": pk,
                            "parent": self.parents[pk],
                            "part_count": 0,
                            "level": len(ancestry) - 1,
                            "path": [{"pk": item, "name": "Category"} for item in ancestry],
                            "subcategories": sum(pk in self.path(key)[:-1] for key in self.parents),
                        }
                    ).encode()
                )
            response = super().handler(request)
            parent = self.parents.pop(pk)
            for child in self.parents:
                if self.parents[child] == pk:
                    self.parents[child] = parent
            return response

    api = EmptyTreeAPI()
    async with api.session(make_settings) as client:
        planned = await plan(
            client, [{"action": "category_delete", "object_id": pk} for pk in order]
        )
        result = await client.call_tool(
            "apply_structure_plan",
            {**binding(planned), "confirm_deletions": True},
        )
    assert result.structured_content is not None
    assert [step["status"] for step in result.structured_content["steps"]] == ["deleted"] * 3
    assert not api.parents


async def test_external_count_change_after_leaf_delete_still_conflicts(
    make_settings: MakeSettings,
) -> None:
    class ConcurrentTreeAPI(StructureAPI):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            if request.method == "GET" and request.url.path == CATEGORY_PATH + "2/":
                return json_response(
                    json.dumps(
                        {
                            **CATEGORY,
                            "pk": 2,
                            "parent": None,
                            "level": 0,
                            "path": [{"pk": 2, "name": "Root"}],
                            "part_count": 0,
                            "subcategories": 1,
                        }
                    ).encode()
                )
            return super().handler(request)

    api = ConcurrentTreeAPI()
    api.category.update(part_count=0, subcategories=0)
    # The leaf goes away, but an external writer adds a new child before the parent check.
    async with api.session(make_settings) as client:
        planned = await plan(
            client,
            [
                {"action": "category_delete", "object_id": 1},
                {"action": "category_delete", "object_id": 2},
            ],
        )
        result = await client.call_tool(
            "apply_structure_plan",
            {**binding(planned), "confirm_deletions": True},
        )
    assert result.structured_content is not None
    assert [step["status"] for step in result.structured_content["steps"]] == [
        "deleted",
        "conflict",
    ]
    assert len(api.writes) == 1


@pytest.mark.parametrize(
    "detail",
    [
        "You do not have permission to perform this action.",
        "private upstream context",
    ],
)
async def test_template_denial_reports_safe_details_and_operation(
    make_settings: MakeSettings,
    detail: str,
) -> None:
    class DenyingAPI(StructureAPI):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            if request.method == "PATCH":
                return json_response(
                    json.dumps(
                        {
                            "detail": detail,
                            "debug": "private upstream context",
                        }
                    ).encode(),
                    403,
                )
            return super().handler(request)

    async with DenyingAPI().session(make_settings) as client:
        planned = await plan(
            client,
            [
                {"action": "category_create", "fields": {"name": "New"}},
                {"action": "template_update", "object_id": 2, "changes": {"units": "V"}},
                {"action": "category_create", "fields": {"name": "Remaining"}},
            ],
        )
        result = await client.call_tool("apply_write_plan", binding(planned))
    assert result.structured_content is not None
    steps = result.structured_content["steps"]
    assert [step["status"] for step in steps] == ["created", "denied", "not_attempted"]
    assert steps[1]["http_status"] == 403
    assert steps[1]["action"] == "template_update"
    assert steps[1]["object_id"] == 2
    assert "staff account" in " ".join(steps[1]["error_details"])
    assert ("InvenTree denied this action." in steps[1]["error_details"]) == detail.startswith(
        "You"
    )
    assert "private upstream context" not in str(result.content)
