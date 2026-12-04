"""Manufacturer and supplier discovery: companies, manufacturer parts, supplier parts.

Sources: InvenTree API v570 schema (``Company``, ``ManufacturerPart``, ``SupplierPart``
serializers; ``/api/company/``, ``/api/company/part/manufacturer/``, ``/api/company/part/``).
Related objects are returned as identifiers; use ``get_part`` or ``get_company`` for details.
Datasheets are attachments in InvenTree 1.x and are not part of these records. Upstream text
is untrusted data. Result lists are not completely ordered upstream (no unique ordering key),
so a window is never reported as a complete collection unless it covers all of it.
"""

from __future__ import annotations

from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint, JsonValue, QueryValue
from inventree_mcp.errors import InvalidInputError, SourcingRefusal, UnexpectedResponseError
from inventree_mcp.inventory.decimals import DecimalString
from inventree_mcp.inventory.models import Retrieval
from inventree_mcp.inventory.purchasing import _currency, _price
from inventree_mcp.inventory.upstream import (
    _count,
    _flag,
    _identifier,
    _object,
    _optional_text,
    _required_id,
    _required_text,
    _text,
)
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.pagination import PaginationLimits

__all__ = [
    "Company",
    "CompanyListResult",
    "ManufacturerPart",
    "ManufacturerPartListResult",
    "SupplierPart",
    "SupplierPartListResult",
    "SupplierPriceBreak",
    "SupplierPriceBreakListResult",
    "get_company",
    "get_manufacturer_part",
    "get_supplier_part",
    "get_supplier_price_break",
    "list_companies",
    "list_manufacturer_parts",
    "list_supplier_parts",
    "list_supplier_price_breaks",
    "parse_supplier_price_break",
]

_CONFIG = ConfigDict(frozen=True, extra="forbid")
_URL: Final = 2000


class Company(BaseModel):
    model_config = _CONFIG

    company_id: int
    name: str
    description: str
    website: str
    link: str
    active: bool
    is_manufacturer: bool
    is_supplier: bool
    is_customer: bool
    parts_manufactured: int | None
    parts_supplied: int | None


class ManufacturerPart(BaseModel):
    model_config = _CONFIG

    manufacturer_part_id: int
    part_id: int
    manufacturer_id: int
    mpn: str | None
    description: str
    link: str


class SupplierPart(BaseModel):
    model_config = _CONFIG

    supplier_part_id: int
    part_id: int
    supplier_id: int
    sku: str
    manufacturer_part_id: int | None
    description: str
    link: str
    active: bool


class SupplierPriceBreak(BaseModel):
    """One native quantity price break of a supplier part."""

    model_config = _CONFIG

    price_break_id: int
    supplier_part_id: int
    supplier_id: int
    quantity: DecimalString = Field(description="Native quantity threshold.")
    price: DecimalString | None = Field(description="Native unit price; null means no price.")
    currency: str | None
    updated: str | None


class SupplierPriceBreakListResult(BaseModel):
    model_config = _CONFIG

    price_breaks: tuple[SupplierPriceBreak, ...]
    retrieval: Retrieval


class CompanyListResult(BaseModel):
    model_config = _CONFIG

    companies: tuple[Company, ...]
    retrieval: Retrieval


class ManufacturerPartListResult(BaseModel):
    model_config = _CONFIG

    manufacturer_parts: tuple[ManufacturerPart, ...]
    retrieval: Retrieval


class SupplierPartListResult(BaseModel):
    model_config = _CONFIG

    supplier_parts: tuple[SupplierPart, ...]
    retrieval: Retrieval


def _nullable_text(obj: dict[str, JsonValue], key: str, what: str, size: int) -> str:
    return _text(obj.get(key), what, size, nullable=True) or ""


def parse_company(payload: JsonValue) -> Company:
    obj = _object(payload, "company")
    return Company(
        company_id=_required_id(obj, "pk", "company identifier"),
        name=_required_text(obj, "name", "company name", 100),
        description=_optional_text(obj, "description", "company description", 500),
        website=_nullable_text(obj, "website", "company website", _URL),
        link=_nullable_text(obj, "link", "company link", _URL),
        active=_flag(obj.get("active"), "company active flag"),
        is_manufacturer=_flag(obj.get("is_manufacturer"), "company manufacturer flag"),
        is_supplier=_flag(obj.get("is_supplier"), "company supplier flag"),
        is_customer=_flag(obj.get("is_customer"), "company customer flag"),
        parts_manufactured=_count(obj.get("parts_manufactured"), "manufactured part count"),
        parts_supplied=_count(obj.get("parts_supplied"), "supplied part count"),
    )


