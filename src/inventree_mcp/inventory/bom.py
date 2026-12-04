"""Bill of materials discovery and material requirements. Read-only.

Sources: InvenTree API v570 schema (``BomItem``, ``BomItemSubstitute`` serializers;
``/api/bom/`` with the ``part`` (assembly), ``uses`` (where-used), ``sub_part_detail``,
``part_detail`` and ``substitutes`` options; ``/api/bom/substitute/``). One request returns a
whole BOM level, with component details embedded, so no per-part requests are needed.

``uses`` is InvenTree's own where-used filter: besides direct use it also matches BOM items
that use a variant or template of the part, or the part as a substitute. Those rows are
labelled ``related``. The BOM list has no unique ordering key upstream, so a BOM is read as
a single window and is complete only if that window covers it.

Multilevel traversal is bounded in depth and in the number of assemblies read, and detects
cycles (an assembly that contains itself); a cycle is reported, not followed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint, JsonValue, QueryValue
from inventree_mcp.errors import UnexpectedResponseError
from inventree_mcp.inventory.decimals import DecimalString, parse_decimal
from inventree_mcp.inventory.models import Retrieval
from inventree_mcp.inventory.part_service import fetch_part, variant_ancestors
from inventree_mcp.inventory.upstream import (
    _flag,
    _object,
    _optional_text,
    _required_id,
    _required_text,
    _text,
)
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.pagination import PaginationLimits

__all__ = [
    "BomItem",
    "BomItemListResult",
    "BomSubstitute",
    "BomSubstituteListResult",
    "BomTreeResult",
    "MaterialRequirements",
    "WhereUsedResult",
    "get_bom_item",
    "get_bom_tree",
    "list_bom_items",
    "list_bom_substitutes",
    "material_requirements",
    "parse_bom_item",
    "where_used",
]

_CONFIG = ConfigDict(frozen=True, extra="forbid")
BOM_WINDOW: Final = 250  # items of one BOM level read in a single request
MAX_ASSEMBLIES: Final = 20  # distinct assemblies read in one traversal (request budget)
MAX_DEPTH: Final = 6

Kind = Literal["mandatory", "optional", "consumable"]
MaterialAssessment = Literal[
    "not_an_assembly",
    "no_bom",
    "shortages_found",
    "no_shortages_in_available_stock",
    "insufficient_information",
]


# ------------------------------------------------------------------------------ models


class BomPartRef(BaseModel):
    model_config = _CONFIG

    part_id: int
    name: str
    ipn: str | None
    revision: str | None
    description: str
    units: str | None
    active: bool
    assembly: bool
    component: bool
    virtual: bool


class BomSubstitute(BaseModel):
    model_config = _CONFIG

    substitute_id: int = Field(description="The substitute association itself (for removal).")
    bom_item_id: int
    part_id: int = Field(description="The substitute part.")
    part: BomPartRef | None = Field(description="Present when InvenTree embedded it.")


class BomStock(BaseModel):
    """InvenTree's per-item stock annotations for the component (decimal strings; null if
    InvenTree gave none). ``available_stock`` is InvenTree's figure: in-stock quantity of the
    component less its allocations to build and sales orders."""

    model_config = _CONFIG

    available_stock: DecimalString | None
    available_variant_stock: DecimalString | None
    available_substitute_stock: DecimalString | None
    external_stock: DecimalString | None
    on_order: DecimalString | None
    building: DecimalString | None


class BomItem(BaseModel):
    model_config = _CONFIG

    bom_item_id: int
    assembly_id: int = Field(description="The parent assembly (InvenTree: part).")
    component_id: int = Field(description="The component (InvenTree: sub_part).")
    component: BomPartRef | None
    quantity: DecimalString = Field(description="Per one assembly; see piece_count.")
    piece_count: int | None = Field(description="Cut-to-length items: total = quantity x this.")
    reference: str
    note: str
    kind: Kind = Field(description="consumable if consumable, else optional if optional.")
    optional: bool
    consumable: bool
    allow_variants: bool
    inherited: bool
    validated: bool
    setup_quantity: DecimalString | None
    attrition: DecimalString | None = Field(description="Percent.")
    rounding_multiple: DecimalString | None
    stock: BomStock
    substitutes: tuple[BomSubstitute, ...] | None = Field(
        description="Only when requested (include_substitutes)."
    )


class BomItemListResult(BaseModel):
    model_config = _CONFIG

    assembly_id: int
    assembly_flag: bool = Field(description="Whether InvenTree marks the part as an assembly.")
    items: tuple[BomItem, ...]
    retrieval: Retrieval


class WhereUsedItem(BaseModel):
    model_config = _CONFIG

    relation: Literal["direct", "related"] = Field(
        description=(
            "direct: the part is the BOM item's component. related: InvenTree matched it "
            "through a variant, template or substitute relation."
        )
    )
    assembly: BomPartRef | None
    item: BomItem


class WhereUsedResult(BaseModel):
    model_config = _CONFIG

    part_id: int
    usages: tuple[WhereUsedItem, ...]
    retrieval: Retrieval


class BomSubstituteListResult(BaseModel):
    model_config = _CONFIG

    bom_item_id: int
    substitutes: tuple[BomSubstitute, ...]
    retrieval: Retrieval


class BomTreeRow(BaseModel):
    model_config = _CONFIG

    level: int = Field(description="1 for the root assembly's own items.")
    path: tuple[int, ...] = Field(description="Assembly ids from the root to this item's parent.")
    item: BomItem
    expanded: bool = Field(description="True if this component's own BOM follows.")
    not_expanded_reason: Literal["leaf", "cycle", "depth", "assembly_limit"] | None


class BomTreeResult(BaseModel):
    model_config = _CONFIG

    root_part_id: int
    max_depth: int
    rows: tuple[BomTreeRow, ...]
    assemblies_read: int
    cycles_detected: bool
    complete: bool = Field(description="Every BOM level was read in full and nothing was cut.")
    incomplete_reasons: tuple[str, ...]


class RequirementComponent(BaseModel):
    model_config = _CONFIG

    part_id: int
    part: BomPartRef | None
    kind: Kind
    required_quantity: DecimalString
    available_stock: DecimalString | None
    available_variant_stock: DecimalString | None
    available_substitute_stock: DecimalString | None
    shortage: DecimalString | None = Field(
        description="required - available_stock (own stock only), at least 0; null if unknown."
    )
    shortage_with_alternates: DecimalString | None = Field(
        description="Also counts variant stock (if allowed) and substitute stock."
    )
    on_order: DecimalString | None
    status: Literal["sufficient", "shortage", "unknown_stock", "virtual"]


class RequirementAssembly(BaseModel):
    model_config = _CONFIG

    part_id: int
    part: BomPartRef | None
    kind: Kind
    required_quantity: DecimalString
    available_stock: DecimalString | None
    quantity_to_build: DecimalString | None = Field(
        description="Multilevel only: what the components below were calculated for."
    )


class MaterialRequirements(BaseModel):
    model_config = _CONFIG

    part_id: int
    build_quantity: int
    multilevel: bool
    use_subassembly_stock: bool
    components: tuple[RequirementComponent, ...]
    subassemblies: tuple[RequirementAssembly, ...]
    assessment: MaterialAssessment = Field(
        description=("Mandatory items only. It is never a statement that the build is feasible.")
    )
    complete: bool = Field(description="Whether the requested traversal completed.")
    incomplete_reasons: tuple[str, ...]
    cycles_detected: bool
    assemblies_read: int
    caveats: tuple[str, ...]


CAVEATS: Final = (
    "Quantities are the BOM's per-assembly quantities times the build quantity, with "
    "attrition (percent), setup quantity and rounding multiple applied as this tool "
    "interprets InvenTree's BOM fields; InvenTree's own build calculation is authoritative.",
    "Stock is InvenTree's available_stock per BOM item (in stock less allocations to build and "
    "sales orders). Expired, quarantined or external stock, status and location are not "
    "considered; the same stock is not reserved across lines or other builds.",
    "Variant and substitute stock is shown separately and is not counted in shortage; "
    "shortage_with_alternates counts it and may count the same stock more than once.",
    "Optional and consumable items are listed but excluded from the assessment.",
    "Without use_subassembly_stock, sub-assemblies are assumed to be built entirely from "
    "their components; their own stock is shown but not subtracted. With it, available "
    "sub-assembly stock is subtracted first. Allocations to other builds are InvenTree's.",
    "No purchasing, supplier, lead-time or on-order quantities are used for shortage.",
)


# ----------------------------------------------------------------------------- parsing


def _quantity(obj: dict[str, JsonValue], key: str, what: str) -> Decimal | None:
    return parse_decimal(obj.get(key), what)


def parse_part_ref(payload: JsonValue) -> BomPartRef:
    obj = _object(payload, "BOM part")
    return BomPartRef(
        part_id=_required_id(obj, "pk", "BOM part identifier"),
        name=_required_text(obj, "name", "BOM part name", 200),
        ipn=_text(obj.get("IPN"), "BOM part IPN", 200, nullable=True) or None,
        revision=_text(obj.get("revision"), "BOM part revision", 200, nullable=True) or None,
        description=_optional_text(obj, "description", "BOM part description", 500),
        units=_text(obj.get("units"), "BOM part units", 100, nullable=True) or None,
        active=_flag(obj.get("active"), "BOM part active flag"),
        assembly=_flag(obj.get("assembly"), "BOM part assembly flag"),
        component=_flag(obj.get("component"), "BOM part component flag"),
        virtual=_flag(obj.get("virtual"), "BOM part virtual flag"),
    )


def parse_substitute(payload: JsonValue) -> BomSubstitute:
    obj = _object(payload, "BOM substitute")
    detail = obj.get("part_detail")
    return BomSubstitute(
        substitute_id=_required_id(obj, "pk", "substitute identifier"),
        bom_item_id=_required_id(obj, "bom_item", "substitute BOM item"),
        part_id=_required_id(obj, "part", "substitute part"),
        part=None if detail is None else parse_part_ref(detail),
    )


def parse_bom_item(payload: JsonValue) -> BomItem:
    obj = _object(payload, "BOM item")
    detail = obj.get("sub_part_detail")
    quantity = parse_decimal(obj.get("quantity"), "BOM quantity", nullable=False)
    if quantity is None:  # pragma: no cover - nullable=False never returns None
        raise UnexpectedResponseError("InvenTree returned an unexpected BOM quantity")
    pieces = obj.get("piece_count")
    if pieces is not None and (type(pieces) is not int or pieces < 0):
        raise UnexpectedResponseError("InvenTree returned an unexpected BOM piece count")
    optional = _flag(obj.get("optional"), "BOM optional flag")
    consumable = _flag(obj.get("consumable"), "BOM consumable flag")
    subs = obj.get("substitutes")
    if subs is not None and not isinstance(subs, list):
        raise UnexpectedResponseError("InvenTree returned unexpected BOM substitutes")
    return BomItem(
        bom_item_id=_required_id(obj, "pk", "BOM item identifier"),
        assembly_id=_required_id(obj, "part", "BOM assembly"),
        component_id=_required_id(obj, "sub_part", "BOM component"),
        component=None if detail is None else parse_part_ref(detail),
        quantity=quantity,
        piece_count=pieces,
        reference=_optional_text(obj, "reference", "BOM reference", 5000),
        note=_optional_text(obj, "note", "BOM note", 500),
        kind="consumable" if consumable else ("optional" if optional else "mandatory"),
        optional=optional,
        consumable=consumable,
        allow_variants=_flag(obj.get("allow_variants"), "BOM allow-variants flag"),
        inherited=_flag(obj.get("inherited"), "BOM inherited flag"),
        validated=_flag(obj.get("validated"), "BOM validated flag"),
        setup_quantity=_quantity(obj, "setup_quantity", "BOM setup quantity"),
        attrition=_quantity(obj, "attrition", "BOM attrition"),
        rounding_multiple=_quantity(obj, "rounding_multiple", "BOM rounding multiple"),
        stock=BomStock(
            available_stock=_quantity(obj, "available_stock", "BOM available stock"),
            available_variant_stock=_quantity(obj, "available_variant_stock", "BOM variant stock"),
            available_substitute_stock=_quantity(
                obj, "available_substitute_stock", "BOM substitute stock"
            ),
            external_stock=_quantity(obj, "external_stock", "BOM external stock"),
            on_order=_quantity(obj, "on_order", "BOM on-order quantity"),
            building=_quantity(obj, "building", "BOM building quantity"),
        ),
        substitutes=None if subs is None else tuple(parse_substitute(s) for s in subs),
    )


# ------------------------------------------------------------------------------ reading


async def _window(
    ops: ProtectedOperations,
    budget: OperationBudget,
    endpoint: Endpoint,
    params: dict[str, QueryValue],
    *,
    limit: int,
    offset: int,
) -> tuple[list[JsonValue], Retrieval]:
    paged = await ops.get_paginated(
        endpoint,
        params,
        budget=budget,
        ordering=None,  # no unique ordering key upstream: completeness is never overstated
        limits=PaginationLimits(page_size=limit, max_pages=1, max_items=limit),
        requested_limit=limit,
        start_offset=offset,
    )
    return list(paged.items), Retrieval.from_paged(paged, offset)


async def check_bom_owners(
    ops: ProtectedOperations,
    budget: OperationBudget,
    assembly_id: int,
    items: tuple[BomItem, ...],
) -> None:
    inherited = [item for item in items if item.assembly_id != assembly_id]
    if inherited:
        part = await fetch_part(ops, budget, assembly_id)
        ancestors = await variant_ancestors(ops, budget, part)
        if any(not item.inherited or item.assembly_id not in ancestors for item in inherited):
            raise UnexpectedResponseError("InvenTree returned an unrelated BOM item")


async def list_bom_items(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    part_id: int,
    include_substitutes: bool,
    limit: int,
    offset: int,
) -> BomItemListResult:
    part = await fetch_part(ops, budget, part_id)  # unknown part -> not found
    params: dict[str, QueryValue] = {"part": part_id, "sub_part_detail": True}
    if include_substitutes:
        params["substitutes"] = True
    items, retrieval = await _window(
        ops, budget, Endpoint.BOM_LIST, params, limit=limit, offset=offset
    )
    parsed = tuple(parse_bom_item(item) for item in items)
    await check_bom_owners(ops, budget, part_id, parsed)
    return BomItemListResult(
        assembly_id=part_id,
        assembly_flag=part.flags["assembly"],
        items=parsed,
        retrieval=retrieval,
    )


async def get_bom_item(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    bom_item_id: int,
    include_substitutes: bool,
) -> BomItem:
    params: dict[str, QueryValue] = {"sub_part_detail": True}
    if include_substitutes:
        params["substitutes"] = True
    item = parse_bom_item(
        await ops.get_json(Endpoint.BOM_DETAIL, params, budget=budget, object_id=bom_item_id)
    )
    if item.bom_item_id != bom_item_id:
        raise UnexpectedResponseError("InvenTree returned a different BOM item")
    return item


async def where_used(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    part_id: int,
    limit: int,
    offset: int,
) -> WhereUsedResult:
    await fetch_part(ops, budget, part_id)
    items, retrieval = await _window(
        ops,
        budget,
        Endpoint.BOM_LIST,
        {"uses": part_id, "part_detail": True, "sub_part_detail": True},
        limit=limit,
        offset=offset,
    )
    usages = []
    for payload in items:
        item = parse_bom_item(payload)
        detail = _object(payload, "BOM item").get("part_detail")
        usages.append(
            WhereUsedItem(
                relation="direct" if item.component_id == part_id else "related",
                assembly=None if detail is None else parse_part_ref(detail),
                item=item,
            )
        )
    return WhereUsedResult(part_id=part_id, usages=tuple(usages), retrieval=retrieval)


async def list_bom_substitutes(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    bom_item_id: int,
    limit: int,
    offset: int,
) -> BomSubstituteListResult:
    await get_bom_item(ops, budget, bom_item_id=bom_item_id, include_substitutes=False)
    items, retrieval = await _window(
        ops,
        budget,
        Endpoint.BOM_SUBSTITUTE_LIST,
        {"bom_item": bom_item_id},
        limit=limit,
        offset=offset,
    )
    subs = tuple(parse_substitute(item) for item in items)
    if any(s.bom_item_id != bom_item_id for s in subs):
        raise UnexpectedResponseError("InvenTree ignored the BOM item filter")
    return BomSubstituteListResult(bom_item_id=bom_item_id, substitutes=subs, retrieval=retrieval)


# --------------------------------------------------------------------------- traversal


@dataclass(slots=True)
class _Reader:
    """Reads each assembly's BOM level once (cached) and records why a read is incomplete."""

    ops: ProtectedOperations
    budget: OperationBudget
    boms: dict[int, tuple[BomItem, ...]] = field(default_factory=dict)
    reasons: set[str] = field(default_factory=set)
    incomplete: set[int] = field(default_factory=set)
    cycles: bool = False

    async def level(self, assembly_id: int) -> tuple[BomItem, ...]:
        if assembly_id not in self.boms:
            paged = await self.ops.get_paginated(
                Endpoint.BOM_LIST,
                {"part": assembly_id, "sub_part_detail": True},
                budget=self.budget,
                ordering=None,
                limits=PaginationLimits(page_size=BOM_WINDOW, max_pages=1, max_items=BOM_WINDOW),
            )
            items = tuple(parse_bom_item(item) for item in paged.items)
            await check_bom_owners(self.ops, self.budget, assembly_id, items)
            if not paged.complete:
                self.incomplete.add(assembly_id)
                self.reasons.add("a BOM was not read completely")
            self.boms[assembly_id] = items
        return self.boms[assembly_id]

    def can_open(self, item: BomItem, path: tuple[int, ...], level: int, max_depth: int) -> str:
        """'' if the component's BOM may be read now, else why not."""
        component = item.component
        if component is None or not component.assembly:
            return "leaf"
        if item.component_id in path:
            self.cycles = True
            self.reasons.add("a cycle was found")
            return "cycle"
        if level >= max_depth:
            self.reasons.add("the depth limit cut the traversal")
            return "depth"
        if item.component_id not in self.boms and len(self.boms) >= MAX_ASSEMBLIES:
            self.reasons.add("the assembly limit cut the traversal")
            return "assembly_limit"
        return ""


