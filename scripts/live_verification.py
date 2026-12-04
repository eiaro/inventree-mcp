"""Live verification of the MCP tools against a real InvenTree.

Run it from the repository root, with your own dotenv file:

    uv run python scripts/live_verification.py --env-file .env
    uv run python scripts/live_verification.py --env-file .env --category-id 42
    uv run python scripts/live_verification.py --env-file .env --group parts

Guarantees:

* It uses the **actual MCP protocol**: the SDK client, through ``InMemoryTransport``, the
  real server and the real HTTPS client, with TLS and ``trust_env=False``.
* **Hard request cap.** The production transport is wrapped in a counter that refuses to
  *send* the 21st upstream request of the session. That covers diagnostics, revalidation,
  retries and pages alike. Each group is a separate session with its own cap of 20.
* Only allowlisted GET endpoints can be requested (the client's allowlist), and there are no
  mutations (the client can only GET).
* **Sanitised output only:** pass or fail per step, error categories, counts and booleans.
  No inventory names, descriptions, values, identifiers, URLs or credentials are printed.
  Nothing is written to disk.

Exit status: 0 all steps passed; 1 a step failed; 2 the request cap stopped the session;
3 invalid configuration or usage.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import httpx2
from mcp import Client
from mcp.client._memory import InMemoryTransport
from mcp.types import CallToolResult

from inventree_mcp.client import build_transport
from inventree_mcp.config import Settings, load_settings
from inventree_mcp.errors import ConfigurationError
from inventree_mcp.server import configure_logging, create_server

REQUEST_CAP: Final = 20
_CATEGORY: Final = re.compile(r"\[([a-z_]+)\]")


class RequestCapReachedError(Exception):
    """Raised by the capped transport instead of sending a request beyond the cap."""


class CappedTransport(httpx2.AsyncBaseTransport):
    """Counts every upstream request of the session and refuses to exceed the cap."""

    def __init__(self, inner: httpx2.AsyncBaseTransport, cap: int = REQUEST_CAP) -> None:
        self._inner = inner
        self.cap = cap
        self.sent = 0
        self.refused = 0

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if self.sent >= self.cap:
            self.refused += 1
            raise RequestCapReachedError("request cap reached")
        self.sent += 1
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


@dataclass
class Step:
    name: str
    passed: bool
    detail: str


@dataclass
class Report:
    group: str
    steps: list[Step] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    requests_sent: int = 0
    cap: int = REQUEST_CAP
    cap_reached: bool = False

    def lines(self) -> list[str]:
        out = [f"Live verification ({self.group}): {self.requests_sent}/{self.cap} upstream GETs"]
        out += [f"  {'PASS' if s.passed else 'FAIL'}  {s.name}: {s.detail}" for s in self.steps]
        out += [f"  NOTE  {n}" for n in self.notes]
        if self.cap_reached:
            out.append("  STOP  the request cap was reached; remaining steps were not run")
        out.append("  RESULT " + ("PASS" if self.passed else "FAIL"))
        return out

    @property
    def passed(self) -> bool:
        return bool(self.steps) and all(s.passed for s in self.steps) and not self.cap_reached


def _error_category(result: CallToolResult) -> str:
    text = "".join(getattr(part, "text", "") for part in result.content)
    match = _CATEGORY.search(text)
    return match.group(1) if match else "error"


def _retrieval(data: dict[str, Any]) -> str:
    r = data["retrieval"]
    return f"returned {r['returned']} of {r['total_reported']}, complete={r['complete']}"


async def _call(
    client: Client, report: Report, name: str, arguments: dict[str, Any]
) -> dict[str, Any] | None:
    result = await client.call_tool(name, arguments)
    if result.is_error:
        report.steps.append(Step(name, False, f"tool error [{_error_category(result)}]"))
        return None
    data: dict[str, Any] | None = result.structured_content
    return data


async def _categories_session(client: Client, report: Report, category_id: int | None) -> None:
    info = await _call(client, report, "get_server_info", {})
    if info is None:
        return
    allowed = info["ordinary_operations_allowed"]
    report.steps.append(
        Step(
            "get_server_info",
            allowed,
            f"compatibility={info['compatibility_status']}, ordinary_operations_allowed={allowed}",
        )
    )
    if not allowed:
        return
    listing = await _call(
        client, report, "list_categories", {"include_descendants": True, "limit": 50}
    )
    if listing is None:
        return
    report.steps.append(Step("list_categories", True, _retrieval(listing)))
    candidates: list[int]
    if category_id is not None:
        candidates = [category_id]
        report.notes.append("category: provided by the operator")
    else:
        deep = sorted(listing["categories"], key=lambda c: -c["hierarchy_level"])
        candidates = [c["category_id"] for c in deep[:2]]
        if not candidates:
            report.notes.append("no categories found: category steps skipped")
            return
        report.notes.append(f"category: chosen automatically (level {deep[0]['hierarchy_level']})")
    detail = await _call(client, report, "get_category", {"category_id": candidates[0]})
    if detail is None:
        return
    consistent = detail["direct_subcategory_count"] <= (detail["subcategory_count_all_levels"] or 0)
    report.steps.append(
        Step(
            "get_category",
            consistent,
            f"path depth {len(detail['category_path'])}, counts consistent={consistent}",
        )
    )
    inherited_seen = False
    for index, candidate in enumerate(candidates):
        params = await _call(client, report, "get_category_parameters", {"category_id": candidate})
        if params is None:
            return
        inherited = sum(1 for a in params["assignments"] if a["inherited"])
        direct = len(params["assignments"]) - inherited
        if index == 0 or inherited:
            report.steps.append(
                Step(
                    "get_category_parameters",
                    True,
                    f"{direct} direct, {inherited} inherited, {_retrieval(params)}",
                )
            )
        if inherited:
            inherited_seen = True
            break
    report.notes.append(
        "inheritance: exercised (inherited assignments returned and parsed)"
        if inherited_seen
        else "inheritance: NOT TESTED - the chosen category had no inherited assignments; "
        "rerun with --category-id of a category whose ancestors have parameter templates"
    )
    templates = await _call(client, report, "list_parameter_templates", {"limit": 5})
    if templates is not None:
        report.steps.append(Step("list_parameter_templates", True, _retrieval(templates)))


async def _parts_session(client: Client, report: Report) -> None:
    info = await _call(client, report, "get_server_info", {})
    if info is None or not info["ordinary_operations_allowed"]:
        if info is not None:
            report.steps.append(Step("get_server_info", False, "ordinary operations not allowed"))
        return
    report.steps.append(Step("get_server_info", True, "ordinary_operations_allowed=True"))
    parts = await _call(client, report, "search_parts", {"active": True, "limit": 5})
    if parts is None:
        return
    report.steps.append(Step("search_parts", True, _retrieval(parts)))
    if parts["parts"]:
        part_id = parts["parts"][0]["part_id"]
        part = await _call(client, report, "get_part", {"part_id": part_id})
        if part is not None:
            report.steps.append(Step("get_part", True, "stock summary parsed (decimal strings)"))
        params = await _call(client, report, "get_part_parameters", {"part_id": part_id})
        if params is not None:
            absent = params["absent_expected_parameters"]
            report.steps.append(
                Step(
                    "get_part_parameters",
                    True,
                    f"{len(params['parameters'])} parameters, comparison_complete="
                    f"{params['comparison_complete']}, absent="
                    f"{'n/a' if absent is None else len(absent)}",
                )
            )
        stock = await _call(client, report, "get_part_stock", {"part_id": part_id, "limit": 5})
        if stock is not None:
            report.steps.append(Step("get_part_stock", True, _retrieval(stock)))
    else:
        report.notes.append("no active parts found: part steps skipped")
    locations = await _call(client, report, "list_stock_locations", {"limit": 5})
    if locations is not None:
        report.steps.append(Step("list_stock_locations", True, _retrieval(locations)))
    templates = await _call(client, report, "list_parameter_templates", {"limit": 20})
    if templates is None or not templates["templates"]:
        return
    usage = await _call(
        client,
        report,
        "list_template_assignments",
        {"template_id": templates["templates"][0]["template_id"]},
    )
    if usage is not None:
        report.steps.append(
            Step(
                "list_template_assignments",
                True,
                f"{len(usage['direct_assignments'])} assignments, assigned_anywhere="
                f"{usage['assigned_anywhere']}",
            )
        )
    with_list = [t for t in templates["templates"] if t["selection_list_id"]]
    if with_list:
        sel = await _call(
            client,
            report,
            "get_selection_list",
            {"selection_list_id": with_list[0]["selection_list_id"]},
        )
        if sel is not None:
            report.steps.append(
                Step("get_selection_list", sel["complete"], f"{sel['entry_count']} entries")
            )
    else:
        report.notes.append("selection lists: NOT TESTED - none among the first 20 templates")


async def verify(
    settings: Settings,
    *,
    group: str = "categories",
    category_id: int | None = None,
    inner: httpx2.AsyncBaseTransport | None = None,
    cap: int = REQUEST_CAP,
) -> Report:
    """Run one verification session. ``inner`` replaces the production transport in tests."""
    transport = CappedTransport(inner or build_transport(settings), cap)
    report = Report(group=group, cap=cap)
    server = create_server(settings, transport=transport)
    try:
        async with Client(InMemoryTransport(server)) as client:
            if group == "parts":
                await _parts_session(client, report)
            else:
                await _categories_session(client, report, category_id)
    finally:
        report.requests_sent = transport.sent
        report.cap_reached = transport.refused > 0
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sanitised live verification (read-only).")
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--category-id", type=int, default=None)
    parser.add_argument(
        "--group",
        choices=("categories", "parts"),
        default="categories",
        help="categories: category and parameter tools; parts: part, stock and audit tools",
    )
    args = parser.parse_args(argv)
    if not args.env_file.is_file():
        print("live verification: --env-file does not point to a readable file", file=sys.stderr)
        return 3
    if args.category_id is not None and args.category_id < 1:
        print("live verification: --category-id must be a positive integer", file=sys.stderr)
        return 3
    try:
        settings = load_settings(env_file=args.env_file)
    except ConfigurationError as exc:
        print(f"live verification: {exc}", file=sys.stderr)
        return 3
    configure_logging("ERROR")  # keep the summary readable; nothing sensitive is logged anyway
    report = asyncio.run(verify(settings, group=args.group, category_id=args.category_id))
    print("\n".join(report.lines()))
    if report.cap_reached:
        return 2
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