def parse_manufacturer_part(payload: JsonValue) -> ManufacturerPart:
    obj = _object(payload, "manufacturer part")
    return ManufacturerPart(
        manufacturer_part_id=_required_id(obj, "pk", "manufacturer part identifier"),
        part_id=_required_id(obj, "part", "manufacturer part target"),
        manufacturer_id=_required_id(obj, "manufacturer", "manufacturer"),
        mpn=_text(obj.get("MPN"), "manufacturer part number", 100, nullable=True),
        description=_nullable_text(obj, "description", "manufacturer part description", 250),
        link=_nullable_text(obj, "link", "manufacturer part link", _URL),
    )


def parse_supplier_part(payload: JsonValue) -> SupplierPart:
    obj = _object(payload, "supplier part")
    return SupplierPart(
        supplier_part_id=_required_id(obj, "pk", "supplier part identifier"),
        part_id=_required_id(obj, "part", "supplier part target"),
        supplier_id=_required_id(obj, "supplier", "supplier"),
        sku=_required_text(obj, "SKU", "supplier part number", 100),
        manufacturer_part_id=_identifier(
            obj.get("manufacturer_part"), "supplier part manufacturer part", nullable=True
        ),
        description=_nullable_text(obj, "description", "supplier part description", 250),
        link=_nullable_text(obj, "link", "supplier part link", _URL),
        active=_flag(obj.get("active"), "supplier part active flag"),
    )


