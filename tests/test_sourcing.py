"""Manufacturer and supplier management, network-free.

A stateful in-memory InvenTree serves companies, manufacturer parts and supplier parts, so
validation, read-compare, deletion confirmation and read-back run through the real tools.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, cast
from urllib.parse import parse_qs

import httpx2
import pytest
from mcp import Client
from mcp.client._memory import InMemoryTransport

from inventree_mcp.config import Settings
from inventree_mcp.server import create_server
from inventree_mcp.write import sourcing
from inventree_mcp.write.endpoints import MutationEndpoint
from inventree_mcp.write.structure_models import COMPANY_DEPENDENCIES

from .helpers import RecordingTransport, json_response
from .inventree_fixtures import info_payload
from .part_fixtures import PART_BY_PK, encode_exact, part_payload

pytestmark = pytest.mark.anyio
MakeSettings = Callable[..., Settings]


def company(pk: int, name: str, *, manufacturer: bool, supplier: bool) -> dict[str, Any]:
    return {
        "pk": pk,
        "name": name,
        "description": "",
        "website": "",
        "link": "",
        "active": True,
        "is_manufacturer": manufacturer,
        "is_supplier": supplier,
        "is_customer": False,
        "parts_manufactured": 0,
        "parts_supplied": 0,
    }


class SourcingAPI:
    def __init__(self) -> None:
        self.companies = {
            1: company(1, "Mouser", manufacturer=False, supplier=True),
            2: company(2, "Yageo", manufacturer=True, supplier=False),
            3: company(3, "Murata", manufacturer=True, supplier=False),
        }
        self.mps = {
            10: {
                "pk": 10,
                "part": 201,
                "manufacturer": 2,
                "MPN": "RC0402FR-0710KL",
                "description": "",
                "link": "",
            }
        }
        self.sps = {
            20: {
                "pk": 20,
                "part": 201,
                "supplier": 1,
                "SKU": "603-RC0402",
                "manufacturer_part": 10,
                "description": "",
                "link": "",
                "active": True,
            }
        }
        self.writes: list[tuple[str, str, Any]] = []
        self.ignore_patch = False
        self.next_id = 30

    def tables(self) -> dict[str, dict[int, dict[str, Any]]]:
        return {
            "/api/company/": self.companies,
            "/api/company/part/manufacturer/": self.mps,
            "/api/company/part/": self.sps,
        }

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        query = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        if path == "/api/":
            return json_response(json.dumps(info_payload()).encode())
        part = re.fullmatch(r"/api/part/(\d+)/", path)
        if part and request.method == "GET":
            if int(part.group(1)) not in PART_BY_PK:
                return json_response(b'{"detail": "Not found."}', 404)
            payload = part_payload(PART_BY_PK[int(part.group(1))], path_detail=True)
            return json_response(encode_exact(payload))
        detail = re.fullmatch(r"(/api/company/(?:part/manufacturer/|part/)?)(\d+)/", path)
        base, pk = (detail.group(1), int(detail.group(2))) if detail else (path, None)
        table = self.tables()[base]
        if request.method == "GET":
            if pk is not None:
                if pk not in table:
                    return json_response(b'{"detail": "Not found."}', 404)
                return json_response(json.dumps(table[pk]).encode())
            # Native ModelChoiceFilter on a role-limited FK: anything else is HTTP 400.
            role = {
                "/api/company/part/manufacturer/": ("manufacturer", "is_manufacturer"),
                "/api/company/part/": ("supplier", "is_supplier"),
            }.get(base)
            if role is not None and role[0] in query:
                owner = self.companies.get(int(query[role[0]]))
                if owner is None or not owner[role[1]]:
                    return json_response(b'{"filter": ["Select a valid choice."]}', 400)
            rows = [
                r
                for r in table.values()
                if all(
                    str(r.get(k)).lower() == v.lower()
                    for k, v in query.items()
                    if k in ("manufacturer", "supplier", "part", "MPN", "SKU", "manufacturer_part")
                )
                and (query.get("search", "").lower() in json.dumps(r).lower())
                and all(
                    str(r.get(k)).lower() == v
                    for k, v in query.items()
                    if k in ("is_manufacturer", "is_supplier", "active")
                )
            ]
            window = rows[int(query.get("offset", 0)) :][: int(query["limit"])]
            body = {"count": len(rows), "next": None, "previous": None, "results": window}
            return json_response(json.dumps(body).encode())
        body_in: Any = json.loads(request.content) if request.content else None
        self.writes.append((request.method, path, body_in))
        if request.method == "DELETE":
            assert pk is not None
            del table[pk]
            return httpx2.Response(204)
        if request.method == "POST":
            row = {**self._defaults(base), "pk": self.next_id, **body_in}
            table[self.next_id] = row
            self.next_id += 1
            return json_response(json.dumps(row).encode(), 201)
        assert pk is not None
        if not self.ignore_patch:
            table[pk].update(body_in)
        return json_response(json.dumps(table[pk]).encode(), 200)

    @staticmethod
    def _defaults(base: str) -> dict[str, Any]:
        if base == "/api/company/":
            return company(0, "", manufacturer=False, supplier=True)
        if base.endswith("manufacturer/"):
            return {"description": "", "link": ""}
        return {"manufacturer_part": None, "description": "", "link": "", "active": True}

    @asynccontextmanager
    async def session(self, settings: MakeSettings, *, write: bool = True) -> AsyncIterator[Client]:
        env = {"INVENTREE_MCP_WRITE_ENABLED": "true"} if write else {}
        server = create_server(settings(**env), transport=RecordingTransport(self.handler))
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


# ------------------------------------------------------------------------------ reading


async def test_read_tools_find_companies_and_parts(make_settings: MakeSettings) -> None:
    api = SourcingAPI()
    async with api.session(make_settings) as c:
        makers = await call(c, "list_companies", {"is_manufacturer": True})
        assert [x["name"] for x in makers["companies"]] == ["Yageo", "Murata"]
        assert makers["retrieval"]["total_reported"] == 2
        assert (await call(c, "get_company", {"company_id": 1}))["is_supplier"] is True
        mps = await call(c, "list_manufacturer_parts", {"part_id": 201})
        assert [(m["manufacturer_part_id"], m["mpn"]) for m in mps["manufacturer_parts"]] == [
            (10, "RC0402FR-0710KL")
        ]
        sps = await call(c, "list_supplier_parts", {"sku": "603-RC0402"})
        assert sps["supplier_parts"][0]["manufacturer_part_id"] == 10
        assert (await call(c, "get_manufacturer_part", {"manufacturer_part_id": 10}))[
            "part_id"
        ] == 201
        assert (await call(c, "get_supplier_part", {"supplier_part_id": 20}))["sku"] == "603-RC0402"
        # not ordered by a unique key upstream: a partial window is never reported complete
        window = await call(c, "list_companies", {"limit": 1})
        assert window["retrieval"]["complete"] is False
    assert api.writes == []


async def test_company_read_tools_do_not_need_write_mode(make_settings: MakeSettings) -> None:
    api = SourcingAPI()
    async with api.session(make_settings, write=False) as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert {"list_companies", "list_manufacturer_parts"} <= names
    assert "plan_structure_changes" not in names


async def test_invalid_company_role_filter_is_actionable(make_settings: MakeSettings) -> None:
    api = SourcingAPI()
    async with api.session(make_settings) as client:
        result = await client.call_tool("list_companies", {"is_supplier": "yes"})
    assert result.is_error is True
    assert "use true or false" in str(result.content)


@pytest.mark.parametrize(
    ("tool", "args", "expected"),
    [
        ("list_supplier_parts", {"supplier_id": 2}, "select a company with is_supplier=true"),
        (
            "list_manufacturer_parts",
            {"manufacturer_id": 1},
            "select a company with is_manufacturer=true",
        ),
        ("list_supplier_parts", {"supplier_id": 99}, "[not_found]"),
        ("list_manufacturer_parts", {"manufacturer_id": 99}, "[not_found]"),
    ],
)
async def test_rejected_company_role_filters_are_explained(
    make_settings: MakeSettings, tool: str, args: dict[str, Any], expected: str
) -> None:
    api = SourcingAPI()
    async with api.session(make_settings) as client:
        result = await client.call_tool(tool, args)
    assert result.is_error is True
    text = str(result.content[0].text)  # type: ignore[union-attr]
    assert expected in text
    assert "Select a valid choice" not in text


# ---------------------------------------------------------------------- create and update


@pytest.mark.parametrize(
    ("role", "manufacturer", "supplier"),
    [("is_manufacturer", True, False), ("is_supplier", False, True)],
)
async def test_company_creation_explicit_defaults_and_readback(
    make_settings: MakeSettings, role: str, manufacturer: bool, supplier: bool
) -> None:
    api = SourcingAPI()
    async with api.session(make_settings) as client:
        planned = await plan(
            client, [{"action": "company_create", "fields": {"name": "New", role: True}}]
        )
        fields = planned["steps"][0]["change"]["fields"]
        assert fields == {
            "name": "New",
            "description": "",
            "website": "",
            "link": "",
            "active": True,
            "is_manufacturer": manufacturer,
            "is_supplier": supplier,
            "is_customer": False,
        }
        result = await apply(client, planned)
    assert api.writes[0][2] == fields
    assert result["steps"][0]["verified"] is True
    assert api.companies[30]["is_manufacturer"] is manufacturer
    assert api.companies[30]["is_supplier"] is supplier


async def test_company_creation_detects_unplanned_role(make_settings: MakeSettings) -> None:
    class WrongRoleAPI(SourcingAPI):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            response = super().handler(request)
            if request.method == "POST" and request.url.path == "/api/company/":
                self.companies[30]["is_supplier"] = True
            return response

    api = WrongRoleAPI()
    async with api.session(make_settings) as client:
        planned = await plan(
            client,
            [{"action": "company_create", "fields": {"name": "New", "is_manufacturer": True}}],
        )
        result = await apply(client, planned)
    assert result["completed"] is False
    assert result["steps"][0]["verified"] is False


@pytest.mark.parametrize(
    ("table", "action", "object_id"),
    [
        ("companies", "company_update", 2),
        ("mps", "manufacturer_part_update", 10),
        ("sps", "supplier_part_update", 20),
    ],
)
@pytest.mark.parametrize("field", ["description", "link"])
async def test_sourcing_null_and_empty_snapshots_are_equivalent(
    make_settings: MakeSettings, table: str, action: str, object_id: int, field: str
) -> None:
    api = SourcingAPI()
    row = getattr(api, table)[object_id]
    row[field] = None
    async with api.session(make_settings) as client:
        planned = await plan(
            client, [{"action": action, "object_id": object_id, "changes": {"description": "x"}}]
        )
        row[field] = ""
        result = await apply(client, planned)
    assert result["completed"] is True
    assert result["steps"][0]["verified"] is True


async def test_register_mpn_and_sku_for_a_part_with_readback(make_settings: MakeSettings) -> None:
    api = SourcingAPI()
    async with api.session(make_settings) as c:
        planned = await plan(
            c,
            [
                {
                    "action": "manufacturer_part_create",
                    "fields": {"part": 202, "manufacturer": 3, "MPN": "GRM155R71C104KA88D"},
                },
                {
                    "action": "supplier_part_create",
                    "fields": {
                        "part": 201,
                        "supplier": 1,
                        "SKU": "603-NEW",
                        "manufacturer_part": 10,
                        "link": "https://example.test/p/1",
                    },
                },
            ],
        )
        assert api.writes == []
        result = await apply(c, planned)
    assert result["completed"] is True
    assert [(s["status"], s["verified"]) for s in result["steps"]] == [("created", True)] * 2
    assert api.writes == [
        (
            "POST",
            "/api/company/part/manufacturer/",
            {"part": 202, "manufacturer": 3, "MPN": "GRM155R71C104KA88D"},
        ),
        (
            "POST",
            "/api/company/part/",
            {
                "part": 201,
                "supplier": 1,
                "SKU": "603-NEW",
                "manufacturer_part": 10,
                "link": "https://example.test/p/1",
            },
        ),
    ]


async def test_associations_and_identifiers_are_validated(make_settings: MakeSettings) -> None:
    api = SourcingAPI()
    strict: list[dict[str, Any]] = [
        {"action": "company_delete", "object_id": 1, "fields": {}},
        {
            "action": "manufacturer_part_create",
            "fields": {"part": 201, "manufacturer": 2, "MPN": "a\nb"},
        },
        {
            "action": "supplier_part_create",
            "fields": {"part": 201, "supplier": 1, "SKU": "L", "link": "javascript:alert(1)"},
        },
    ]
    bad: list[dict[str, Any]] = [
        # a supplier is not a manufacturer
        {
            "action": "manufacturer_part_create",
            "fields": {"part": 201, "manufacturer": 1, "MPN": "X"},
        },
        # the MPN exists for this manufacturer (case-insensitive)
        {
            "action": "manufacturer_part_create",
            "fields": {"part": 202, "manufacturer": 2, "MPN": "rc0402fr-0710kl"},
        },
        # the SKU exists for this supplier
        {
            "action": "supplier_part_create",
            "fields": {"part": 202, "supplier": 1, "SKU": "603-RC0402"},
        },
        # a manufacturer is not a supplier
        {"action": "supplier_part_create", "fields": {"part": 201, "supplier": 2, "SKU": "S"}},
        # manufacturer part 10 belongs to part 201, not 202
        {
            "action": "supplier_part_create",
            "fields": {"part": 202, "supplier": 1, "SKU": "S2", "manufacturer_part": 10},
        },
        # a company must have a role; names are unique
        {"action": "company_create", "fields": {"name": "Nobody"}},
        {"action": "company_create", "fields": {"name": "mouser", "is_supplier": True}},
    ]
    async with api.session(make_settings) as c:
        for change in bad:
            assert "[invalid_input]" in await refused(c, [change]), change
        assert "is_manufacturer=true" in await refused(c, [bad[0]])
        assert "different MPN" in await refused(c, [bad[1]])
        assert "different SKU" in await refused(c, [bad[2]])
        assert "associated with the same base part" in await refused(c, [bad[4]])
        for change in strict:
            assert "validation error" in await refused(c, [change]), change
        unknown = {
            "action": "manufacturer_part_create",
            "fields": {"part": 9999, "manufacturer": 2, "MPN": "Q"},
        }
        assert "[not_found]" in await refused(c, [unknown])
    assert api.writes == []


async def test_update_company_and_parts_send_only_changes(make_settings: MakeSettings) -> None:
    api = SourcingAPI()
    async with api.session(make_settings) as c:
        planned = await plan(
            c,
            [
                {"action": "company_create", "fields": {"name": "Vishay", "is_manufacturer": True}},
                {
                    "action": "company_update",
                    "object_id": 2,
                    "changes": {"website": "https://yageo.test"},
                },
                {
                    "action": "manufacturer_part_update",
                    "object_id": 10,
                    "changes": {"MPN": "RC0402FR-0710KLX"},
                },
                {
                    "action": "supplier_part_update",
                    "object_id": 20,
                    "changes": {"manufacturer_part": None},
                },
            ],
        )
        result = await apply(c, planned)
    assert result["completed"] is True
    assert [s["status"] for s in result["steps"]] == ["created", "updated", "updated", "updated"]
    assert api.writes[1:] == [
        ("PATCH", "/api/company/2/", {"website": "https://yageo.test"}),
        ("PATCH", "/api/company/part/manufacturer/10/", {"MPN": "RC0402FR-0710KLX"}),
        ("PATCH", "/api/company/part/20/", {"manufacturer_part": None}),
    ]


async def test_stale_snapshot_is_a_conflict_and_failed_readback_is_incomplete(
    make_settings: MakeSettings,
) -> None:
    api = SourcingAPI()
    async with api.session(make_settings) as c:
        planned = await plan(
            c,
            [
                {
                    "action": "manufacturer_part_update",
                    "object_id": 10,
                    "changes": {"description": "d"},
                }
            ],
        )
        api.mps[10]["MPN"] = "changed elsewhere"
        stale = await apply(c, planned)
        assert stale["steps"][0]["status"] == "conflict"
        assert stale["completed"] is False
        assert api.writes == []
        api.mps[10]["MPN"] = "RC0402FR-0710KL"
        api.ignore_patch = True  # InvenTree answers 200 but stores nothing
        second = await plan(
            c,
            [
                {
                    "action": "manufacturer_part_update",
                    "object_id": 10,
                    "changes": {"description": "d"},
                }
            ],
        )
        result = await apply(c, second)
    assert result["steps"][0]["status"] == "updated"
    assert result["steps"][0]["verified"] is False
    assert result["completed"] is False


@pytest.mark.parametrize("apply_tool", ["apply_write_plan", "apply_structure_plan"])
@pytest.mark.parametrize(
    ("action", "object_id", "path"),
    [
        ("company_update", 2, "/api/company/2/"),
        ("manufacturer_part_update", 10, "/api/company/part/manufacturer/10/"),
        ("supplier_part_update", 20, "/api/company/part/20/"),
    ],
)
async def test_sourcing_failures_preserve_diagnostics_and_partial_results(
    make_settings: MakeSettings, apply_tool: str, action: str, object_id: int, path: str
) -> None:
    class DenyingAPI(SourcingAPI):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            if request.method == "PATCH" and request.url.path == path:
                self.writes.append((request.method, path, None))
                return json_response(
                    b'{"detail":"You do not have permission to perform this action.",'
                    b'"debug":"private upstream context"}',
                    403,
                )
            return super().handler(request)

    api = DenyingAPI()
    async with api.session(make_settings) as client:
        planned = await plan(
            client,
            [
                {"action": "company_update", "object_id": 1, "changes": {"description": "first"}},
                {"action": action, "object_id": object_id, "changes": {"description": "second"}},
                {"action": "company_update", "object_id": 3, "changes": {"description": "last"}},
            ],
        )
        result = await call(
            client, apply_tool, {"plan_id": planned["plan_id"], "digest": planned["digest"]}
        )
    assert result["completed"] is False
    first, failed, later = result["steps"]
    assert (first["status"], first["verified"], first["http_status"]) == ("updated", True, 200)
    assert (failed["status"], failed["action"], failed["object_id"], failed["http_status"]) == (
        "denied",
        action,
        object_id,
        403,
    )
    assert failed["error_details"] == ["InvenTree denied this action."]
    assert "private upstream context" not in str(result)
    assert later["status"] == "not_attempted"
    assert len(api.writes) == 2


@pytest.mark.parametrize("apply_tool", ["apply_write_plan", "apply_structure_plan"])
async def test_sourcing_readback_unavailable_preserves_success(
    make_settings: MakeSettings, apply_tool: str
) -> None:
    class NoReadbackAPI(SourcingAPI):
        changed = False

        def handler(self, request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/api/company/2/":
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
            client, [{"action": "company_update", "object_id": 2, "changes": {"description": "x"}}]
        )
        result = await call(
            client, apply_tool, {"plan_id": planned["plan_id"], "digest": planned["digest"]}
        )
    assert result["completed"] is False
    assert (result["steps"][0]["status"], result["steps"][0]["http_status"]) == ("updated", 200)
    assert result["steps"][0]["verified"] is None
    if apply_tool == "apply_write_plan":
        assert result["verification_unavailable"] is True


# ------------------------------------------------------------------------------ deletion


async def test_deleting_manufacturer_and_supplier_parts_needs_explicit_confirmation(
    make_settings: MakeSettings,
) -> None:
    api = SourcingAPI()
    async with api.session(make_settings) as c:
        planned = await plan(
            c,
            [
                {"action": "supplier_part_delete", "object_id": 20},
                {"action": "manufacturer_part_delete", "object_id": 10},
            ],
        )
        assert planned["requires_delete_approval"] is True
        assert planned["steps"][1]["before"]["supplier_parts"] == 1  # shown before deleting
        assert "also deletes linked supplier parts" in planned["summary"]
        assert "price breaks" in planned["summary"]
        assert "Other dependencies are not fully known" in planned["summary"]
        refusal = await c.call_tool(
            "apply_write_plan", {"plan_id": planned["plan_id"], "digest": planned["digest"]}
        )
        assert refusal.is_error is True
        assert api.writes == []
        result = await apply(c, planned, confirm_deletions=True)
    assert result["completed"] is True
    assert [(s["status"], s["verified"]) for s in result["steps"]] == [("deleted", True)] * 2
    assert api.writes == [
        ("DELETE", "/api/company/part/20/", None),
        ("DELETE", "/api/company/part/manufacturer/10/", None),
    ]
    assert api.mps == {}
    assert api.sps == {}


async def test_manufacturer_deletion_detects_new_dependents_after_earlier_plan_step(
    make_settings: MakeSettings,
) -> None:
    class ConcurrentAPI(SourcingAPI):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            response = super().handler(request)
            if request.method == "DELETE" and request.url.path == "/api/company/part/20/":
                self.sps[21] = {
                    "pk": 21,
                    "part": 201,
                    "supplier": 1,
                    "SKU": "new",
                    "manufacturer_part": 10,
                    "description": "",
                    "link": "",
                    "active": True,
                }
            return response

    api = ConcurrentAPI()
    async with api.session(make_settings) as client:
        planned = await plan(
            client,
            [
                {"action": "supplier_part_delete", "object_id": 20},
                {"action": "manufacturer_part_delete", "object_id": 10},
            ],
        )
        result = await apply(client, planned, confirm_deletions=True)
    assert [step["status"] for step in result["steps"]] == ["deleted", "conflict"]
    assert result["completed"] is False
    assert 10 in api.mps


async def test_manufacturer_deletion_after_planned_supplier_unlink(
    make_settings: MakeSettings,
) -> None:
    api = SourcingAPI()
    async with api.session(make_settings) as client:
        planned = await plan(
            client,
            [
                {
                    "action": "supplier_part_update",
                    "object_id": 20,
                    "changes": {"manufacturer_part": None},
                },
                {"action": "manufacturer_part_delete", "object_id": 10},
            ],
        )
        result = await apply(client, planned, confirm_deletions=True)
    assert result["completed"] is True
    assert [step["status"] for step in result["steps"]] == ["updated", "deleted"]


async def test_manufacturer_deletion_after_planned_supplier_creation(
    make_settings: MakeSettings,
) -> None:
    api = SourcingAPI()
    async with api.session(make_settings) as client:
        planned = await plan(
            client,
            [
                {
                    "action": "supplier_part_create",
                    "fields": {
                        "part": 201,
                        "supplier": 1,
                        "SKU": "new",
                        "manufacturer_part": 10,
                    },
                },
                {"action": "manufacturer_part_delete", "object_id": 10},
            ],
        )
        result = await apply(client, planned, confirm_deletions=True)
    assert result["completed"] is True
    assert [step["status"] for step in result["steps"]] == ["created", "deleted"]


async def test_company_delete_endpoints_are_allowlisted() -> None:
    assert [
        e.name
        for e in MutationEndpoint
        if e.value.path.startswith("/api/company/") and e.value.method == "DELETE"
    ] == [
        "COMPANY_DELETE",
        "MANUFACTURER_PART_DELETE",
        "SUPPLIER_PART_DELETE",
        "SUPPLIER_PRICE_BREAK_DELETE",
    ]


async def test_too_many_sourcing_changes_are_refused(make_settings: MakeSettings) -> None:
    api = SourcingAPI()
    changes: list[dict[str, Any]] = [
        {"action": "company_update", "object_id": i, "changes": {"description": "d"}}
        for i in (1, 2, 3)
    ]
    changes += [
        {"action": "manufacturer_part_update", "object_id": 10, "changes": {"description": "d"}},
        {"action": "supplier_part_update", "object_id": 20, "changes": {"description": "d"}},
        {"action": "company_create", "fields": {"name": "A", "is_supplier": True}},
        {"action": "company_create", "fields": {"name": "B", "is_supplier": True}},
    ]
    async with api.session(make_settings) as c:
        assert "[invalid_input]" in await refused(c, changes)
    assert api.writes == []


# ---------------------------------------------------------------------- company deletion

DEPENDENCY_PATHS = (
    "/api/company/price-break/",
    "/api/company/contact/",
    "/api/company/address/",
    "/api/order/po/",
    "/api/order/so/",
    "/api/order/ro/",
    "/api/stock/",
)


class CompanyDeletionAPI(SourcingAPI):
    """Adds the dependency lists a company deletion plan counts. A count of None fails."""

    def __init__(self) -> None:
        super().__init__()
        self.counts: dict[str, int | None] = {}
        self.queries: list[tuple[str, frozenset[str]]] = []
        self.keep_deleted = False  # DELETE answered 204, but the company is still there

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        query = parse_qs(request.url.query.decode())
        if request.method == "GET" and path in DEPENDENCY_PATHS + tuple(self.tables()):
            self.queries.append((path, frozenset(query) - {"limit", "offset"}))
        if request.method == "GET" and path in DEPENDENCY_PATHS:
            count = self.counts.get(path, 0)
            if count is None:
                return json_response(b'{"detail": "error"}', 400)
            body = {"count": count, "next": None, "previous": None, "results": [{"pk": 1}][:count]}
            return json_response(json.dumps(body).encode())
        if request.method == "DELETE" and self.keep_deleted:
            self.writes.append(("DELETE", path, None))
            return httpx2.Response(204)
        return super().handler(request)


def test_company_dependency_names_match_filters() -> None:
    assert tuple(sourcing.COMPANY_DEPENDENCY_FILTERS) == COMPANY_DEPENDENCIES


async def test_unused_inactive_company_is_deleted_and_verified(make_settings: MakeSettings) -> None:
    api = CompanyDeletionAPI()
    api.companies[3]["active"] = False  # Murata: a manufacturer with no parts
    async with api.session(make_settings) as c:
        planned = await plan(c, [{"action": "company_delete", "object_id": 3}])
        before = planned["steps"][0]["before"]
        assert before["active"] is False
        assert before["manufacturer_parts"] == 0
        assert before["contacts"] == before["addresses"] == before["supplier_price_breaks"] == 0
        # Role-limited native filters are not queried for roles the company lacks.
        assert before["supplier_parts"] is None
        assert before["purchase_orders"] is None
        assert before["sales_orders"] is None
        assert ("/api/company/part/", frozenset({"supplier"})) not in api.queries
        assert planned["requires_delete_approval"] is True
        assert "Company deletion is permanent" in planned["summary"]
        assert "dependency information is incomplete" in planned["summary"]
        denied = await c.call_tool(
            "apply_write_plan", {"plan_id": planned["plan_id"], "digest": planned["digest"]}
        )
        assert denied.is_error
        assert api.writes == []
        result = await apply(c, planned, confirm_deletions=True)
    step = result["steps"][0]
    assert (step["status"], step["verified"], result["completed"]) == ("deleted", True, True)
    assert api.writes == [("DELETE", "/api/company/3/", None)]
    assert 3 not in api.companies


async def test_company_dependencies_are_reported(make_settings: MakeSettings) -> None:
    api = CompanyDeletionAPI()
    api.companies[1].update(active=False, is_customer=True)  # Mouser: supplier of SP 20
    api.counts = {
        "/api/company/contact/": 2,
        "/api/order/po/": 1,
        "/api/order/so/": 3,
        "/api/company/price-break/": None,  # lookup fails
    }
    async with api.session(make_settings) as c:
        planned = await plan(c, [{"action": "company_delete", "object_id": 1}])
    before = planned["steps"][0]["before"]
    assert before["supplier_parts"] == 1
    assert before["contacts"] == 2
    assert before["purchase_orders"] == 1
    assert before["sales_orders"] == 3
    assert before["return_orders"] == before["customer_stock_items"] == 0
    assert before["supplier_price_breaks"] is None
    assert before["manufacturer_parts"] is None  # not a manufacturer
    assert "dependency information is incomplete" in planned["summary"]
    assert api.writes == []


async def test_active_company_cannot_be_planned_for_deletion(make_settings: MakeSettings) -> None:
    api = CompanyDeletionAPI()
    async with api.session(make_settings) as c:
        message = await refused(c, [{"action": "company_delete", "object_id": 1}])
    assert "deactivate the company" in message
    assert api.writes == []


@pytest.mark.parametrize("outcome", ["still_present", "dependency_changed"])
async def test_company_deletion_failures_are_reported(
    make_settings: MakeSettings, outcome: str
) -> None:
    api = CompanyDeletionAPI()
    api.companies[3]["active"] = False
    async with api.session(make_settings) as c:
        planned = await plan(c, [{"action": "company_delete", "object_id": 3}])
        if outcome == "still_present":
            api.keep_deleted = True
        else:
            api.counts["/api/company/contact/"] = 1  # added after planning
        result = await apply(c, planned, confirm_deletions=True)
    step = result["steps"][0]
    assert result["completed"] is False
    if outcome == "still_present":
        assert (step["status"], step["verified"]) == ("deleted", False)
        assert api.writes == [("DELETE", "/api/company/3/", None)]
    else:
        assert step["status"] == "conflict"
        assert api.writes == []


async def test_company_deletions_per_plan_are_bounded(make_settings: MakeSettings) -> None:
    api = CompanyDeletionAPI()
    changes = [{"action": "company_delete", "object_id": pk} for pk in (1, 2, 3)]
    async with api.session(make_settings) as c:
        message = await refused(c, changes)
    assert "at most 2 company deletions" in message
    assert api.queries == []
