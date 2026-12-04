"""Bounded, read-only dependency reports for sourcing records."""

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint, QueryValue
from inventree_mcp.errors import (
    ErrorCategory,
    InvalidInputError,
    InvenTreeMCPError,
    UnexpectedResponseError,
)
from inventree_mcp.inventory.models import Retrieval
from inventree_mcp.inventory.upstream import _identifier, _object, _required_id
from inventree_mcp.operations import ProtectedOperations

SourcingKind = Literal["company", "manufacturer_part", "supplier_part"]
Relationship = Literal[
    "manufacturer_parts",
    "supplier_parts",
    "purchase_orders",
    "purchase_lines",
    "stock_items",
    "price_breaks",
    "attachments",
    "contacts",
    "addresses",
    "notes",
    "parameters",
]


class DependencyResult(BaseModel):
    state: Literal["present", "absent", "partial", "inaccessible", "unknown"]
    count: int | None = None
    ids: list[int] = Field(default_factory=list)
    retrieval: Retrieval | None = None
    reason: str | None = None


class SourcingDependencies(BaseModel):
    kind: SourcingKind
    object_id: int
    references: dict[str, int]
    relationships: dict[Relationship, DependencyResult]
    unqueried: dict[str, str]


@dataclass(frozen=True)
class Link:
    endpoint: Endpoint
    key: str
    response_key: str | None = None


TARGETS = {
    "company": (Endpoint.COMPANY_DETAIL, "company", ()),
    "manufacturer_part": (
        Endpoint.MANUFACTURER_PART_DETAIL,
        "manufacturerpart",
        ("part", "manufacturer"),
    ),
    "supplier_part": (
        Endpoint.SUPPLIER_PART_DETAIL,
        "supplierpart",
        ("part", "supplier", "manufacturer_part"),
    ),
}
LINKS: dict[SourcingKind, dict[Relationship, Link]] = {
    "company": {
        "manufacturer_parts": Link(Endpoint.MANUFACTURER_PART_LIST, "manufacturer", "manufacturer"),
        "supplier_parts": Link(Endpoint.SUPPLIER_PART_LIST, "supplier", "supplier"),
        "purchase_orders": Link(Endpoint.PURCHASE_ORDER_LIST, "supplier", "supplier"),
        "stock_items": Link(Endpoint.STOCK_LIST, "company"),
        "price_breaks": Link(Endpoint.SOURCING_PRICE_BREAKS, "supplier"),
        "contacts": Link(Endpoint.SOURCING_CONTACTS, "company", "company"),
        "addresses": Link(Endpoint.SOURCING_ADDRESSES, "company", "company"),
    },
    "manufacturer_part": {
        "supplier_parts": Link(
            Endpoint.SUPPLIER_PART_LIST, "manufacturer_part", "manufacturer_part"
        ),
        "stock_items": Link(Endpoint.STOCK_LIST, "manufacturer_part"),
    },
    "supplier_part": {
        "purchase_orders": Link(Endpoint.PURCHASE_ORDER_LIST, "supplier_part"),
        "purchase_lines": Link(Endpoint.PURCHASE_LINE_LIST, "part", "part"),
        "stock_items": Link(Endpoint.STOCK_LIST, "supplier_part", "supplier_part"),
        "price_breaks": Link(Endpoint.SOURCING_PRICE_BREAKS, "part", "part"),
    },
}
COUNT_KEYS: dict[Relationship, str] = {
    "attachments": "attachment_count",
    "notes": "note_count",
    "parameters": "parameter_count",
}
UNQUERIED = {
    "company": {
        "purchase_lines": "Inspect supplier order lines and individual supplier part reports.",
        "manufacturer_side_purchasing": "Follow manufacturer parts to their linked supplier parts.",
        "receiving_company_and_customer_links": (
            "Receiving-company, customer and return-order links require separate checks."
        ),
    },
    "manufacturer_part": {
        "purchase_orders_and_lines": "Inspect reports for the linked supplier parts.",
        "price_breaks": "Inspect reports for the linked supplier parts.",
    },
    "supplier_part": {},
}


def _failed(error: InvenTreeMCPError) -> DependencyResult:
    if error.category in (ErrorCategory.AUTHENTICATION, ErrorCategory.PERMISSION):
        return DependencyResult(state="inaccessible", reason=error.category)
    return DependencyResult(state="unknown", reason=error.category)