async def get_bom_tree(
    ops: ProtectedOperations, budget: OperationBudget, *, part_id: int, max_depth: int
) -> BomTreeResult:
    await fetch_part(ops, budget, part_id)
    reader = _Reader(ops, budget)
    rows: list[BomTreeRow] = []

    async def visit(assembly_id: int, path: tuple[int, ...], level: int) -> None:
        for item in await reader.level(assembly_id):
            why = reader.can_open(item, path, level, max_depth)
            rows.append(
                BomTreeRow(
                    level=level,
                    path=path,
                    item=item,
                    expanded=not why,
                    not_expanded_reason=why or None,  # type: ignore[arg-type]
                )
            )
            if not why:
                await visit(item.component_id, (*path, item.component_id), level + 1)

    await visit(part_id, (part_id,), 1)
    reasons = tuple(sorted(reader.reasons))
    return BomTreeResult(
        root_part_id=part_id,
        max_depth=max_depth,
        rows=tuple(rows),
        assemblies_read=len(reader.boms),
        cycles_detected=reader.cycles,
        complete=not reasons,
        incomplete_reasons=reasons,
    )


# ------------------------------------------------------------------------- requirements


def required_quantity(item: BomItem, build_quantity: Decimal) -> Decimal:
    """Quantity of the component for ``build_quantity`` assemblies (see CAVEATS)."""
    base = item.quantity * Decimal(item.piece_count or 1) * build_quantity
    total = base + base * (item.attrition or Decimal(0)) / 100 + (item.setup_quantity or 0)
    multiple = item.rounding_multiple
    if multiple and multiple > 0:
        total = (total / multiple).to_integral_value(rounding=ROUND_CEILING) * multiple
    return total


