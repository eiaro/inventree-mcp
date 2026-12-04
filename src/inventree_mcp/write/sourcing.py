"""Validation and read-back for company, manufacturer part and supplier part changes.

These change types are part of the structure plan framework (``write.structure``): the same
plan/apply tools, snapshots (read-compare), deletion confirmation, audit and partial-result
reporting. This module adds what they need beyond the generic steps:

* plan-time validation of associations (the part, the manufacturer or supplier company with
  its role, the manufacturer part belonging to the same part) and of the external identifiers
  (an MPN may exist once per manufacturer, a SKU once per supplier, a company name once);
* read-back verification after a change.

InvenTree enforces its own constraints as well; this refuses what it can detect early.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Final

from pydantic import BaseModel

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint, JsonValue, QueryValue
from inventree_mcp.errors import (
    InvalidInputError,
    InvenTreeMCPError,
    NotFoundError,
    SourcingRefusal,
    UnexpectedResponseError,
)
from inventree_mcp.inventory.companies import (
    SupplierPriceBreak,
    get_company,
    get_manufacturer_part,
    get_supplier_part,
    get_supplier_price_break,
    parse_company,
    parse_manufacturer_part,
    parse_supplier_part,
    parse_supplier_price_break,
)
from inventree_mcp.inventory.part_service import fetch_part
from inventree_mcp.inventory.purchasing import supported_currencies
from inventree_mcp.inventory.upstream import _object
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.write.parts import count_dependencies
from inventree_mcp.write.pricing import require_verifiable_price
from inventree_mcp.write.structure_models import (
    COMPANY_DEPENDENCIES,
    CompanyCreate,
    CompanyUpdate,
    ManufacturerPartCreate,
    ManufacturerPartDelete,
    ManufacturerPartUpdate,
    Scalar,
    StructureChange,
    SupplierPartCreate,
    SupplierPartUpdate,
    SupplierPriceBreakCreate,
    SupplierPriceBreakPatch,
    SupplierPriceBreakUpdate,
)

__all__ = [
    "MAX_COMPANY_DELETES",
    "MAX_SOURCING_STEPS",
    "Checks",
    "company_dependencies",
    "dependents",
    "is_sourcing",
    "request_body",
    "validate",
    "verify",
]

PREFIXES: Final = ("company_", "manufacturer_part_", "supplier_part_", "supplier_price_break_")
MAX_SOURCING_STEPS: Final = 6  # keeps plan and apply (snapshot, request, read-back) in budget
MAX_COMPANY_DELETES: Final = 2  # each snapshot also reads every dependency count
_CURRENCY: Final = re.compile(r"[A-Z]{3}")
#: Native filters for what a company deletion affects (InvenTree 1.7.4). Contacts, addresses,
#: manufacturer parts, supplier parts and their price breaks cascade; order and stock
#: references to the company are cleared.
COMPANY_DEPENDENCY_FILTERS: Final = {
    "manufacturer_parts": (Endpoint.MANUFACTURER_PART_LIST, "manufacturer"),
    "supplier_parts": (Endpoint.SUPPLIER_PART_LIST, "supplier"),
    "supplier_price_breaks": (Endpoint.SOURCING_PRICE_BREAKS, "supplier"),
    "contacts": (Endpoint.SOURCING_CONTACTS, "company"),
    "addresses": (Endpoint.SOURCING_ADDRESSES, "company"),
    "purchase_orders": (Endpoint.PURCHASE_ORDER_LIST, "supplier"),
    "sales_orders": (Endpoint.SALES_ORDER_LIST, "customer"),
    "return_orders": (Endpoint.RETURN_ORDER_LIST, "customer"),
    "customer_stock_items": (Endpoint.STOCK_LIST, "customer"),
}
#: Request body field -> attribute of the parsed record, for read-back comparison.
FIELD_MAP: Final = {
    "company": {
        "name": "name",
        "description": "description",
        "website": "website",
        "link": "link",
        "active": "active",
        "is_manufacturer": "is_manufacturer",
        "is_supplier": "is_supplier",
        "is_customer": "is_customer",
    },
    "manufacturer_part": {
        "part": "part_id",
        "manufacturer": "manufacturer_id",
        "MPN": "mpn",
        "description": "description",
        "link": "link",
    },
    "supplier_part": {
        "part": "part_id",
        "supplier": "supplier_id",
        "SKU": "sku",
        "manufacturer_part": "manufacturer_part_id",
        "description": "description",
        "link": "link",
        "active": "active",
    },
}


def is_sourcing(change: StructureChange) -> bool:
    return change.action.startswith(PREFIXES)


def _kind(change: StructureChange) -> str:
    return change.action.rsplit("_", 1)[0]


async def _matches(
    ops: ProtectedOperations,
    budget: OperationBudget,
    endpoint: Endpoint,
    params: dict[str, QueryValue],
) -> list[JsonValue]:
    """Every record matching an exact-style filter; refuses a partial answer."""
    payload = _object(
        await ops.get_json(endpoint, {**params, "limit": 100, "offset": 0}, budget=budget),
        "list",
    )
    results = payload.get("results")
    count = payload.get("count")
    if not isinstance(results, list) or type(count) is not int or count > len(results):
        raise UnexpectedResponseError("the duplicate check could not be completed")
    return results


async def dependents(
    ops: ProtectedOperations, budget: OperationBudget, change: ManufacturerPartDelete
) -> int:
    """Supplier parts that reference the manufacturer part (shown before deletion)."""
    payload = _object(
        await ops.get_json(
            Endpoint.SUPPLIER_PART_LIST,
            {"manufacturer_part": change.object_id, "limit": 1, "offset": 0},
            budget=budget,
        ),
        "list",
    )
    count = payload.get("count")
    if type(count) is not int or count < 0:
        raise UnexpectedResponseError("InvenTree returned an unexpected supplier part count")
    return count


#: Native filters limited to companies with this role (limit_choices_to); others get HTTP 400.
_ROLE_LIMITED: Final = {
    "manufacturer_parts": "is_manufacturer",
    "supplier_parts": "is_supplier",
    "purchase_orders": "is_supplier",
    "sales_orders": "is_customer",
    "return_orders": "is_customer",
    "customer_stock_items": "is_customer",
}


async def company_dependencies(
    ops: ProtectedOperations,
    budget: OperationBudget,
    company_id: int,
    roles: dict[str, Scalar],
) -> dict[str, int | None]:
    """What deleting the company would delete or unlink (shown before deletion). A count
    whose native filter rejects a company without that role is unavailable (None)."""
    applicable = {
        name: spec
        for name, spec in COMPANY_DEPENDENCY_FILTERS.items()
        if name not in _ROLE_LIMITED or roles.get(_ROLE_LIMITED[name]) is True
    }
    counts = await count_dependencies(ops, budget, applicable, company_id)
    return {name: counts.get(name) for name in COMPANY_DEPENDENCIES}


class Checks:
    """Association and identifier checks with a per-plan cache of looked-up objects."""

    def __init__(self, ops: ProtectedOperations, budget: OperationBudget) -> None:
        self.ops = ops
        self.budget = budget
        self.parts: set[int] = set()
        self.roles: dict[int, tuple[bool, bool]] = {}
        self.manufacturer_parts: dict[int, int] = {}
        self.supplier_parts: set[int] = set()
        self.currencies: list[str] | None = None
        self.price_break_quantities: set[tuple[int, Decimal]] = set()

    async def supplier_part(self, supplier_part_id: int) -> None:
        if supplier_part_id not in self.supplier_parts:
            await get_supplier_part(self.ops, self.budget, supplier_part_id=supplier_part_id)
            self.supplier_parts.add(supplier_part_id)

    async def currency(self, code: str) -> None:
        # InvenTree 1.7.4 builds Money(price, currency) before validating the currency choice,
        # so an unknown code would fail with HTTP 500: refuse it against the live setting.
        if self.currencies is None:
            self.currencies = await supported_currencies(self.ops, self.budget)
        if code not in self.currencies:
            raise InvalidInputError(SourcingRefusal.CURRENCY.value)

    async def unique_quantity(
        self, supplier_part_id: int, quantity: str, exclude: int | None
    ) -> None:
        """One price break per supplier part and quantity (native unique_together), compared
        as decimals against the current price breaks and the plan's earlier steps."""
        key = (supplier_part_id, Decimal(quantity))
        if key in self.price_break_quantities:
            raise InvalidInputError(SourcingRefusal.DUPLICATE_PRICE_BREAK.value)
        params: dict[str, QueryValue] = {"part": supplier_part_id}
        for item in await _matches(self.ops, self.budget, Endpoint.SOURCING_PRICE_BREAKS, params):
            other = parse_supplier_price_break(item)
            if other.supplier_part_id != supplier_part_id:
                raise UnexpectedResponseError("InvenTree ignored the supplier part filter")
            if other.price_break_id != exclude and other.quantity == key[1]:
                raise InvalidInputError(SourcingRefusal.DUPLICATE_PRICE_BREAK.value)
        self.price_break_quantities.add(key)

    async def part(self, part_id: int) -> None:
        if part_id not in self.parts:
            await fetch_part(self.ops, self.budget, part_id)  # unknown part -> not found
            self.parts.add(part_id)

    async def company(self, company_id: int, *, manufacturer: bool) -> None:
        if company_id not in self.roles:
            found = await get_company(self.ops, self.budget, company_id=company_id)
            self.roles[company_id] = (found.is_manufacturer, found.is_supplier)
        is_manufacturer, is_supplier = self.roles[company_id]
        if not (is_manufacturer if manufacturer else is_supplier):
            reason = (
                SourcingRefusal.MANUFACTURER_ROLE if manufacturer else SourcingRefusal.SUPPLIER_ROLE
            )
            raise InvalidInputError(reason.value)

    async def manufacturer_part(self, manufacturer_part_id: int, part_id: int) -> None:
        if manufacturer_part_id not in self.manufacturer_parts:
            found = await get_manufacturer_part(
                self.ops, self.budget, manufacturer_part_id=manufacturer_part_id
            )
            self.manufacturer_parts[manufacturer_part_id] = found.part_id
        if self.manufacturer_parts[manufacturer_part_id] != part_id:
            raise InvalidInputError(SourcingRefusal.PART_ASSOCIATION.value)

    async def unique_company(self, name: str, exclude: int | None) -> None:
        for item in await _matches(self.ops, self.budget, Endpoint.COMPANY_LIST, {"search": name}):
            other = parse_company(item)
            if other.company_id != exclude and other.name.casefold() == name.casefold():
                raise InvalidInputError(SourcingRefusal.DUPLICATE_COMPANY.value)

    async def unique_mpn(self, manufacturer_id: int, mpn: str, exclude: int | None) -> None:
        params: dict[str, QueryValue] = {"manufacturer": manufacturer_id, "MPN": mpn}
        for item in await _matches(self.ops, self.budget, Endpoint.MANUFACTURER_PART_LIST, params):
            other = parse_manufacturer_part(item)
            if (
                other.manufacturer_part_id != exclude
                and other.manufacturer_id == manufacturer_id
                and (other.mpn or "").casefold() == mpn.casefold()
            ):
                raise InvalidInputError(SourcingRefusal.DUPLICATE_MPN.value)

    async def unique_sku(self, supplier_id: int, sku: str, exclude: int | None) -> None:
        params: dict[str, QueryValue] = {"supplier": supplier_id, "SKU": sku}
        for item in await _matches(self.ops, self.budget, Endpoint.SUPPLIER_PART_LIST, params):
            other = parse_supplier_part(item)
            if (
                other.supplier_part_id != exclude
                and other.supplier_id == supplier_id
                and other.sku.casefold() == sku.casefold()
            ):
                raise InvalidInputError(SourcingRefusal.DUPLICATE_SKU.value)


