"""Strict parsing of part, parameter, stock and location payloads.

Sources (InvenTree 1.7.4, API v570; see ``docs/inventree-parts-stock.md``):

* ``PartSerializer`` (``part/serializers.py``). The quantity annotations come from
  ``annotate_queryset``. ``category_path`` is included with ``path_detail``.
* ``ParameterSerializer`` (``common/serializers.py``): ``data`` (a string, max 500),
  ``data_numeric`` (a float in the template's units, or null) and ``template_detail``.
* ``StockItemSerializer`` (``stock/serializers.py``): ``quantity``, ``allocated``,
  ``location_path`` (with ``path_detail``), ``status`` and more.
* ``LocationSerializer``: ``items`` (all stock items in the subtree) and ``sublocations``
  (all descendants).
* ``SelectionListSerializer``: ``choices`` (all entries, included by default) and
  ``entry_count``.

Every quantity is parsed with :func:`parse_decimal`, which keeps the exact upstream digits.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from inventree_mcp.client import JsonValue
from inventree_mcp.inventory.decimals import parse_decimal
from inventree_mcp.inventory.upstream import (
    PathEntry,
    UpstreamTemplate,
    _count,
    _fail,
    _flag,
    _identifier,
    _object,
    _optional_text,
    _required_id,
    _required_text,
    _text,
    parse_template,
)

__all__ = [
    "STOCK_STATUS",
    "UpstreamLocation",
    "UpstreamParameter",
    "UpstreamPart",
    "UpstreamSelectionList",
    "UpstreamStockItem",
    "parse_location",
    "parse_parameter",
    "parse_part",
    "parse_selection_list",
    "parse_stock_item",
]

#: StockStatus (stock/status_codes.py, 1.7.4). OK, Attention, Damaged and Returned count as
#: "in stock" (StockStatusGroups.AVAILABLE_CODES); the others do not.
STOCK_STATUS: Final = {
    10: "ok",
    50: "attention",
    55: "damaged",
    60: "destroyed",
    65: "rejected",
    70: "lost",
    75: "quarantined",
    85: "returned",
}


def _path(value: JsonValue, what: str, *, nullable: bool) -> tuple[PathEntry, ...] | None:
    if value is None and nullable:
        return None
    if not isinstance(value, list) or not value:
        raise _fail(what)
    return tuple(
        PathEntry(
            category_id=_required_id(_object(entry, what), "pk", what),
            name=_required_text(_object(entry, what), "name", what, 200),
        )
        for entry in value
    )


def _quantity(obj: dict[str, JsonValue], key: str, what: str) -> Decimal | None:
    return parse_decimal(obj.get(key), what)


# -------------------------------------------------------------------------------- parts


@dataclass(frozen=True, slots=True)
class UpstreamPart:
    part_id: int
    name: str
    full_name: str
    description: str
    ipn: str | None
    revision: str | None
    keywords: str | None
    units: str | None
    category_id: int | None
    category_path: tuple[PathEntry, ...] | None
    flags: dict[str, bool]
    variant_of: int | None
    minimum_stock: Decimal | None
    stock: dict[str, Decimal | None]
    stock_item_count: int | None


_PART_FLAGS: Final = (
    "active",
    "assembly",
    "component",
    "purchaseable",
    "salable",
    "trackable",
    "testable",
    "virtual",
    "is_template",
    "locked",
)
#: Part-level quantity annotations (PartSerializer.annotate_queryset, 1.7.4).
PART_QUANTITIES: Final = (
    "in_stock",
    "variant_stock",
    "total_in_stock",
    "external_stock",
    "allocated_to_build_orders",
    "allocated_to_sales_orders",
    "unallocated_stock",
    "ordering",
    "building",
)


def parse_part(payload: JsonValue) -> UpstreamPart:
    """A part serialized with ``path_detail=true``."""
    obj = _object(payload, "part entry")
    category_id = _identifier(obj.get("category"), "part category", nullable=True)
    category_path = _path(obj.get("category_path"), "part category path", nullable=True)
    if (category_id is None) != (category_path is None) or (
        category_path is not None and category_path[-1].category_id != category_id
    ):
        raise _fail("part category path")
    flags = {}
    for name in _PART_FLAGS:
        flags[name] = _flag(obj.get(name, False), f"part flag {name}")
    ipn = _text(obj.get("IPN"), "part IPN", 200, nullable=True)
    revision = _text(obj.get("revision"), "part revision", 200, nullable=True)
    units = _text(obj.get("units"), "part units", 100, nullable=True)
    keywords = _text(obj.get("keywords"), "part keywords", 500, nullable=True)
    return UpstreamPart(
        part_id=_required_id(obj, "pk", "part identifier"),
        name=_required_text(obj, "name", "part name", 200),
        full_name=_optional_text(obj, "full_name", "part full name", 400),
        description=_optional_text(obj, "description", "part description", 500),
        ipn=ipn or None,
        revision=revision or None,
        keywords=keywords or None,
        units=units or None,
        category_id=category_id,
        category_path=category_path,
        flags=flags,
        variant_of=_identifier(obj.get("variant_of"), "part variant", nullable=True),
        minimum_stock=_quantity(obj, "minimum_stock", "part minimum stock"),
        stock={key: _quantity(obj, key, f"part quantity {key}") for key in PART_QUANTITIES},
        stock_item_count=_count(obj.get("stock_item_count"), "part stock item count"),
    )


# ---------------------------------------------------------------------- parameters


@dataclass(frozen=True, slots=True)
class UpstreamParameter:
    parameter_id: int
    template: UpstreamTemplate
    model_id: int
    data: str
    data_numeric: Decimal | None
    note: str


def parse_parameter(payload: JsonValue, *, part_id: int) -> UpstreamParameter:
    obj = _object(payload, "part parameter")
    template_id = _required_id(obj, "template", "parameter template")
    template = parse_template(obj.get("template_detail"))
    if template.template_id != template_id:
        raise _fail("parameter template detail")
    model_id = obj.get("model_id")
    if type(model_id) is not int or model_id != part_id:
        raise _fail("parameter target")  # never attribute another object's parameter
    model_type = obj.get("model_type")
    if model_type not in (None, "part.part"):
        raise _fail("parameter model type")
    data = obj.get("data")
    if type(data) is not str:
        raise _fail("parameter value")
    return UpstreamParameter(
        parameter_id=_required_id(obj, "pk", "parameter identifier"),
        template=template,
        model_id=model_id,
        data=data[:500],
        data_numeric=parse_decimal(obj.get("data_numeric"), "parameter numeric value"),
        note=_optional_text(obj, "note", "parameter note", 500),
    )


# --------------------------------------------------------------------------- stock


@dataclass(frozen=True, slots=True)
class UpstreamStockItem:
    stock_item_id: int
    part_id: int
    quantity: Decimal
    allocated: Decimal | None
    in_stock: bool
    status_code: int
    location_id: int | None
    location_path: tuple[PathEntry, ...] | None
    serial: str | None
    batch: str | None
    expiry_date: str | None
    expired: bool | None
    owner_id: int | None


def parse_stock_item(payload: JsonValue) -> UpstreamStockItem:
    """A stock item serialized with ``path_detail=true``."""
    obj = _object(payload, "stock item")
    quantity = parse_decimal(obj.get("quantity"), "stock quantity", nullable=False)
    if quantity is None:  # pragma: no cover - not nullable
        raise _fail("stock quantity")
    status = obj.get("status")
    if type(status) is not int or status not in STOCK_STATUS:
        raise _fail("stock status")
    location_id = _identifier(obj.get("location"), "stock location", nullable=True)
    location_path = _path(obj.get("location_path"), "stock location path", nullable=True)
    if (location_id is None) != (location_path is None) or (
        location_path is not None and location_path[-1].category_id != location_id
    ):
        raise _fail("stock location path")
    expiry = _text(obj.get("expiry_date"), "stock expiry date", 32, nullable=True)
    expired = obj.get("expired")
    if expired is not None and type(expired) is not bool:
        raise _fail("stock expired flag")
    serial = _text(obj.get("serial"), "stock serial", 200, nullable=True)
    batch = _text(obj.get("batch"), "stock batch", 200, nullable=True)
    return UpstreamStockItem(
        stock_item_id=_required_id(obj, "pk", "stock item identifier"),
        part_id=_required_id(obj, "part", "stock item part"),
        quantity=quantity,
        allocated=parse_decimal(obj.get("allocated"), "stock allocated quantity"),
        in_stock=_flag(obj.get("in_stock"), "stock in-stock flag"),
        status_code=status,
        location_id=location_id,
        location_path=location_path,
        serial=serial or None,
        batch=batch or None,
        expiry_date=expiry,
        expired=expired,
        owner_id=_identifier(obj.get("owner"), "stock owner", nullable=True),
    )


# ----------------------------------------------------------------------- locations


@dataclass(frozen=True, slots=True)
class UpstreamLocation:
    location_id: int
    name: str
    description: str
    parent_id: int | None
    level: int
    path: tuple[PathEntry, ...]
    structural: bool
    external: bool
    stock_item_count_including_sublocations: int | None
    sublocation_count_all_levels: int | None


def parse_location(payload: JsonValue) -> UpstreamLocation:
    """A location serialized with ``path_detail=true``."""
    obj = _object(payload, "stock location")
    location_id = _required_id(obj, "pk", "location identifier")
    level = obj.get("level")
    if type(level) is not int or level < 0:
        raise _fail("location level")
    path = _path(obj.get("path"), "location path", nullable=False)
    if path is None:  # pragma: no cover - not nullable
        raise _fail("location path")
    parent_id = _identifier(obj.get("parent"), "location parent", nullable=True)
    if (
        path[-1].category_id != location_id
        or len(path) != level + 1
        or (parent_id is None) != (level == 0)
        or (parent_id is not None and path[-2].category_id != parent_id)
    ):
        raise _fail("location hierarchy")
    return UpstreamLocation(
        location_id=location_id,
        name=_required_text(obj, "name", "location name", 200),
        description=_optional_text(obj, "description", "location description", 500),
        parent_id=parent_id,
        level=level,
        path=path,
        structural=_flag(obj.get("structural"), "location structural flag"),
        external=_flag(obj.get("external"), "location external flag"),
        stock_item_count_including_sublocations=_count(obj.get("items"), "location items"),
        sublocation_count_all_levels=_count(obj.get("sublocations"), "location sublocations"),
    )


# ------------------------------------------------------------------ selection lists


@dataclass(frozen=True, slots=True)
class UpstreamSelectionEntry:
    entry_id: int
    value: str
    label: str
    description: str
    active: bool


@dataclass(frozen=True, slots=True)
class UpstreamSelectionList:
    selection_list_id: int
    name: str
    description: str
    active: bool
    locked: bool
    entry_count: int
    entries: tuple[UpstreamSelectionEntry, ...]


def parse_selection_list(payload: JsonValue) -> UpstreamSelectionList:
    obj = _object(payload, "selection list")
    list_id = _required_id(obj, "pk", "selection list identifier")
    choices = obj.get("choices")
    if not isinstance(choices, list):
        raise _fail("selection list entries")
    entries = []
    for raw in choices:
        entry = _object(raw, "selection list entry")
        owner = entry.get("list")
        if owner is not None and owner != list_id:
            raise _fail("selection list entry owner")
        entries.append(
            UpstreamSelectionEntry(
                entry_id=_required_id(entry, "id", "selection entry identifier"),
                value=_required_text(entry, "value", "selection entry value", 300),
                label=_required_text(entry, "label", "selection entry label", 300),
                description=_optional_text(entry, "description", "selection description", 500),
                active=_flag(entry.get("active", True), "selection entry active flag"),
            )
        )
    entry_count = _count(obj.get("entry_count"), "selection list entry count")
    if entry_count is None:
        raise _fail("selection list entry count")
    return UpstreamSelectionList(
        selection_list_id=list_id,
        name=_required_text(obj, "name", "selection list name", 200),
        description=_optional_text(obj, "description", "selection list description", 500),
        active=_flag(obj.get("active", True), "selection list active flag"),
        locked=_flag(obj.get("locked", False), "selection list locked flag"),
        entry_count=entry_count,
        entries=tuple(entries),
    )