def _inherit(parent: Kind, own: Kind) -> Kind:
    return own if parent == "mandatory" else parent


@dataclass(slots=True)
class _Need:
    part: BomPartRef | None
    required: Decimal
    item: BomItem
    allow_variants: bool


async def material_requirements(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    part_id: int,
    build_quantity: int,
    multilevel: bool,
    use_subassembly_stock: bool,
    max_depth: int,
) -> MaterialRequirements:
    part = await fetch_part(ops, budget, part_id)
    reader = _Reader(ops, budget)
    needs: dict[tuple[int, Kind], _Need] = {}
    assemblies: list[RequirementAssembly] = []
    unknown_assembly_stock = False

    def need(item: BomItem, kind: Kind, required: Decimal) -> None:
        key = (item.component_id, kind)
        if key not in needs:
            needs[key] = _Need(item.component, Decimal(0), item, False)
        needs[key].required += required
        needs[key].allow_variants = needs[key].allow_variants or item.allow_variants

    async def expand(
        assembly_id: int, quantity: Decimal, path: tuple[int, ...], level: int, parent: Kind
    ) -> None:
        nonlocal unknown_assembly_stock
        for item in await reader.level(assembly_id):
            kind = _inherit(parent, item.kind)
            required = required_quantity(item, quantity)
            is_assembly = item.component is not None and item.component.assembly
            if not is_assembly or not multilevel:
                need(item, kind, required)  # a component (or a sub-assembly taken as one)
                continue
            why = reader.can_open(item, path, level, max_depth)
            available = item.stock.available_stock
            to_build = required
            if use_subassembly_stock:
                if available is None:
                    unknown_assembly_stock = True
                else:
                    to_build = max(Decimal(0), required - available)
            assemblies.append(_assembly_line(item, kind, required, None if why else to_build))
            if why:  # cycle, depth or assembly limit: it stays a requirement itself
                need(item, kind, required)
            elif to_build > 0:
                await expand(
                    item.component_id, to_build, (*path, item.component_id), level + 1, kind
                )

    await expand(part_id, Decimal(build_quantity), (part_id,), 1, "mandatory")
    components = tuple(_component(key[0], key[1], need) for key, need in sorted(needs.items()))
    reasons = set(reader.reasons)
    if unknown_assembly_stock:
        reasons.add("sub-assembly stock was unknown, so none was subtracted")
    mandatory = [c for c in components if c.kind == "mandatory"]
    assessment: MaterialAssessment
    if not part.flags["assembly"]:
        assessment = "not_an_assembly"
    elif not reasons and not reader.boms[part_id]:
        assessment = "no_bom"
    elif any(c.status == "shortage" for c in mandatory):
        assessment = "shortages_found"
    elif reasons or any(c.status == "unknown_stock" for c in mandatory):
        assessment = "insufficient_information"
    else:
        assessment = "no_shortages_in_available_stock"
    return MaterialRequirements(
        part_id=part_id,
        build_quantity=build_quantity,
        multilevel=multilevel,
        use_subassembly_stock=use_subassembly_stock,
        components=components,
        subassemblies=tuple(assemblies),
        assessment=assessment,
        complete=not reasons,
        incomplete_reasons=tuple(sorted(reasons)),
        cycles_detected=reader.cycles,
        assemblies_read=len(reader.boms),
        caveats=CAVEATS,
    )


