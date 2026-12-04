"""Synthetic parts, parameters, stock, locations and a selection list, plus their mock.

Field sets follow the InvenTree 1.7.4 serializers (``PartSerializer``, ``ParameterSerializer``,
``StockItemSerializer``, ``LocationSerializer``, ``SelectionListSerializer``), and payloads are
validated against the API v570 component schemas. Filter semantics follow ``PartFilter``,
``ParameterFilter``, ``StockFilter`` (``include_variants`` defaults to TRUE) and
``StockLocationFilter``. Quantities are written as exact JSON number text (for example
``1E-7`` and ``100.000``), so the decimal path can be tested end to end. All data is invented.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs

import httpx2

from .category_fixtures import BY_PK, TEMPLATE_BY_PK, MockInvenTree, ancestors, envelope
from .helpers import json_response

_DEC = re.compile(r'"__DEC__([^"]+)__"')


def encode_exact(payload: Any) -> bytes:
    """JSON with Decimal values written as their exact number text."""

    def default(value: Any) -> Any:
        if isinstance(value, Decimal):
            return f"__DEC__{value}__"
        raise TypeError(type(value).__name__)

    return _DEC.sub(r"\1", json.dumps(payload, default=default)).encode("utf-8")


D = Decimal

# ------------------------------------------------------------------------- locations


@dataclass
class Loc:
    pk: int
    name: str
    parent: int | None
    tree_id: int
    lft: int
    external: bool = False
    structural: bool = False


LOCATIONS = [
    Loc(401, "Workshop", None, 1, 1, structural=True),
    Loc(402, "Shelf A", 401, 1, 2),
    Loc(404, "Bin 1", 402, 1, 3),
    Loc(403, "Supplier consignment", None, 2, 1, external=True),
]
LOC_BY_PK = {loc.pk: loc for loc in LOCATIONS}


def loc_chain(pk: int) -> list[Loc]:
    chain, node = [], LOC_BY_PK.get(pk)
    while node is not None:
        chain.append(node)
        node = LOC_BY_PK.get(node.parent) if node.parent else None
    return list(reversed(chain))


def loc_descendants(pk: int) -> list[Loc]:
    return [x for x in LOCATIONS if x.pk != pk and pk in [a.pk for a in loc_chain(x.pk)]]


# ----------------------------------------------------------------------------- parts


def part(pk: int, name: str, category: int | None, **fields: Any) -> dict[str, Any]:
    stock = {
        "in_stock": D("0"),
        "variant_stock": D("0"),
        "total_in_stock": D("0"),
        "external_stock": D("0"),
        "allocated_to_build_orders": D("0"),
        "allocated_to_sales_orders": D("0"),
        "unallocated_stock": D("0"),
        "ordering": D("0"),
        "building": D("0"),
    }
    payload: dict[str, Any] = {
        "pk": pk,
        "name": name,
        "full_name": name,
        "description": "",
        "IPN": "",
        "revision": "",
        "keywords": None,
        "units": "",
        "category": category,
        "category_name": BY_PK[category].name if category else "",
        "active": True,
        "assembly": False,
        "component": True,
        "purchaseable": True,
        "salable": False,
        "trackable": False,
        "testable": False,
        "virtual": False,
        "is_template": False,
        "locked": False,
        "consumable": False,
        "variant_of": None,
        "revision_of": None,
        "minimum_stock": D("0"),
        "stock_item_count": 0,
        "barcode_hash": "",
        "starred": False,
        "thumbnail": "/static/img/blank_image.thumbnail.png",
        **stock,
    }
    payload.update(fields)
    return payload


PARTS = [
    part(
        201, "RC0402FR-0710KL", 3, IPN="R-10K-0402", full_name="R-10K-0402 | RC0402FR-0710KL",
        description="Resistor 10k 1% 0402", minimum_stock=D("500"), stock_item_count=4,
        in_stock=D("1255"), total_in_stock=D("1255"), external_stock=D("250"),
        allocated_to_build_orders=D("100"), unallocated_stock=D("1155"),
    ),
    part(
        202, "GRM155R71C104KA88D", 5, IPN="C-100N-0402", description="MLCC 100nF 16V X7R 0402",
        ordering=D("4000"),
    ),
    part(
        203, "PLA filament 1.75 mm black", 8, IPN="FIL-PLA-BLK", units="g", component=False,
        description="Bulk filament", stock_item_count=2, in_stock=D("734.375"),
        total_in_stock=D("734.375"), unallocated_stock=D("734.375"),
    ),
    part(204, "ESP32 module", 7, is_template=True, variant_stock=D("3"), in_stock=D("2"),
         total_in_stock=D("5"), unallocated_stock=D("5"), stock_item_count=1),
    part(205, "ESP32-S3 module", 7, variant_of=204, in_stock=D("3"), total_in_stock=D("3"),
         unallocated_stock=D("3"), stock_item_count=1),
    part(206, "Old resistor", 3, active=False, IPN="R-OLD"),
    part(207, "Loose screw", None),
]  # fmt: skip
PART_BY_PK = {p["pk"]: p for p in PARTS}


def part_payload(p: dict[str, Any], *, path_detail: bool = True) -> dict[str, Any]:
    out = dict(p)
    if path_detail:
        out["category_path"] = (
            [{"pk": a.pk, "name": a.name} for a in ancestors(p["category"])]
            if p["category"]
            else None
        )
    return out


# ------------------------------------------------------------------------ parameters

# (pk, part, template, data, data_numeric)
PARAMETERS = [
    (501, 202, 11, "100nF", D("1E-7")),
    (502, 202, 14, "16V", D("16.0")),
    (503, 202, 16, "X7R", None),
    (504, 202, 12, "0402", D("402.0")),  # InvenTree parses "0402" as the number 402
    (505, 202, 13, "", None),  # RoHS exists but is empty
    (506, 202, 17, "X1", None),  # not from the category configuration
    (507, 201, 10, "10k", D("10000.0")),
    (508, 201, 12, "0402", D("402.0")),
]


def parameter_payload(row: tuple[int, int, int, str, Decimal | None]) -> dict[str, Any]:
    pk, part_pk, template_pk, data, numeric = row
    return {
        "pk": pk,
        "template": template_pk,
        "model_type": "part.part",
        "model_id": part_pk,
        "data": data,
        "data_numeric": numeric,
        "note": "",
        "updated": "2026-11-01T10:00:00Z",
        "updated_by": None,
        "template_detail": TEMPLATE_BY_PK[template_pk],
    }


# ----------------------------------------------------------------------------- stock

# (pk, part, quantity, location, status, in_stock, allocated, serial, batch)
STOCK = [
    (301, 201, D("1000"), 404, 10, True, D("100"), None, "LOT-1"),
    (302, 201, D("250"), 403, 50, True, D("0"), None, None),
    (303, 201, D("5"), 402, 55, True, D("0"), None, None),
    (304, 201, D("10"), 402, 70, False, D("0"), None, None),
    (305, 203, D("734.250"), 402, 10, True, D("0"), None, "B-2026-11"),
    (306, 203, D("0.125"), 404, 10, True, D("0"), None, "B-2026-12"),
    (307, 205, D("3"), 404, 10, True, D("0"), "SN-0001", None),
    (308, 204, D("2"), 404, 10, True, D("0"), None, None),
    (309, 203, D("1E-3"), 404, 10, True, D("0"), None, None),
]


def stock_payload(row: tuple[Any, ...], *, path_detail: bool = True) -> dict[str, Any]:
    pk, part_pk, quantity, location, status, in_stock, allocated, serial, batch = row
    labels = {10: "OK", 50: "Attention needed", 55: "Damaged", 70: "Lost"}
    out: dict[str, Any] = {
        "pk": pk,
        "part": part_pk,
        "quantity": quantity,
        "serial": serial,
        "batch": batch,
        "location": location,
        "belongs_to": None,
        "build": None,
        "consumed_by": None,
        "customer": None,
        "expiry_date": None,
        "in_stock": in_stock,
        "is_building": False,
        "owner": None,
        "packaging": None,
        "parent": None,
        "purchase_order": None,
        "sales_order": None,
        "status": status,
        "status_text": labels[status],
        "supplier_part": None,
        "barcode_hash": "",
        "allocated": allocated,
        "expired": False,
        "stale": False,
    }
    if path_detail:
        out["location_path"] = [
            {"pk": x.pk, "name": x.name, "icon": ""} for x in loc_chain(location)
        ]
    return out


def location_payload(loc: Loc) -> dict[str, Any]:
    chain = loc_chain(loc.pk)
    below = loc_descendants(loc.pk)
    pks = {loc.pk, *[b.pk for b in below]}
    return {
        "pk": loc.pk,
        "barcode_hash": "",
        "name": loc.name,
        "level": len(chain) - 1,
        "description": "",
        "parent": loc.parent,
        "pathstring": "/".join(x.name for x in chain),
        "path": [{"pk": x.pk, "name": x.name, "icon": ""} for x in chain],
        "items": sum(1 for s in STOCK if s[3] in pks),
        "sublocations": len(below),
        "owner": None,
        "icon": "",
        "custom_icon": None,
        "structural": loc.structural,
        "external": loc.external,
        "location_type": None,
        "tags": [],
    }


SELECTION_LIST: dict[str, Any] = {
    "pk": 3,
    "name": "Dielectrics",
    "description": "Ceramic capacitor dielectrics",
    "active": True,
    "locked": False,
    "source_plugin": None,
    "source_string": "",
    "default": None,
    "created": "2026-01-01T00:00:00Z",
    "last_updated": "2026-01-01T00:00:00Z",
    "entry_count": 3,
    "choices": [
        {"id": 31, "value": "X7R", "label": "X7R", "description": "", "active": True, "list": 3},
        {"id": 32, "value": "X5R", "label": "X5R", "description": "", "active": True, "list": 3},
        {"id": 33, "value": "C0G", "label": "C0G / NP0", "description": "", "active": False,
         "list": 3},
    ],
}  # fmt: skip


def _flag(value: str | None, default: bool | None = None) -> bool | None:
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


@dataclass
class MockInventory(MockInvenTree):
    """Adds the part and stock endpoints to the category mock."""

    parameter_rows: list[tuple[int, int, int, str, Decimal | None]] = field(
        default_factory=lambda: list(PARAMETERS)
    )

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.raw_path.split(b"?", 1)[0].decode()
        query = parse_qs(request.url.query.decode(), keep_blank_values=True)
        q = {k: v[0] for k, v in query.items()}
        if path in self.payload_override:
            self.requests.append((path, query))
            return json_response(encode_exact(self.payload_override[path]))
        if path == "/api/part/204/requirements/":
            return json_response(
                b'{"unallocated_stock":5,"allocated_to_build_orders":0,"allocated_to_sales_orders":0}'
            )
        if path in self.status_override:
            return super().handler(request)
        if path == "/api/part/":
            self.requests.append((path, query))
            return json_response(encode_exact(self._parts(q)))
        match = re.fullmatch(r"/api/part/(\d+)/", path)
        if match:
            self.requests.append((path, query))
            p = PART_BY_PK.get(int(match.group(1)))
            if p is None:
                return json_response(b'{"detail": "No Part matches the given query."}', 404)
            return json_response(encode_exact(part_payload(p, path_detail="path_detail" in q)))
        if path == "/api/parameter/":
            self.requests.append((path, query))
            return json_response(encode_exact(self._parameters(q)))
        if path == "/api/stock/":
            self.requests.append((path, query))
            return json_response(encode_exact(self._stock(q)))
        if path == "/api/stock/location/":
            self.requests.append((path, query))
            return json_response(encode_exact(self._locations(q)))
        match = re.fullmatch(r"/api/selection/(\d+)/", path)
        if match:
            self.requests.append((path, query))
            if int(match.group(1)) != 3:
                return json_response(b'{"detail": "Not found."}', 404)
            return json_response(encode_exact(SELECTION_LIST))
        return super().handler(request)

    def _parts(self, q: dict[str, str]) -> dict[str, Any]:
        items = list(PARTS)
        if "search" in q:
            term = q["search"].lower()
            items = [p for p in items if term in (p["name"] + p["description"] + p["IPN"]).lower()]
        if "IPN" in q:
            items = [p for p in items if p["IPN"].lower() == q["IPN"].lower()]
        if "category" in q:
            pk = int(q["category"])
            if _flag(q.get("cascade"), True):
                items = [
                    p
                    for p in items
                    if p["category"] and pk in [a.pk for a in ancestors(p["category"])]
                ]
            else:
                items = [p for p in items if p["category"] == pk]
        if "active" in q:
            items = [p for p in items if p["active"] is _flag(q["active"])]
        for key, value in q.items():
            m = re.fullmatch(r"parameter_(\d+)(?:_(\w+))?", key)
            if m:
                template, op = int(m.group(1)), m.group(2) or ""
                rows = [r for r in self.parameter_rows if r[2] == template]
                if op == "" and template not in (11, 14):
                    keep = {r[1] for r in rows if r[3] == value}
                else:  # numeric: the mock understands only plain numbers and n/V suffixes
                    number = D(value.rstrip("nFV")) * (D("1E-9") if value.endswith("nF") else 1)
                    keep = {
                        r[1]
                        for r in rows
                        if r[4] is not None
                        and (
                            (op == "gte" and r[4] >= number)
                            or (op == "lte" and r[4] <= number)
                            or (op == "" and r[4] == number)
                        )
                    }
                items = [p for p in items if p["pk"] in keep]
        assert q.get("ordering") == "name,id"
        items.sort(key=lambda p: (p["name"], p["pk"]))
        payloads = [part_payload(p, path_detail="path_detail" in q) for p in items]
        return envelope(payloads, int(q.get("offset", 0)), int(q["limit"]))

    def _parameters(self, q: dict[str, str]) -> dict[str, Any]:
        rows = self.parameter_rows
        if "model_id" in q:
            assert q.get("model_type") == "part.part"
            assert q.get("ordering") == "template"
            rows = [r for r in rows if r[1] == int(q["model_id"])]
        if "template" in q:
            rows = [r for r in rows if r[2] == int(q["template"])]
        rows = sorted(rows, key=lambda r: r[2])
        return envelope(
            [parameter_payload(r) for r in rows], int(q.get("offset", 0)), int(q["limit"])
        )

    def _stock(self, q: dict[str, str]) -> dict[str, Any]:
        rows = list(STOCK)
        if "part" in q:
            pk = int(q["part"])
            if _flag(q.get("include_variants"), True):  # the upstream default is TRUE
                family = {pk, *[p["pk"] for p in PARTS if p["variant_of"] == pk]}
                rows = [r for r in rows if r[1] in family]
            else:
                rows = [r for r in rows if r[1] == pk]
        if "in_stock" in q:
            rows = [r for r in rows if r[5] is _flag(q["in_stock"])]
        payloads = [stock_payload(r, path_detail="path_detail" in q) for r in rows]
        return envelope(payloads, int(q.get("offset", 0)), int(q["limit"]))

    def _locations(self, q: dict[str, str]) -> dict[str, Any]:
        items = list(LOCATIONS)
        parent, cascade = q.get("parent"), _flag(q.get("cascade"))
        if parent is not None:
            pk = int(parent)
            items = loc_descendants(pk) if cascade else [x for x in items if x.parent == pk]
        elif cascade is False:
            items = [x for x in items if x.parent is None]
        if "search" in q:
            items = [x for x in items if q["search"].lower() in x.name.lower()]
        assert q.get("ordering") == "tree_id,lft"
        items.sort(key=lambda x: (x.tree_id, x.lft))
        return envelope(
            [location_payload(x) for x in items], int(q.get("offset", 0)), int(q["limit"])
        )
