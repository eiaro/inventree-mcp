"""Synthetic InvenTree category and parameter data, plus a mock of the four endpoints.

Field sets follow the InvenTree 1.7.4 serializers (``CategorySerializer``,
``ParameterTemplateSerializer``, ``CategoryParameterTemplateSerializer``). Every payload is
validated against the API v570 component schemas in ``tests/schema/``. Filter semantics
mirror ``CategoryFilter``, ``CategoryParameterList.get_queryset`` (including its silent
fallback for an unknown category) and ``ParameterTemplateFilter``. All values are invented;
the electronics names are examples only.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx2
import jsonschema  # type: ignore[import-untyped]  # transitive dependency of mcp; no stubs

from .helpers import json_response
from .inventree_fixtures import encode, info_payload

SCHEMA = json.loads(
    (Path(__file__).parent / "schema" / "v570_components.json").read_text(encoding="utf-8")
)


def validate(payload: Any, component: str) -> None:
    """Validate a payload against a v570 component schema (fixture realism)."""
    jsonschema.validate(payload, {"$ref": f"#/$defs/{component}", "$defs": SCHEMA["$defs"]})


@dataclass
class Cat:
    pk: int
    name: str
    parent: int | None
    tree_id: int
    lft: int
    direct_parts: int = 0
    structural: bool = False
    description: str = ""


# A small tree, listed in (tree_id, lft) order.
CATEGORIES = [
    Cat(1, "Electronics", None, 1, 1, structural=True, description="Electronic components"),
    Cat(2, "Passives", 1, 1, 2),
    Cat(3, "Resistors", 2, 1, 3, direct_parts=12),
    Cat(4, "Capacitors", 2, 1, 5, direct_parts=4),
    Cat(5, "Ceramic", 4, 1, 6, direct_parts=7),
    Cat(6, "Semiconductors", 1, 1, 9, structural=True),
    Cat(7, "MOSFETs", 6, 1, 10, direct_parts=3),
    Cat(8, "Mechanical", None, 2, 1, direct_parts=2),
    Cat(9, "Empty", None, 3, 1),
]
BY_PK = {c.pk: c for c in CATEGORIES}


def ancestors(pk: int) -> list[Cat]:
    chain = []
    node: Cat | None = BY_PK[pk]
    while node is not None:
        chain.append(node)
        node = BY_PK[node.parent] if node.parent else None
    return list(reversed(chain))


def descendants(pk: int) -> list[Cat]:
    return [c for c in CATEGORIES if c.pk != pk and pk in [a.pk for a in ancestors(c.pk)]]


def category_payload(c: Cat, *, path_detail: bool = True) -> dict[str, Any]:
    chain = ancestors(c.pk)
    payload: dict[str, Any] = {
        "pk": c.pk,
        "name": c.name,
        "description": c.description,
        "default_location": None,
        "default_keywords": None,
        "level": len(chain) - 1,
        "parent": c.parent,
        "part_count": c.direct_parts + sum(d.direct_parts for d in descendants(c.pk)),
        "subcategories": len(descendants(c.pk)),
        "pathstring": "/".join(a.name for a in chain),
        "starred": False,
        "structural": c.structural,
        "icon": "",
        "parent_default_location": None,
    }
    if path_detail:
        payload["path"] = [{"pk": a.pk, "name": a.name} for a in chain]
    return payload


def template(pk: int, name: str, **fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "pk": pk,
        "name": name,
        "units": "",
        "description": "",
        "model_type": None,
        "checkbox": False,
        "choices": "",
        "selectionlist": None,
        "enabled": True,
        "unique": 0,
    }
    base.update(fields)
    return base


TEMPLATES = [
    template(
        10, "Resistance", units="ohm", description="Nominal resistance", model_type="part.part"
    ),
    template(11, "Capacitance", units="F", model_type="part.part"),
    template(12, "Package", choices="0402, 0603,0805,, 1206"),
    template(13, "RoHS", checkbox=True),
    template(14, "Rated Voltage", units="V"),
    template(15, "Tolerance", units="%"),
    template(16, "Dielectric", selectionlist=3),
    template(17, "Legacy code", enabled=False),
    template(18, "Serial code", unique=2),
    template(19, "resistance (old)", units="Ohm"),
    template(20, "Location label", model_type="stock.stocklocation"),
]
TEMPLATE_BY_PK = {t["pk"]: t for t in TEMPLATES}

# (assignment pk, category pk, template pk, default value)
ASSIGNMENTS = [
    (100, 1, 13, "true"),
    (101, 1, 18, ""),
    (102, 2, 12, "0603"),
    (103, 2, 15, ""),
    (104, 3, 10, ""),
    (105, 3, 12, "0402"),  # overrides the Package default inherited from Passives
    (106, 4, 11, ""),
    (107, 4, 14, "50 V"),
    (108, 5, 16, ""),
]


def assignment_payload(pk: int, category: int, template_pk: int, default: str) -> dict[str, Any]:
    return {
        "pk": pk,
        "category": category,
        "category_detail": category_payload(BY_PK[category], path_detail=False),
        "template": template_pk,
        "template_detail": TEMPLATE_BY_PK[template_pk],
        "default_value": default,
    }


def envelope(items: list[dict[str, Any]], offset: int, limit: int) -> dict[str, Any]:
    window = items[offset : offset + limit]
    return {
        "count": len(items),
        "next": "https://evil.example/api/next/" if offset + limit < len(items) else None,
        "previous": None,
        "results": window,
    }


def _flag(value: str | None) -> bool | None:
    if value is None:
        return None
    return value.lower() in {"1", "true", "yes", "y", "on"}


@dataclass
class MockInvenTree:
    """The diagnostic endpoints plus the four category and parameter endpoints."""

    requests: list[tuple[str, dict[str, list[str]]]] = field(default_factory=list)
    status_override: dict[str, int] = field(default_factory=dict)
    payload_override: dict[str, Any] = field(default_factory=dict)

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.raw_path.split(b"?", 1)[0].decode()
        query = parse_qs(request.url.query.decode(), keep_blank_values=True)
        self.requests.append((path, query))
        if path in self.status_override:
            return json_response(b'{"detail": "x"}', status=self.status_override[path])
        if path in self.payload_override:
            return json_response(encode(self.payload_override[path]))
        one = {k: v[0] for k, v in query.items()}
        if path == "/api/":
            return json_response(encode(info_payload()))
        if path == "/api/part/category/":
            return json_response(encode(self._categories(one)))
        if (
            path.startswith("/api/part/category/")
            and path.count("/") == 5
            and path[19:-1].isdigit()
        ):
            pk = int(path[19:-1])
            if pk not in BY_PK:
                return json_response(b'{"detail": "No PartCategory matches the given query."}', 404)
            return json_response(
                encode(category_payload(BY_PK[pk], path_detail="path_detail" in one))
            )
        if path == "/api/part/category/parameters/":
            return json_response(encode(self._assignments(one)))
        if path == "/api/parameter/template/":
            return json_response(encode(self._templates(one)))
        if path.startswith("/api/parameter/template/") and path[24:-1].isdigit():
            assert not one  # the detail endpoint takes no query parameters
            pk = int(path[24:-1])
            if pk not in TEMPLATE_BY_PK:
                return json_response(
                    b'{"detail": "No ParameterTemplate matches the given query."}', 404
                )
            return json_response(encode(TEMPLATE_BY_PK[pk]))
        return json_response(b'{"detail": "API endpoint not found"}', 404)

    def _categories(self, q: dict[str, str]) -> dict[str, Any]:
        items = list(CATEGORIES)
        parent = q.get("parent")
        cascade = _flag(q.get("cascade"))
        if parent is not None:
            pk = int(parent)
            items = descendants(pk) if cascade else [c for c in items if c.parent == pk]
        elif cascade is False:
            items = [c for c in items if c.parent is None]
        if "search" in q:
            term = q["search"].lower()
            items = [
                c for c in items
                if term in c.name.lower() or term in c.description.lower()
                or term in "/".join(a.name for a in ancestors(c.pk)).lower()
            ]  # fmt: skip
        # Every paged listing sends the unique tree ordering; a count-only request (limit=1,
        # used by get_category for the direct-children count) needs none.
        assert q.get("ordering") == "tree_id,lft" or q.get("limit") == "1"
        items.sort(key=lambda c: (c.tree_id, c.lft))
        payloads = [category_payload(c, path_detail="path_detail" in q) for c in items]
        return envelope(payloads, int(q.get("offset", 0)), int(q["limit"]))

    def _assignments(self, q: dict[str, str]) -> dict[str, Any]:
        rows = list(ASSIGNMENTS)
        category = q.get("category")
        if category is not None:
            pk = int(category)
            if pk in BY_PK:  # unknown categories are silently ignored upstream (1.7.4)
                keep = (
                    [a.pk for a in ancestors(pk)] if _flag(q.get("fetch_parent", "true")) else [pk]
                )
                rows = [r for r in rows if r[1] in keep]
        payloads = [assignment_payload(*r) for r in rows]
        return envelope(payloads, int(q.get("offset", 0)), int(q["limit"]))

    def _templates(self, q: dict[str, str]) -> dict[str, Any]:
        items = list(TEMPLATES)
        if "for_model" in q:
            items = [t for t in items if t["model_type"] in (None, "", q["for_model"])]
        if "enabled" in q:
            items = [t for t in items if t["enabled"] is _flag(q["enabled"])]
        if "search" in q:
            term = q["search"].lower()
            items = [
                t for t in items if term in t["name"].lower() or term in t["description"].lower()
            ]
        assert q.get("ordering") == "name"
        items.sort(key=lambda t: t["name"])
        return envelope(items, int(q.get("offset", 0)), int(q["limit"]))

    def calls_to(self, path: str) -> list[dict[str, list[str]]]:
        return [q for p, q in self.requests if p == path]