async def _collection(
    ops: ProtectedOperations,
    budget: OperationBudget,
    link: Link,
    params: dict[str, QueryValue],
    *,
    model: str,
    object_id: int,
    limit: int,
    offset: int,
) -> DependencyResult:
    try:
        page = await ops.get_paginated(
            link.endpoint,
            params,
            budget=budget,
            requested_limit=limit,
            start_offset=offset,
            ordering="reference" if link.endpoint is Endpoint.PURCHASE_ORDER_LIST else None,
        )
        if link.response_key is not None and any(
            _required_id(row, link.response_key, "dependency link") != object_id
            for row in page.items
        ):
            raise UnexpectedResponseError("InvenTree returned a dependency outside the query")
        if link.endpoint is Endpoint.SOURCING_ATTACHMENTS and any(
            row.get("model_type") != model for row in page.items
        ):
            raise UnexpectedResponseError("InvenTree returned an attachment for another model")
    except InvenTreeMCPError as error:
        return _failed(error)
    return DependencyResult(
        state=("present" if page.items else "absent") if page.complete else "partial",
        count=page.total_reported,
        ids=[_required_id(row, "pk", "dependency identifier") for row in page.items],
        retrieval=Retrieval.from_paged(page, offset),
    )


async def get_sourcing_dependencies(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    kind: SourcingKind,
    object_id: int,
    relationship: Relationship | None,
    limit: int,
    offset: int,
) -> SourcingDependencies:
    links = LINKS[kind]
    if relationship is not None and relationship not in links and relationship not in COUNT_KEYS:
        raise InvalidInputError("the relationship is unavailable for this sourcing record type")
    if offset and (relationship is None or relationship in ("notes", "parameters")):
        raise InvalidInputError("an offset requires one paginated relationship")
    endpoint, model, reference_fields = TARGETS[kind]
    target = _object(
        await ops.get_json(endpoint, budget=budget, object_id=object_id), "sourcing record"
    )
    if _required_id(target, "pk", "sourcing record identifier") != object_id:
        raise UnexpectedResponseError("InvenTree returned a different sourcing record")
    references = {
        key: value
        for key in reference_fields
        if (value := _identifier(target.get(key), "sourcing reference", nullable=True)) is not None
    }
    groups: dict[Relationship, DependencyResult] = {}
    for name, link in links.items():
        if relationship is not None and name != relationship:
            continue
        groups[name] = await _collection(
            ops,
            budget,
            link,
            {link.key: object_id},
            model=model,
            object_id=object_id,
            limit=limit,
            offset=offset,
        )

    if relationship is None or relationship in COUNT_KEYS:
        await _instance_counts(ops, budget, groups, relationship, model, object_id)
    if relationship in (None, "attachments"):
        count = groups["attachments"].count
        if count != 0:
            files = await _collection(
                ops,
                budget,
                Link(Endpoint.SOURCING_ATTACHMENTS, "model_id", "model_id"),
                {"model_type": model, "model_id": object_id},
                model=model,
                object_id=object_id,
                limit=limit,
                offset=offset,
            )
            if count is not None:
                if files.count is not None and files.count != count:
                    files.state = "partial"
                    files.reason = "attachment_count_mismatch"
                files.count = count
            elif files.state == "absent":
                # The attachment list may silently filter inaccessible parent model types.
                files.state = "unknown"
                files.count = None
                files.reason = "attachment_count_unconfirmed"
            groups["attachments"] = files
    return SourcingDependencies(
        kind=kind,
        object_id=object_id,
        references=references,
        relationships=groups,
        unqueried=UNQUERIED[kind],
    )


async def _instance_counts(
    ops: ProtectedOperations,
    budget: OperationBudget,
    groups: dict[Relationship, DependencyResult],
    relationship: Relationship | None,
    model: str,
    object_id: int,
) -> None:
    try:
        info = _object(
            await ops.get_json(
                Endpoint.SOURCING_INSTANCE_INFO,
                {"model_type": f"company.{model}", "model_id": object_id},
                budget=budget,
            ),
            "sourcing dependency counts",
        )
    except InvenTreeMCPError as error:
        for group in COUNT_KEYS:
            if relationship in (None, group):
                groups[group] = _failed(error)
        return
    for group, key in COUNT_KEYS.items():
        if relationship not in (None, group):
            continue
        count = info.get(key)
        if type(count) is not int or count < 0:
            groups[group] = DependencyResult(state="unknown", reason="unexpected_response")
        elif group == "notes" and count == 0:
            groups[group] = DependencyResult(state="unknown", reason="notes_visibility_unconfirmed")
        else:
            groups[group] = DependencyResult(state="present" if count else "absent", count=count)