def _assembly_line(
    item: BomItem, kind: Kind, required: Decimal, to_build: Decimal | None
) -> RequirementAssembly:
    return RequirementAssembly(
        part_id=item.component_id,
        part=item.component,
        kind=kind,
        required_quantity=required,
        available_stock=item.stock.available_stock,
        quantity_to_build=to_build,
    )


def _component(part_id: int, kind: Kind, need: _Need) -> RequirementComponent:
    stock = need.item.stock
    own = stock.available_stock
    variant = stock.available_variant_stock if need.allow_variants else None
    substitutes = stock.available_substitute_stock
    virtual = need.part is not None and need.part.virtual
    shortage = None if own is None else max(Decimal(0), need.required - own)
    extra = (variant or Decimal(0)) + (substitutes or Decimal(0))
    with_alternates = None if own is None else max(Decimal(0), need.required - own - extra)
    status: Literal["sufficient", "shortage", "unknown_stock", "virtual"]
    if virtual:
        status = "virtual"
        shortage = with_alternates = None
    elif own is None:
        status = "unknown_stock"
    else:
        status = "shortage" if shortage else "sufficient"
    return RequirementComponent(
        part_id=part_id,
        part=need.part,
        kind=kind,
        required_quantity=need.required,
        available_stock=own,
        available_variant_stock=stock.available_variant_stock,
        available_substitute_stock=substitutes,
        shortage=shortage,
        shortage_with_alternates=with_alternates,
        on_order=stock.on_order,
        status=status,
    )