async def _list(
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


async def _explain_company_filter(
    ops: ProtectedOperations,
    budget: OperationBudget,
    error: InvalidInputError,
    company_id: int | None,
    *,
    manufacturer: bool,
) -> None:
    """Explain an HTTP 400 for a company filter; the native filter admits only that role."""
    if error.status_code != 400 or company_id is None:
        return
    company = await get_company(ops, budget, company_id=company_id)  # NotFoundError if missing
    if manufacturer and not company.is_manufacturer:
        raise InvalidInputError(SourcingRefusal.MANUFACTURER_ROLE) from None
    if not manufacturer and not company.is_supplier:
        raise InvalidInputError(SourcingRefusal.SUPPLIER_ROLE) from None


def _filters(**values: QueryValue | None) -> dict[str, QueryValue]:
    return {k: v for k, v in values.items() if v is not None}


async def list_companies(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    search: str | None,
    is_manufacturer: bool | None,
    is_supplier: bool | None,
    active: bool | None,
    limit: int,
    offset: int,
) -> CompanyListResult:
    items, retrieval = await _list(
        ops,
        budget,
        Endpoint.COMPANY_LIST,
        _filters(
            search=search, is_manufacturer=is_manufacturer, is_supplier=is_supplier, active=active
        ),
        limit=limit,
        offset=offset,
    )
    companies = tuple(parse_company(item) for item in items)
    for company in companies:
        if is_manufacturer is not None and company.is_manufacturer is not is_manufacturer:
            raise UnexpectedResponseError("InvenTree did not honor the is_manufacturer filter")
        if is_supplier is not None and company.is_supplier is not is_supplier:
            raise UnexpectedResponseError("InvenTree did not honor the is_supplier filter")
        if active is not None and company.active is not active:
            raise UnexpectedResponseError("InvenTree ignored the active filter")
    return CompanyListResult(companies=companies, retrieval=retrieval)


async def get_company(
    ops: ProtectedOperations, budget: OperationBudget, *, company_id: int
) -> Company:
    company = parse_company(
        await ops.get_json(Endpoint.COMPANY_DETAIL, budget=budget, object_id=company_id)
    )
    if company.company_id != company_id:
        raise UnexpectedResponseError("InvenTree returned a different company than requested")
    return company


async def list_manufacturer_parts(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    search: str | None,
    part_id: int | None,
    manufacturer_id: int | None,
    mpn: str | None,
    limit: int,
    offset: int,
) -> ManufacturerPartListResult:
    try:
        items, retrieval = await _list(
            ops,
            budget,
            Endpoint.MANUFACTURER_PART_LIST,
            _filters(search=search, part=part_id, manufacturer=manufacturer_id, MPN=mpn),
            limit=limit,
            offset=offset,
        )
    except InvalidInputError as error:
        await _explain_company_filter(ops, budget, error, manufacturer_id, manufacturer=True)
        raise
    parts = tuple(parse_manufacturer_part(item) for item in items)
    for mp in parts:
        if (part_id is not None and mp.part_id != part_id) or (
            manufacturer_id is not None and mp.manufacturer_id != manufacturer_id
        ):
            raise UnexpectedResponseError("InvenTree ignored a manufacturer part filter")
    return ManufacturerPartListResult(manufacturer_parts=parts, retrieval=retrieval)


async def get_manufacturer_part(
    ops: ProtectedOperations, budget: OperationBudget, *, manufacturer_part_id: int
) -> ManufacturerPart:
    mp = parse_manufacturer_part(
        await ops.get_json(
            Endpoint.MANUFACTURER_PART_DETAIL, budget=budget, object_id=manufacturer_part_id
        )
    )
    if mp.manufacturer_part_id != manufacturer_part_id:
        raise UnexpectedResponseError("InvenTree returned a different manufacturer part")
    return mp


async def list_supplier_parts(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    search: str | None,
    part_id: int | None,
    supplier_id: int | None,
    manufacturer_part_id: int | None,
    sku: str | None,
    active: bool | None,
    limit: int,
    offset: int,
) -> SupplierPartListResult:
    try:
        items, retrieval = await _list(
            ops,
            budget,
            Endpoint.SUPPLIER_PART_LIST,
            _filters(
                search=search,
                part=part_id,
                supplier=supplier_id,
                manufacturer_part=manufacturer_part_id,
                SKU=sku,
                active=active,
            ),
            limit=limit,
            offset=offset,
        )
    except InvalidInputError as error:
        await _explain_company_filter(ops, budget, error, supplier_id, manufacturer=False)
        raise
    parts = tuple(parse_supplier_part(item) for item in items)
    for sp in parts:
        if (
            (part_id is not None and sp.part_id != part_id)
            or (supplier_id is not None and sp.supplier_id != supplier_id)
            or (
                manufacturer_part_id is not None and sp.manufacturer_part_id != manufacturer_part_id
            )
            or (active is not None and sp.active is not active)
        ):
            raise UnexpectedResponseError("InvenTree ignored a supplier part filter")
    return SupplierPartListResult(supplier_parts=parts, retrieval=retrieval)


async def get_supplier_part(
    ops: ProtectedOperations, budget: OperationBudget, *, supplier_part_id: int
) -> SupplierPart:
    sp = parse_supplier_part(
        await ops.get_json(Endpoint.SUPPLIER_PART_DETAIL, budget=budget, object_id=supplier_part_id)
    )
    if sp.supplier_part_id != supplier_part_id:
        raise UnexpectedResponseError("InvenTree returned a different supplier part")
    return sp


def parse_supplier_price_break(payload: JsonValue) -> SupplierPriceBreak:
    obj = _object(payload, "supplier price break")
    quantity = _price(obj.get("quantity"), "price break quantity")
    if quantity is None or quantity <= 0:
        raise UnexpectedResponseError("InvenTree returned an invalid price break quantity")
    return SupplierPriceBreak(
        price_break_id=_required_id(obj, "pk", "price break identifier"),
        supplier_part_id=_required_id(obj, "part", "price break supplier part"),
        supplier_id=_required_id(obj, "supplier", "price break supplier"),
        quantity=quantity,
        price=_price(obj.get("price"), "price break price"),
        currency=_currency(obj.get("price_currency"), "price break currency"),
        updated=_text(obj.get("updated"), "price break update time", 64, nullable=True),
    )


async def get_supplier_price_break(
    ops: ProtectedOperations, budget: OperationBudget, *, price_break_id: int
) -> SupplierPriceBreak:
    found = parse_supplier_price_break(
        await ops.get_json(
            Endpoint.SUPPLIER_PRICE_BREAK_DETAIL, budget=budget, object_id=price_break_id
        )
    )
    if found.price_break_id != price_break_id:
        raise UnexpectedResponseError("InvenTree returned a different price break")
    return found


async def list_supplier_price_breaks(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    supplier_part_id: int,
    limit: int,
    offset: int,
) -> SupplierPriceBreakListResult:
    try:
        items, retrieval = await _list(
            ops,
            budget,
            Endpoint.SOURCING_PRICE_BREAKS,
            {"part": supplier_part_id},
            limit=limit,
            offset=offset,
        )
    except InvalidInputError as error:
        if error.status_code == 400:  # the native filter refuses an unknown supplier part
            await get_supplier_part(ops, budget, supplier_part_id=supplier_part_id)
        raise
    breaks = tuple(parse_supplier_price_break(item) for item in items)
    if any(pb.supplier_part_id != supplier_part_id for pb in breaks):
        raise UnexpectedResponseError("InvenTree ignored the supplier part filter")
    return SupplierPriceBreakListResult(price_breaks=breaks, retrieval=retrieval)