def _merged(before: dict[str, Scalar] | None, changes: dict[str, Scalar]) -> dict[str, Scalar]:
    return {**(before or {}), **changes}


def _int(value: Scalar) -> int:
    if type(value) is not int:
        raise UnexpectedResponseError("InvenTree returned an unexpected association")
    return value


def _text(value: Scalar) -> str:
    if type(value) is not str:
        raise UnexpectedResponseError("InvenTree returned an unexpected identifier")
    return value


async def validate(
    ops: ProtectedOperations,
    budget: OperationBudget,
    change: StructureChange,
    before: dict[str, Scalar] | None,
    checks: Checks,
) -> None:
    """Refuse a change whose associations or identifiers are invalid. ``checks`` is shared by
    the whole plan, so each part, company and manufacturer part is looked up once."""
    match change:
        case CompanyCreate():
            if not (
                change.fields.is_manufacturer
                or change.fields.is_supplier
                or change.fields.is_customer
            ):
                raise InvalidInputError(SourcingRefusal.CREATE_ROLE.value)
            await checks.unique_company(change.fields.name, None)
        case CompanyUpdate():
            changes = change.changes.model_dump(exclude_unset=True)
            merged = _merged(before, changes)
            if not any(
                merged.get(role) for role in ("is_manufacturer", "is_supplier", "is_customer")
            ):
                raise InvalidInputError(SourcingRefusal.UPDATE_ROLE.value)
            if "name" in changes:
                await checks.unique_company(_text(merged["name"]), change.object_id)
        case ManufacturerPartCreate():
            mp_new = change.fields
            await checks.part(mp_new.part)
            await checks.company(mp_new.manufacturer, manufacturer=True)
            await checks.unique_mpn(mp_new.manufacturer, mp_new.MPN, None)
        case ManufacturerPartUpdate():
            changes = change.changes.model_dump(exclude_unset=True)
            merged = _merged(before, changes)
            if "part" in changes:
                await checks.part(_int(merged["part"]))
            if "manufacturer" in changes:
                await checks.company(_int(merged["manufacturer"]), manufacturer=True)
            if {"manufacturer", "MPN"} & changes.keys():
                await checks.unique_mpn(
                    _int(merged["manufacturer"]), _text(merged["MPN"]), change.object_id
                )
        case SupplierPartCreate():
            sp_new = change.fields
            await checks.part(sp_new.part)
            await checks.company(sp_new.supplier, manufacturer=False)
            if sp_new.manufacturer_part is not None:
                await checks.manufacturer_part(sp_new.manufacturer_part, sp_new.part)
            await checks.unique_sku(sp_new.supplier, sp_new.SKU, None)
        case SupplierPartUpdate():
            changes = change.changes.model_dump(exclude_unset=True)
            merged = _merged(before, changes)
            if "part" in changes:
                await checks.part(_int(merged["part"]))
            if "supplier" in changes:
                await checks.company(_int(merged["supplier"]), manufacturer=False)
            mp = merged.get("manufacturer_part")
            if mp is not None and {"part", "manufacturer_part"} & changes.keys():
                await checks.manufacturer_part(_int(mp), _int(merged["part"]))
            if {"supplier", "SKU"} & changes.keys():
                await checks.unique_sku(
                    _int(merged["supplier"]), _text(merged["SKU"]), change.object_id
                )
        case SupplierPriceBreakCreate():
            pb_new = change.fields
            require_verifiable_price(pb_new.price)
            await checks.supplier_part(pb_new.part)
            await checks.currency(pb_new.price_currency)
            await checks.unique_quantity(pb_new.part, pb_new.quantity, None)
        case SupplierPriceBreakUpdate():
            pb_changes = change.changes
            if "price" in pb_changes.model_fields_set:
                require_verifiable_price(pb_changes.price)
            elif before is not None and before["price"] is None:
                raise InvalidInputError("supply a price when updating an unpriced supplier break")
            if "price_currency" in pb_changes.model_fields_set:
                await checks.currency(pb_changes.price_currency)
            if "quantity" in pb_changes.model_fields_set:
                await checks.unique_quantity(
                    _int((before or {}).get("part")), pb_changes.quantity, change.object_id
                )
        case _:
            return


