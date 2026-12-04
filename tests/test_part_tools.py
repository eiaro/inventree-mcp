"""MCP protocol tests for the part, stock and audit tools.

Every call goes through the SDK client over ``InMemoryTransport`` against the synthetic
inventory (``part_fixtures``), and every successful output is validated against its
advertised schema. Quantities are checked as exact decimal strings.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import jsonschema  # type: ignore[import-untyped]  # transitive dependency of mcp; no stubs
import pytest
from mcp import Client
from mcp.client._memory import InMemoryTransport
from mcp.types import TextContent

from inventree_mcp.config import Settings
from inventree_mcp.inventory.decimals import DECIMAL_PATTERN
from inventree_mcp.server import create_server

from .category_fixtures import ASSIGNMENTS, assignment_payload, envelope, validate
from .conftest import SENTINEL_TOKEN
from .helpers import RecordingTransport
from .inventree_fixtures import info_payload
from .part_fixtures import (
    LOCATIONS,
    PARAMETERS,
    PARTS,
    SELECTION_LIST,
    STOCK,
    MockInventory,
    location_payload,
    parameter_payload,
    part_payload,
    stock_payload,
)

MakeSettings = Callable[..., Settings]
pytestmark = pytest.mark.anyio
SENTINEL_FRAGMENT = SENTINEL_TOKEN.split("-", 2)[2]
NEW_TOOLS = (
    "search_parts",
    "get_part",
    "get_part_parameters",
    "get_part_stock",
    "list_stock_locations",
    "list_template_assignments",
    "get_selection_list",
)


class Harness:
    def __init__(self, make_settings: MakeSettings) -> None:
        self.inventree = MockInventory()
        self.transport = RecordingTransport(self.inventree.handler)
        self.make_settings = make_settings
        self.schemas: dict[str, Any] = {}

    async def _no_sleep(self, seconds: float) -> None:
        return None

    @asynccontextmanager
    async def client(self, **limits: Any) -> AsyncIterator[Client]:
        server = create_server(
            self.make_settings(),
            transport=self.transport,
            sleep=self._no_sleep,
            random_fraction=lambda: 0.5,
            **limits,
        )
        async with Client(InMemoryTransport(server)) as client:
            for tool in (await client.list_tools()).tools:
                self.schemas[tool.name] = tool.output_schema
            yield client

    async def call(self, name: str, arguments: dict[str, Any], **limits: Any) -> Any:
        async with self.client(**limits) as client:
            result = await client.call_tool(name, arguments)
        if not result.is_error:
            jsonschema.validate(result.structured_content, self.schemas[name])
            text = result.content[0]
            assert isinstance(text, TextContent)
            assert json.loads(text.text) == result.structured_content
        return result

    async def data(self, name: str, arguments: dict[str, Any], **limits: Any) -> dict[str, Any]:
        result = await self.call(name, arguments, **limits)
        assert result.is_error is False, result.content
        return result.structured_content  # type: ignore[no-any-return]

    def queries(self, path: str) -> list[dict[str, list[str]]]:
        return self.inventree.calls_to(path)


@pytest.fixture
def harness(make_settings: MakeSettings) -> Harness:
    return Harness(make_settings)


def error_text(result: Any) -> str:
    assert result.is_error is True
    return "".join(part.text for part in result.content)


# -------------------------------------------------------------------- fixture realism


def test_fixtures_conform_to_the_v570_schema() -> None:
    for p in PARTS:
        validate(part_payload(p), "Part")
    for row in PARAMETERS:
        if row[3] == "":
            # Real data, but outside the *write* schema (minLength 1): InvenTree's
            # copy_category_parameters bulk-creates parameters from blank category defaults
            # without validation (part/models.py, 1.7.4). Everything else must conform.
            with pytest.raises(jsonschema.ValidationError, match="should be non-empty"):
                validate(parameter_payload(row), "Parameter")
            continue
        validate(parameter_payload(row), "Parameter")
    for stock_row in STOCK:
        validate(stock_payload(stock_row), "StockItem")
    for loc in LOCATIONS:
        validate(location_payload(loc), "Location")
    validate(SELECTION_LIST, "SelectionList")
    validate(envelope([part_payload(p) for p in PARTS], 0, 3), "PaginatedPartList")
    validate(envelope([stock_payload(r) for r in STOCK], 0, 3), "PaginatedStockItemList")


# ------------------------------------------------------------------------- discovery


async def test_new_tools_are_strict_read_only_and_decimal_typed(harness: Harness) -> None:
    async with harness.client() as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    for name in NEW_TOOLS:
        tool = tools[name]
        assert tool.input_schema["additionalProperties"] is False
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False
        assert "read-only" in (tool.description or "") or name == "get_part_parameters"
    part_schema = tools["get_part"].output_schema
    stock_schema = tools["get_part_stock"].output_schema
    search_schema = tools["search_parts"].input_schema
    assert part_schema is not None
    assert stock_schema is not None
    stock = part_schema["$defs"]["StockSummary"]["properties"]
    assert stock["unallocated_stock"]["anyOf"][0] == {
        "type": "string",
        "pattern": DECIMAL_PATTERN,
        "description": "Decimal number encoded as a string (positional notation).",
    }
    item = stock_schema["$defs"]["StockItem"]["properties"]
    assert item["quantity"]["type"] == "string"
    assert item["quantity"]["pattern"] == DECIMAL_PATTERN
    filters = search_schema["$defs"]["ParameterFilterInput"]
    assert filters["additionalProperties"] is False


# ---------------------------------------------------------------------- search_parts


async def test_search_by_text(harness: Harness) -> None:
    data = await harness.data("search_parts", {"search": "0402"})
    assert [p["name"] for p in data["parts"]] == ["GRM155R71C104KA88D", "RC0402FR-0710KL"]
    resistor = data["parts"][1]
    assert resistor["ipn"] == "R-10K-0402"
    assert resistor["category"]["category_path"] == ["Electronics", "Passives", "Resistors"]
    assert resistor["total_in_stock"] == "1255"
    assert resistor["unallocated_stock"] == "1155"
    assert resistor["flags"]["component"] is True
    assert harness.queries("/api/part/")[0]["ordering"] == ["name,id"]


async def test_search_by_exact_ipn_for_duplicate_checks(harness: Harness) -> None:
    data = await harness.data("search_parts", {"ipn": "c-100n-0402"})
    assert [p["part_id"] for p in data["parts"]] == [202]
    assert harness.queries("/api/part/")[0]["IPN"] == ["c-100n-0402"]


async def test_search_by_category_with_and_without_subcategories(harness: Harness) -> None:
    below = await harness.data("search_parts", {"category_id": 2})
    assert sorted(p["part_id"] for p in below["parts"]) == [201, 202, 206]
    direct = await harness.data("search_parts", {"category_id": 2, "include_subcategories": False})
    assert direct["parts"] == []
    assert direct["retrieval"]["complete"] is True


async def test_search_active_only(harness: Harness) -> None:
    data = await harness.data("search_parts", {"category_id": 3, "active": True})
    assert [p["part_id"] for p in data["parts"]] == [201]


async def test_part_without_category(harness: Harness) -> None:
    data = await harness.data("search_parts", {"search": "screw"})
    assert data["parts"][0]["category"] is None


async def test_native_parameter_filters(harness: Harness) -> None:
    data = await harness.data(
        "search_parts",
        {
            "category_id": 4,
            "parameter_filters": [
                {"template_id": 11, "operator": "gte", "value": "100nF"},
                {"template_id": 14, "operator": "gte", "value": "16V"},
                {"template_id": 16, "value": "X7R"},
                {"template_id": 12, "value": "0402"},
            ],
        },
    )
    assert [p["part_id"] for p in data["parts"]] == [202]
    sent = harness.queries("/api/part/")[0]
    assert sent["parameter_11_gte"] == ["100nF"]
    assert sent["parameter_14_gte"] == ["16V"]
    assert sent["parameter_16"] == ["X7R"]
    assert sent["parameter_12"] == ["0402"]
    assert data["parameter_filters"] == [
        "parameter_11_gte=100nF",
        "parameter_14_gte=16V",
        "parameter_16=X7R",
        "parameter_12=0402",
    ]


async def test_range_query_uses_min_and_max_templates(harness: Harness) -> None:
    """A supported-value range question is two native filters on a min and a max template."""
    data = await harness.data(
        "search_parts",
        {
            "parameter_filters": [
                {"template_id": 11, "operator": "lte", "value": "12V"},
                {"template_id": 14, "operator": "gte", "value": "12V"},
            ]
        },
    )
    sent = harness.queries("/api/part/")[0]
    assert sent["parameter_11_lte"] == ["12V"]
    assert sent["parameter_14_gte"] == ["12V"]
    assert data["parameter_filters"] == ["parameter_11_lte=12V", "parameter_14_gte=12V"]


async def test_search_window(harness: Harness) -> None:
    data = await harness.data("search_parts", {"limit": 2})
    r = data["retrieval"]
    assert (r["returned"], r["total_reported"], r["has_more"], r["next_offset"]) == (2, 7, True, 2)


async def test_search_unknown_category_is_not_found(harness: Harness) -> None:
    assert "[not_found]" in error_text(await harness.call("search_parts", {"category_id": 999}))


@pytest.mark.parametrize(
    "arguments",
    [
        {"parameter_filters": [{"template_id": 11, "operator": "regex", "value": "x"}]},
        {"parameter_filters": [{"template_id": 11, "value": "x", "extra": 1}]},
        {"parameter_filters": [{"template_id": 0, "value": "x"}]},
        {"parameter_filters": [{"template_id": True, "value": "x"}]},
        {"parameter_filters": [{"template_id": 11, "value": ""}]},
        {"parameter_filters": [{"template_id": 11, "value": "a\tb"}]},
        {"parameter_filters": [{"template_id": i, "value": "x"} for i in range(1, 7)]},
        {
            "parameter_filters": [
                {"template_id": 11, "value": "1"},
                {"template_id": 11, "value": "2"},
            ]
        },
        {"ipn": ""},
        {"ipn": "x" * 101},
        {"limit": 0},
        {"limit": 101},
        {"category_id": -1},
        {"include_subcategories": "yes"},
        {"filter": "name__icontains=x"},
    ],
)
async def test_invalid_search_inputs_make_no_request(
    harness: Harness, arguments: dict[str, Any]
) -> None:
    result = await harness.call("search_parts", arguments)
    assert result.is_error is True
    assert harness.inventree.requests == []


# -------------------------------------------------------------------------- get_part


async def test_get_part_stock_summary_and_definitions(harness: Harness) -> None:
    data = await harness.data("get_part", {"part_id": 201})
    stock = data["stock"]
    assert stock["in_stock"] == "1255"
    assert stock["external_stock"] == "250"
    assert stock["allocated_to_build_orders"] == "100"
    assert stock["unallocated_stock"] == "1155"
    assert stock["on_order"] == "0"
    assert any("NOT usable or available" in d for d in stock["definitions"])
    assert data["minimum_stock"] == "500"
    assert data["stock_item_count"] == 4


async def test_get_template_part_reports_variant_stock_separately(harness: Harness) -> None:
    stock = (await harness.data("get_part", {"part_id": 204}))["stock"]
    assert (stock["in_stock"], stock["variant_stock"], stock["total_in_stock"]) == ("2", "3", "5")


async def test_get_bulk_part_keeps_fractional_digits(harness: Harness) -> None:
    data = await harness.data("get_part", {"part_id": 203})
    assert data["units"] == "g"
    assert data["stock"]["in_stock"] == "734.375"


async def test_get_missing_part(harness: Harness) -> None:
    assert "[not_found]" in error_text(await harness.call("get_part", {"part_id": 999}))


# ---------------------------------------------------------------- get_part_parameters


def by_template(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {p["template"]["name"]: p for p in data["parameters"]}


async def test_parameter_values_and_numeric_representation(harness: Harness) -> None:
    data = await harness.data("get_part_parameters", {"part_id": 202})
    params = by_template(data)
    assert params["Capacitance"]["stored_value"] == "100nF"
    assert params["Capacitance"]["numeric_value"] == "0.0000001"  # upstream JSON 1E-7
    assert params["Capacitance"]["template"]["units"] == "F"
    assert params["Rated Voltage"]["numeric_value"] == "16.0"
    assert params["Dielectric"]["numeric_value"] is None
    assert params["Package"]["stored_value"] == "0402"  # original value preserved
    assert params["Package"]["numeric_value"] == "402.0"  # InvenTree's own parse, not ours


async def test_missing_versus_empty_versus_foreign_parameters(harness: Harness) -> None:
    data = await harness.data("get_part_parameters", {"part_id": 202})
    assert data["comparison_complete"] is True
    absent = {a["template"]["name"]: a for a in data["absent_expected_parameters"]}
    assert set(absent) == {"Serial code", "Tolerance"}
    assert absent["Tolerance"]["source_category"]["name"] == "Passives"
    assert absent["Serial code"]["copied_on_part_creation"] is False  # uniqueness rule
    # An effective inherited assignment (Tolerance, from Passives, not overridden
    # by Capacitors) is copied on part creation like a direct one.
    assert absent["Tolerance"]["copied_on_part_creation"] is True
    assert data["empty_parameter_ids"] == [505]  # RoHS exists but is empty
    assert data["parameters_not_from_category"] == [506]  # 'Legacy code'
    params = by_template(data)
    assert params["RoHS"]["is_empty"] is True
    assert params["RoHS"]["from_category_configuration"] is True
    assert params["Legacy code"]["from_category_configuration"] is False


async def test_part_without_category_has_no_expected_parameters(harness: Harness) -> None:
    data = await harness.data("get_part_parameters", {"part_id": 207})
    assert data["category"] is None
    assert data["parameters"] == []
    assert data["absent_expected_parameters"] == []
    assert data["category_assignment_retrieval"] is None


async def test_incomplete_parameter_retrieval_makes_absence_inconclusive(
    harness: Harness,
) -> None:
    rows = [parameter_payload(r) for r in PARAMETERS if r[1] == 202]
    harness.inventree.payload_override["/api/parameter/"] = {
        "count": 2000,  # more than reported results: a multi-page set that keeps changing
        "next": None,
        "previous": None,
        "results": rows,
    }
    data = await harness.data("get_part_parameters", {"part_id": 202})
    assert data["comparison_complete"] is False
    assert data["absent_expected_parameters"] is None
    assert data["parameter_retrieval"]["complete"] is False


async def test_incomplete_category_assignments_make_absence_inconclusive(
    harness: Harness,
) -> None:
    many = [assignment_payload(*r) for r in ASSIGNMENTS if r[1] in (1, 2, 4, 5)]
    harness.inventree.payload_override["/api/part/category/parameters/"] = {
        "count": 999,
        "next": None,
        "previous": None,
        "results": many,
    }
    data = await harness.data("get_part_parameters", {"part_id": 202})
    assert data["comparison_complete"] is False
    assert data["absent_expected_parameters"] is None
    assert data["parameters_not_from_category"] is None
    assert all(p["from_category_configuration"] is None for p in data["parameters"])


async def test_parameters_of_another_object_are_rejected(harness: Harness) -> None:
    foreign = parameter_payload((999, 201, 10, "1k", Decimal("1000")))
    harness.inventree.payload_override["/api/parameter/"] = envelope([foreign], 0, 250)
    text = error_text(await harness.call("get_part_parameters", {"part_id": 202}))
    assert "[unexpected_response]" in text


# --------------------------------------------------------------------- get_part_stock


async def test_stock_items_exclude_variants_and_not_in_stock_by_default(harness: Harness) -> None:
    data = await harness.data("get_part_stock", {"part_id": 201})
    assert [i["stock_item_id"] for i in data["items"]] == [301, 302, 303]  # 304 is 'lost'
    sent = harness.queries("/api/stock/")[0]
    assert sent["include_variants"] == ["false"]  # never left to the upstream default (true)
    assert sent["in_stock"] == ["true"]
    first = data["items"][0]
    assert first["location_path"] == ["Workshop", "Shelf A", "Bin 1"]
    assert first["allocated"] == "100"
    assert first["batch"] == "LOT-1"
    assert data["items"][1]["status"] == "attention"
    assert data["items"][2]["status"] == "damaged"  # damaged stock still counts as in stock
    assert data["quantity_total_of_items"] == "1255"


async def test_all_items_including_lost(harness: Harness) -> None:
    data = await harness.data("get_part_stock", {"part_id": 201, "in_stock_only": False})
    lost = next(i for i in data["items"] if i["stock_item_id"] == 304)
    assert (lost["status"], lost["in_stock"]) == ("lost", False)


async def test_variant_stock_only_on_request(harness: Harness) -> None:
    exact = await harness.data("get_part_stock", {"part_id": 204})
    assert [i["part_id"] for i in exact["items"]] == [204]
    family = await harness.data("get_part_stock", {"part_id": 204, "include_variants": True})
    assert sorted(i["part_id"] for i in family["items"]) == [204, 205]
    serialised = next(i for i in family["items"] if i["part_id"] == 205)
    assert serialised["serial"] == "SN-0001"


async def test_fractional_bulk_quantities_are_exact(harness: Harness) -> None:
    data = await harness.data("get_part_stock", {"part_id": 203})
    assert [i["quantity"] for i in data["items"]] == ["734.250", "0.125", "0.001"]
    assert data["quantity_total_of_items"] == "734.376"


async def test_partial_stock_retrieval_has_no_total(harness: Harness) -> None:
    data = await harness.data("get_part_stock", {"part_id": 201, "limit": 2})
    assert data["retrieval"]["complete"] is False
    assert data["quantity_total_of_items"] is None


async def test_variant_items_without_request_are_rejected(harness: Harness) -> None:
    harness.inventree.payload_override["/api/stock/"] = envelope(
        [stock_payload(STOCK[6])], 0, 50
    )  # an item of part 205 although only 204 was requested
    text = error_text(await harness.call("get_part_stock", {"part_id": 204}))
    assert "[unexpected_response]" in text


# ---------------------------------------------------------------- list_stock_locations


async def test_location_scopes(harness: Harness) -> None:
    top = await harness.data("list_stock_locations", {})
    assert [x["name"] for x in top["locations"]] == ["Workshop", "Supplier consignment"]
    assert top["locations"][1]["external"] is True
    assert top["locations"][0]["structural"] is True
    assert top["locations"][0]["stock_item_count_including_sublocations"] == 8
    below = await harness.data(
        "list_stock_locations", {"parent_id": 401, "include_descendants": True}
    )
    assert [x["location_path"] for x in below["locations"]] == [
        ["Workshop", "Shelf A"],
        ["Workshop", "Shelf A", "Bin 1"],
    ]
    children = await harness.data("list_stock_locations", {"parent_id": 402})
    assert [x["name"] for x in children["locations"]] == ["Bin 1"]


# ---------------------------------------------------------- list_template_assignments


async def test_reverse_template_lookup(harness: Harness) -> None:
    data = await harness.data("list_template_assignments", {"template_id": 12})
    assert data["assigned_anywhere"] is True
    assert [(a["category_id"], a["default_value"]) for a in data["direct_assignments"]] == [
        (2, "0603"),
        (3, "0402"),
    ]
    assert data["template"]["name"] == "Package"
    sent = harness.queries("/api/part/category/parameters/")[0]
    assert "category" not in sent
    assert sent["limit"] == ["1000"]


async def test_unused_template_only_when_retrieval_is_complete(harness: Harness) -> None:
    unused = await harness.data("list_template_assignments", {"template_id": 17})
    assert unused["assigned_anywhere"] is False
    assert unused["retrieval"]["complete"] is True
    # An existing but unassigned template still carries its definition.
    assert unused["template"]["name"] == "Legacy code"
    assert len(harness.inventree.calls_to("/api/parameter/template/17/")) == 1
    harness.inventree.payload_override["/api/part/category/parameters/"] = {
        "count": 5000,
        "next": None,
        "previous": None,
        "results": [assignment_payload(*r) for r in ASSIGNMENTS],
    }
    unknown = await harness.data("list_template_assignments", {"template_id": 17})
    assert unknown["assigned_anywhere"] is None  # never "unused" from a partial scan


async def test_template_lookup_distinguishes_unassigned_from_nonexistent(
    harness: Harness,
) -> None:
    # An assigned template needs no extra request: the assignment embeds its definition.
    await harness.data("list_template_assignments", {"template_id": 12})
    assert harness.inventree.calls_to("/api/parameter/template/12/") == []
    # A nonexistent template is an error, not an empty result.
    result = await harness.call("list_template_assignments", {"template_id": 999})
    assert result.is_error is True
    assert "[not_found]" in result.content[0].text


# ------------------------------------------------------------------ get_selection_list


async def test_selection_list_entries(harness: Harness) -> None:
    data = await harness.data("get_selection_list", {"selection_list_id": 3})
    assert data["name"] == "Dielectrics"
    assert [(e["value"], e["active"]) for e in data["entries"]] == [
        ("X7R", True),
        ("X5R", True),
        ("C0G", False),
    ]
    assert data["entries"][2]["label"] == "C0G / NP0"
    assert data["complete"] is True


async def test_selection_list_missing(harness: Harness) -> None:
    assert "[not_found]" in error_text(
        await harness.call("get_selection_list", {"selection_list_id": 9})
    )


async def test_truncated_selection_list_is_marked_incomplete(harness: Harness) -> None:
    partial = dict(SELECTION_LIST, entry_count=5)
    harness.inventree.payload_override["/api/selection/3/"] = partial
    data = await harness.data("get_selection_list", {"selection_list_id": 3})
    assert data["complete"] is False


# ------------------------------------------------------------------ access and budgets


@pytest.mark.parametrize("tool", NEW_TOOLS)
async def test_incompatible_api_blocks_every_new_tool(harness: Harness, tool: str) -> None:
    harness.inventree.payload_override["/api/"] = info_payload(apiVersion=571)
    arguments = {
        "get_part": {"part_id": 201},
        "get_part_parameters": {"part_id": 201},
        "get_part_stock": {"part_id": 201},
        "list_template_assignments": {"template_id": 12},
        "get_selection_list": {"selection_list_id": 3},
    }.get(tool, {})
    text = error_text(await harness.call(tool, arguments))
    assert "[incompatible_version]" in text
    assert SENTINEL_FRAGMENT not in text
    inventory = [r for r in harness.inventree.requests if r[0] != "/api/"]
    assert inventory == []


async def test_parameter_comparison_fits_the_budget(harness: Harness) -> None:
    data = await harness.data("get_part_parameters", {"part_id": 202})
    total = (
        data["parameter_retrieval"]["requests_consumed"]
        + data["category_assignment_retrieval"]["requests_consumed"]
    )
    assert total <= 5  # gate validation counted once; no N+1 per parameter
    assert len(harness.inventree.requests) == 5  # compatibility + part + params + category x2


async def test_small_budget_is_reported_not_exceeded(harness: Harness) -> None:
    text = error_text(await harness.call("get_part_parameters", {"part_id": 202}, max_requests=3))
    assert "[budget_exhausted]" in text
    assert len(harness.inventree.requests) == 3


# ------------------------------------------------- upstream ignoring a filter fails closed


@pytest.mark.parametrize(
    ("arguments", "returned_pk"),
    [
        ({"active": True}, 206),  # inactive part returned
        ({"ipn": "R-10K-0402"}, 202),  # different IPN returned
        ({"category_id": 3, "include_subcategories": False}, 202),  # other category
        ({"category_id": 3}, 207),  # part without category under a category filter
    ],
)
async def test_ignored_part_filters_are_failures(
    harness: Harness, arguments: dict[str, Any], returned_pk: int
) -> None:
    from .part_fixtures import PART_BY_PK

    harness.inventree.payload_override["/api/part/"] = envelope(
        [part_payload(PART_BY_PK[returned_pk])], 0, 25
    )
    assert "[unexpected_response]" in error_text(await harness.call("search_parts", arguments))


async def test_ignored_in_stock_filter_is_a_failure(harness: Harness) -> None:
    harness.inventree.payload_override["/api/stock/"] = envelope([stock_payload(STOCK[3])], 0, 50)
    assert "[unexpected_response]" in error_text(
        await harness.call("get_part_stock", {"part_id": 201})
    )


@pytest.mark.parametrize(
    ("arguments", "returned_pk"),
    [({}, 402), ({"parent_id": 401}, 404), ({"parent_id": 402, "include_descendants": True}, 403)],
)
async def test_location_scope_violations_are_failures(
    harness: Harness, arguments: dict[str, Any], returned_pk: int
) -> None:
    from .part_fixtures import LOC_BY_PK

    harness.inventree.payload_override["/api/stock/location/"] = envelope(
        [location_payload(LOC_BY_PK[returned_pk])], 0, 50
    )
    assert "[unexpected_response]" in error_text(
        await harness.call("list_stock_locations", arguments)
    )


async def test_different_part_or_list_than_requested_is_a_failure(harness: Harness) -> None:
    from .part_fixtures import PART_BY_PK

    harness.inventree.payload_override["/api/part/201/"] = part_payload(PART_BY_PK[202])
    assert "[unexpected_response]" in error_text(await harness.call("get_part", {"part_id": 201}))
    harness.inventree.payload_override["/api/selection/3/"] = dict(SELECTION_LIST, pk=4)
    assert "[unexpected_response]" in error_text(
        await harness.call("get_selection_list", {"selection_list_id": 3})
    )


async def test_inconsistent_assignment_category_is_a_failure(harness: Harness) -> None:
    row = assignment_payload(102, 2, 12, "0603")
    row["category_detail"] = dict(row["category_detail"], pk=99)
    harness.inventree.payload_override["/api/part/category/parameters/"] = envelope([row], 0, 1000)
    assert "[unexpected_response]" in error_text(
        await harness.call("list_template_assignments", {"template_id": 12})
    )


async def test_direct_template_query_and_unused_probe(harness: Harness) -> None:
    data = await harness.data("list_parameter_instances", {"template_id": 12, "limit": 1})
    assert data["has_matching_instances"] is True
    assert data["instances"][0]["template_id"] == 12
    assert data["instances"][0]["part_id"] == 202
    assert isinstance(data["instances"][0]["numeric_value"], str)
    assert harness.queries("/api/parameter/") == [
        {"template": ["12"], "limit": ["1"], "offset": ["0"]},
    ]
    assert not harness.queries("/api/part/")
    first = data["retrieval"]
    assert first["has_more"]
    second = await harness.data(
        "list_parameter_instances",
        {
            "template_id": 12,
            "limit": 1,
            "offset": first["next_offset"],
        },
    )
    assert second["instances"][0]["parameter_id"] != data["instances"][0]["parameter_id"]

    unused = await harness.data("list_parameter_instances", {"template_id": 19, "limit": 1})
    assert unused["has_matching_instances"] is False
    assert unused["retrieval"]["complete"]
    assert unused["instances"] == []


async def test_parameter_category_scope_uses_native_part_filter(harness: Harness) -> None:
    direct = await harness.data("list_parameter_instances", {"category_id": 2, "template_id": 14})
    nested = await harness.data(
        "list_parameter_instances",
        {
            "category_id": 2,
            "template_id": 14,
            "include_descendants": True,
        },
    )
    assert len(nested["instances"]) > len(direct["instances"])
    assert {item["template_id"] for item in nested["instances"]} == {14}
    assert [query["cascade"] for query in harness.queries("/api/part/")] == [["false"], ["true"]]


async def test_batch_template_assignment_lookup_scans_only_once(harness: Harness) -> None:
    result = await harness.data("list_template_assignments_batch", {"template_ids": [14, 17, 16]})
    templates = result["templates"]
    assert [template["template_id"] for template in templates] == [14, 17, 16]
    assert [template["assigned_anywhere"] for template in templates] == [True, False, True]
    assert len(harness.queries("/api/part/category/parameters/")) == 1
    assert len(harness.queries("/api/parameter/template/17/")) == 1


@pytest.mark.parametrize(("build", "sales", "available"), [(10, 0, 45), (10, 2, 43)])
async def test_template_search_and_detail_use_native_descendant_allocations(
    harness: Harness,
    build: int,
    sales: int,
    available: int,
) -> None:
    from .part_fixtures import PART_BY_PK

    template = part_payload(PART_BY_PK[204])
    template.update(total_in_stock=55, unallocated_stock=55 - sales)
    child_template = {**template, "pk": 205, "variant_of": 204}
    grandchild = {**template, "pk": 210, "variant_of": 205, "is_template": False}
    harness.inventree.payload_override.update(
        {
            "/api/part/": envelope([template, child_template, grandchild], 0, 25),
            "/api/part/204/": template,
            "/api/part/204/requirements/": {
                "unallocated_stock": available,
                "allocated_to_build_orders": build,
                "allocated_to_sales_orders": sales,
            },
            "/api/part/205/requirements/": {
                "unallocated_stock": available,
                "allocated_to_build_orders": build,
                "allocated_to_sales_orders": sales,
            },
        }
    )
    found = await harness.data("search_parts", {})
    detail = await harness.data("get_part", {"part_id": 204})
    assert [p["unallocated_stock"] for p in found["parts"]] == [
        str(available),
        str(available),
        str(55 - sales),
    ]
    assert detail["unallocated_stock"] == detail["stock"]["unallocated_stock"] == str(available)
    assert detail["stock"]["allocated_to_build_orders"] == str(build)
    assert detail["stock"]["allocated_to_sales_orders"] == str(sales)
    assert len(harness.queries("/api/part/204/requirements/")) == 2
    assert len(harness.queries("/api/part/205/requirements/")) == 1
    assert not harness.queries("/api/part/210/requirements/")