def request_body(
    change: SupplierPriceBreakUpdate, before: dict[str, Scalar]
) -> SupplierPriceBreakPatch:
    """The PATCH body. A new price is sent with the stored currency unless the change sets
    one, so InvenTree never pairs the amount with a default currency."""
    changes = change.changes
    if "price" not in changes.model_fields_set or "price_currency" in changes.model_fields_set:
        return changes
    currency = before.get("price_currency")
    if type(currency) is not str or _CURRENCY.fullmatch(currency) is None:
        raise UnexpectedResponseError("InvenTree returned an invalid price break currency")
    return SupplierPriceBreakPatch(
        **changes.model_dump(exclude_unset=True), price_currency=currency
    )


async def verify(
    ops: ProtectedOperations,
    budget: OperationBudget,
    change: StructureChange,
    object_id: int | None,
    status: str,
) -> bool | None:
    """Read the object back. True if it matches what was sent (or is gone after a delete);
    None if the read-back was unavailable."""
    if object_id is None:
        return None
    kind = _kind(change)
    try:
        if status == "deleted":
            try:
                await _read(ops, budget, kind, object_id)
            except NotFoundError:
                return True
            return False
        found = await _read(ops, budget, kind, object_id)
    except InvenTreeMCPError:
        return None
    sent = getattr(change, "fields", None) or getattr(change, "changes", None)
    if sent is None:
        return None
    if isinstance(found, SupplierPriceBreak):
        return _price_break_matches(found, sent.model_dump(exclude_unset=True))
    values = found.model_dump()
    return all(
        values[FIELD_MAP[kind][key]] == value
        for key, value in sent.model_dump(exclude_unset=True).items()
    )


async def _read(
    ops: ProtectedOperations, budget: OperationBudget, kind: str, object_id: int
) -> BaseModel:
    if kind == "company":
        return await get_company(ops, budget, company_id=object_id)
    if kind == "manufacturer_part":
        return await get_manufacturer_part(ops, budget, manufacturer_part_id=object_id)
    if kind == "supplier_price_break":
        return await get_supplier_price_break(ops, budget, price_break_id=object_id)
    return await get_supplier_part(ops, budget, supplier_part_id=object_id)


def _price_break_matches(found: SupplierPriceBreak, sent: dict[str, Scalar]) -> bool:
    """Numeric fields are compared as decimals: InvenTree stores 6 price decimal places."""
    for key, value in sent.items():
        if key == "part":
            matched = found.supplier_part_id == value
        elif key == "quantity":
            matched = isinstance(value, str) and found.quantity == Decimal(value)
        elif key == "price":
            matched = (
                found.price is None
                if value is None
                else isinstance(value, str) and found.price == Decimal(value)
            )
        else:
            matched = found.currency == value
        if not matched:
            return False
    return True
