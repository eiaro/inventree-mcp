"""Part, stock, location and audit services.

Every function is one bounded operation through :class:`ProtectedOperations`: a permit per
attempt, a shared budget, no parallel fetching and no caching. Request counts, excluding the
compatibility probe:

* ``search_parts``: 1, plus 1 when ``category_id`` is given (existence check);
* ``get_part`` and ``get_part_requirements``: 1 request each;
* ``get_part_parameters``: 1 (part) + parameter pages (1 page for up to 250), plus 2 for
  the category assignments when the part has a category;
* ``get_part_stock``: 1 (part) + 1 window;
* ``list_stock_locations``: 1 window;
* ``list_template_assignments``: assignment pages (1 page for up to 1000);
* ``get_selection_list``: 1.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Final

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint, QueryValue
from inventree_mcp.errors import InvalidInputError, UnexpectedResponseError
from inventree_mcp.inventory import service as category_service
from inventree_mcp.inventory.decimals import parse_decimal
from inventree_mcp.inventory.models import CategoryRef, Retrieval
from inventree_mcp.inventory.part_models import (
    STOCK_DEFINITIONS,
    ExpectedParameter,
    ParameterInstance,
    ParameterInstancesResult,
    Part,
    PartDetail,
    PartFlags,
    PartParameter,
    PartParametersResult,
    PartRequirements,
    PartSearchResult,
    PartStockResult,
    PartVariants,
    SelectionEntry,
    SelectionList,
    StockLocationListResult,
    StockSummary,
    TemplateAssignment,
    TemplateAssignmentsBatch,
    TemplateAssignmentsResult,
    VariantPart,
)
from inventree_mcp.inventory.service import _fetch_category, _template
from inventree_mcp.inventory.stock import stock_item, stock_location
from inventree_mcp.inventory.upstream import (
    UpstreamTemplate,
    _object,
    _required_id,
    _required_text,
    parse_assignment,
    parse_template,
)
from inventree_mcp.inventory.upstream_parts import (
    UpstreamPart,
    parse_location,
    parse_parameter,
    parse_part,
    parse_selection_list,
    parse_stock_item,
)
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.pagination import CONSISTENCY_REASONS, PaginationLimits

__all__ = [
    "ParameterFilter",
    "fetch_part",
    "get_part",
    "get_part_parameters",
    "get_part_requirements",
    "get_part_stock",
    "get_selection_list",
    "list_parameter_instances",
    "list_stock_locations",
    "list_template_assignments",
    "list_template_assignments_batch",
    "search_parts",
]

#: Unique ordering of parts: name, then the (unique) id (PartList.ordering_fields).
PART_ORDERING: Final = "name,id"
#: Parameters are unique per (model, template): ordering by template is unique for one part.
PARAMETER_ORDERING: Final = "template"
LOCATION_ORDERING: Final = "tree_id,lft"
PARAMETER_LIMITS: Final = PaginationLimits(page_size=250, max_pages=4, max_items=1000)
#: The whole assignment collection is scanned in large pages (the endpoint cannot filter by
#: template and supports no ordering); one page covering everything is a consistent query.
ASSIGNMENT_SCAN_LIMITS: Final = PaginationLimits(page_size=1000, max_pages=3, max_items=3000)
#: Tool operator name -> InvenTree suffix (filter_parametric_data, 1.7.4).
PARAMETER_OPERATORS: Final = {
    "equals": "",
    "not_equals": "_ne",
    "gt": "_gt",
    "gte": "_gte",
    "lt": "_lt",
    "lte": "_lte",
    "contains": "_icontains",
}

type ParameterFilter = tuple[int, str, str]  # (template id, operator, value)


def _category_ref(part: UpstreamPart) -> CategoryRef | None:
    if part.category_id is None or part.category_path is None:
        return None
    return CategoryRef(
        category_id=part.category_id,
        name=part.category_path[-1].name,
        category_path=tuple(e.name for e in part.category_path),
    )


def _part(p: UpstreamPart) -> Part:
    return Part(
        part_id=p.part_id,
        name=p.name,
        full_name=p.full_name,
        description=p.description,
        ipn=p.ipn,
        revision=p.revision,
        category=_category_ref(p),
        units=p.units,
        flags=PartFlags(**p.flags),
        total_in_stock=p.stock["total_in_stock"],
        unallocated_stock=p.stock["unallocated_stock"],
    )


async def fetch_part(
    ops: ProtectedOperations, budget: OperationBudget, part_id: int
) -> UpstreamPart:
    payload = await ops.get_json(
        Endpoint.PART_DETAIL, {"path_detail": True}, budget=budget, object_id=part_id
    )
    part = parse_part(payload)
    if part.part_id != part_id:
        raise UnexpectedResponseError("InvenTree returned a different part than requested")
    return part


# ------------------------------------------------------------------------------ parts


async def search_parts(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    search: str | None,
    ipn: str | None,
    category_id: int | None,
    include_subcategories: bool,
    active: bool | None,
    parameter_filters: tuple[ParameterFilter, ...],
    limit: int,
    offset: int,
) -> PartSearchResult:
    params: dict[str, QueryValue] = {"path_detail": True}
    if search is not None:
        params["search"] = search
    if ipn is not None:
        params["IPN"] = ipn
    if category_id is not None:
        await _fetch_category(ops, budget, category_id)  # unknown category -> not found
        params["category"] = category_id
        params["cascade"] = include_subcategories
    if active is not None:
        params["active"] = active
    applied: list[str] = []
    for template_id, operator, value in parameter_filters:
        name = f"parameter_{template_id}{PARAMETER_OPERATORS[operator]}"
        if name in params:
            raise ValueError("duplicate parameter filter")  # rejected earlier by the tool
        params[name] = value
        applied.append(f"{name}={value}")
    paged = await ops.get_paginated(
        Endpoint.PART_LIST,
        params,
        budget=budget,
        ordering=PART_ORDERING,
        limits=PaginationLimits(page_size=limit, max_pages=1, max_items=limit),
        requested_limit=limit,
        start_offset=offset,
    )
    parts = [parse_part(item) for item in paged.items]
    for p in parts:
        if active is not None and p.flags["active"] is not active:
            raise UnexpectedResponseError("InvenTree ignored the active filter")
        if ipn is not None and (p.ipn or "").casefold() != ipn.casefold():
            raise UnexpectedResponseError("InvenTree ignored the IPN filter")
        if category_id is not None:
            ids = [e.category_id for e in p.category_path or ()]
            if (include_subcategories and category_id not in ids) or (
                not include_subcategories and p.category_id != category_id
            ):
                raise UnexpectedResponseError("InvenTree ignored the category filter")
    summaries = []
    for part in parts:
        summary = _part(part)
        if part.flags["is_template"]:
            availability = None
            if budget.remaining_requests():
                requirements = await get_part_requirements(ops, budget, part_id=part.part_id)
                availability = requirements.unallocated_stock
            summary = summary.model_copy(update={"unallocated_stock": availability})
        summaries.append(summary)
    return PartSearchResult(
        search=search,
        ipn=ipn,
        category_id=category_id,
        include_subcategories=include_subcategories,
        active=active,
        parameter_filters=tuple(applied),
        parts=tuple(summaries),
        retrieval=Retrieval.from_paged(paged, offset),
    )


async def variant_ancestors(
    ops: ProtectedOperations,
    budget: OperationBudget,
    part: UpstreamPart,
) -> tuple[int, ...]:
    seen = {part.part_id}
    ancestors: list[int] = []
    parent = part.variant_of
    while parent is not None:
        if parent in seen:
            raise UnexpectedResponseError("InvenTree returned a cyclic variant hierarchy")
        seen.add(parent)
        ancestors.append(parent)
        parent = (await fetch_part(ops, budget, parent)).variant_of
    return tuple(ancestors)


async def list_part_variants(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    template_id: int | None,
    include_descendants: bool,
    limit: int,
    offset: int,
) -> PartVariants:
    params: dict[str, QueryValue] = {"is_template": True, "path_detail": True}
    if template_id is not None:
        await fetch_part(ops, budget, template_id)
        filter_name = "ancestor" if include_descendants else "variant_of"
        params = {filter_name: template_id, "path_detail": True}
    page = await ops.get_paginated(
        Endpoint.PART_LIST,
        params,
        budget=budget,
        ordering=PART_ORDERING,
        limits=PaginationLimits(page_size=limit, max_pages=1, max_items=limit),
        requested_limit=limit,
        start_offset=offset,
    )
    parts = []
    for row in page.items:
        part = parse_part(row)
        if template_id is None:
            if not part.flags["is_template"]:
                raise UnexpectedResponseError("InvenTree ignored the template filter")
        elif not include_descendants and part.variant_of != template_id:
            raise UnexpectedResponseError("InvenTree ignored the direct variant filter")
        elif include_descendants and (part.part_id == template_id or part.variant_of is None):
            raise UnexpectedResponseError("InvenTree returned an invalid variant descendant")
        parts.append(
            VariantPart(
                part_id=part.part_id,
                name=part.name,
                ipn=part.ipn,
                variant_of=part.variant_of,
                is_template=part.flags["is_template"],
                active=part.flags["active"],
                assembly=part.flags["assembly"],
            )
        )
    return PartVariants(parts=tuple(parts), retrieval=Retrieval.from_paged(page, offset))


async def get_part_requirements(
    ops: ProtectedOperations, budget: OperationBudget, *, part_id: int
) -> PartRequirements:
    row = _object(
        await ops.get_json(Endpoint.PART_REQUIREMENTS, budget=budget, object_id=part_id),
        "part requirements",
    )
    quantities = {
        field: parse_decimal(row.get(field), "part requirements quantity")
        for field in PartRequirements.model_fields
        if field not in {"part_id", "complete"}
    }
    return PartRequirements.model_validate(
        {
            **quantities,
            "part_id": part_id,
            "complete": all(value is not None for value in quantities.values()),
        }
    )


async def get_part(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    part_id: int,
) -> PartDetail:
    p = await fetch_part(ops, budget, part_id)
    s = p.stock
    unallocated = s["unallocated_stock"]
    allocated_build = s["allocated_to_build_orders"]
    allocated_sales = s["allocated_to_sales_orders"]
    definitions: tuple[str, ...] = STOCK_DEFINITIONS
    if p.flags["is_template"]:
        requirements = await get_part_requirements(ops, budget, part_id=part_id)
        unallocated = requirements.unallocated_stock
        allocated_build = requirements.allocated_to_build_orders
        allocated_sales = requirements.allocated_to_sales_orders
        definitions = (
            *definitions[:4],
            "allocated_to_build_orders / allocated_to_sales_orders: native requirements "
            "allocations for this template and all descendants. Sales allocations are pending.",
            "unallocated_stock: native availability from part requirements. "
            "May include damaged, expired and external stock.",
            definitions[-1],
        )
    return PartDetail(
        **_part(p).model_dump(exclude={"flags", "category", "unallocated_stock"}),
        unallocated_stock=unallocated,
        flags=PartFlags(**p.flags),
        category=_category_ref(p),
        keywords=p.keywords,
        variant_of=p.variant_of,
        minimum_stock=p.minimum_stock,
        stock_item_count=p.stock_item_count,
        stock=StockSummary(
            in_stock=s["in_stock"],
            variant_stock=s["variant_stock"],
            total_in_stock=s["total_in_stock"],
            external_stock=s["external_stock"],
            allocated_to_build_orders=allocated_build,
            allocated_to_sales_orders=allocated_sales,
            unallocated_stock=unallocated,
            on_order=s["ordering"],
            in_production=s["building"],
            definitions=definitions,
        ),
    )


# ------------------------------------------------------------------------- parameters


async def get_part_parameters(
    ops: ProtectedOperations, budget: OperationBudget, *, part_id: int
) -> PartParametersResult:
    part = await fetch_part(ops, budget, part_id)
    paged = await ops.get_paginated(
        Endpoint.PARAMETER_LIST,
        {"model_type": "part.part", "model_id": part_id},
        budget=budget,
        ordering=PARAMETER_ORDERING,
        limits=PARAMETER_LIMITS,
    )
    upstream = [parse_parameter(item, part_id=part_id) for item in paged.items]
    parameter_retrieval = Retrieval.from_paged(paged, 0)

    assignments = None
    if part.category_id is not None:
        assignments = await category_service.get_category_parameters(
            ops, budget, category_id=part.category_id, include_inherited=True
        )
    assignments_complete = assignments is None or assignments.retrieval.complete
    effective = (
        {}
        if assignments is None
        else {a.template.template_id: a for a in assignments.assignments if a.effective}
    )
    present = {p.template.template_id for p in upstream}

    def from_category(template_id: int) -> bool | None:
        return (template_id in effective) if assignments_complete else None

    parameters = tuple(
        PartParameter(
            parameter_id=p.parameter_id,
            template=_template(p.template),
            stored_value=p.data,
            is_empty=p.data == "",
            numeric_value=p.data_numeric,
            note=p.note,
            from_category_configuration=from_category(p.template.template_id),
        )
        for p in upstream
    )
    comparison_complete = parameter_retrieval.complete and assignments_complete
    absent = None
    if comparison_complete:
        absent = tuple(
            ExpectedParameter(
                template=a.template,
                source_category=a.source_category,
                default_value=a.default_value,
                copied_on_part_creation=bool(a.applied_on_part_creation),
            )
            for template_id, a in sorted(effective.items(), key=lambda kv: kv[1].template.name)
            if template_id not in present
        )
    return PartParametersResult(
        part_id=part_id,
        category=_category_ref(part),
        parameters=parameters,
        comparison_complete=comparison_complete,
        absent_expected_parameters=absent,
        empty_parameter_ids=tuple(p.parameter_id for p in upstream if p.data == ""),
        parameters_not_from_category=(
            tuple(p.parameter_id for p in upstream if p.template.template_id not in effective)
            if assignments_complete
            else None
        ),
        parameter_retrieval=parameter_retrieval,
        category_assignment_retrieval=None if assignments is None else assignments.retrieval,
    )


# ------------------------------------------------------------------------------ stock


async def get_part_stock(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    part_id: int,
    include_variants: bool,
    in_stock_only: bool,
    limit: int,
    offset: int,
) -> PartStockResult:
    """Stock items of a part. ``include_variants`` is always sent explicitly: upstream it
    defaults to TRUE (StockFilter.filter_part), which would silently mix in variant stock."""
    await fetch_part(ops, budget, part_id)  # unknown part -> not found
    params: dict[str, QueryValue] = {
        "part": part_id,
        "include_variants": include_variants,
        "path_detail": True,
    }
    if in_stock_only:
        params["in_stock"] = True
    paged = await ops.get_paginated(
        Endpoint.STOCK_LIST,
        params,
        budget=budget,
        ordering=None,  # the stock list has no unique ordering field
        limits=PaginationLimits(page_size=limit, max_pages=1, max_items=limit),
        requested_limit=limit,
        start_offset=offset,
    )
    items = [parse_stock_item(item) for item in paged.items]
    if not include_variants and any(i.part_id != part_id for i in items):
        raise UnexpectedResponseError("InvenTree returned stock of other parts")
    if in_stock_only and any(not i.in_stock for i in items):
        raise UnexpectedResponseError("InvenTree ignored the in-stock filter")
    total = (
        sum((i.quantity for i in items), Decimal(0))
        if paged.complete and not CONSISTENCY_REASONS.intersection(paged.incomplete_reasons)
        else None
    )
    return PartStockResult(
        part_id=part_id,
        include_variants=include_variants,
        in_stock_only=in_stock_only,
        items=tuple(stock_item(item) for item in items),
        quantity_total_of_items=total,
        retrieval=Retrieval.from_paged(paged, offset),
    )


async def list_stock_locations(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    parent_id: int | None,
    include_descendants: bool,
    search: str | None,
    limit: int,
    offset: int,
) -> StockLocationListResult:
    """Same scope semantics as categories (StockLocationFilter, 1.7.4)."""
    params: dict[str, QueryValue] = {"cascade": include_descendants, "path_detail": True}
    if parent_id is not None:
        params["parent"] = parent_id
    if search is not None:
        params["search"] = search
    paged = await ops.get_paginated(
        Endpoint.LOCATION_LIST,
        params,
        budget=budget,
        ordering=LOCATION_ORDERING,
        limits=PaginationLimits(page_size=limit, max_pages=1, max_items=limit),
        requested_limit=limit,
        start_offset=offset,
    )
    locations = [parse_location(item) for item in paged.items]
    for loc in locations:
        ancestors = [e.category_id for e in loc.path[:-1]]
        if parent_id is None and not include_descendants and loc.parent_id is not None:
            raise UnexpectedResponseError("InvenTree returned locations that are not top-level")
        if parent_id is not None and not include_descendants and loc.parent_id != parent_id:
            raise UnexpectedResponseError("InvenTree returned locations that are not children")
        if parent_id is not None and parent_id not in ancestors:
            raise UnexpectedResponseError("InvenTree returned locations outside the parent")
    if parent_id is None:
        scope = "all" if include_descendants else "top_level"
    else:
        scope = "descendants" if include_descendants else "children"
    return StockLocationListResult(
        scope=scope,  # type: ignore[arg-type]
        parent_id=parent_id,
        search=search,
        locations=tuple(stock_location(location) for location in locations),
        retrieval=Retrieval.from_paged(paged, offset),
    )


# ------------------------------------------------------------------------------ audit


async def list_template_assignments(
    ops: ProtectedOperations, budget: OperationBudget, *, template_id: int
) -> TemplateAssignmentsResult:
    batch = await list_template_assignments_batch(ops, budget, template_ids=[template_id])
    return batch.templates[0]


async def list_template_assignments_batch(
    ops: ProtectedOperations, budget: OperationBudget, *, template_ids: list[int]
) -> TemplateAssignmentsBatch:
    if len(set(template_ids)) != len(template_ids):
        raise InvalidInputError("each template may appear only once")
    matches: dict[int, list[TemplateAssignment]] = {key: [] for key in template_ids}
    templates: dict[int, UpstreamTemplate] = {}
    paged = await ops.get_paginated(
        Endpoint.CATEGORY_PARAMETER_LIST,
        {},
        budget=budget,
        ordering=None,
        limits=ASSIGNMENT_SCAN_LIMITS,
    )
    for item in paged.items:
        assignment = parse_assignment(item)
        template_id = assignment.template.template_id
        if template_id not in matches:
            continue
        detail = _object(item.get("category_detail"), "assignment category")
        if detail.get("pk") != assignment.category_id:
            raise UnexpectedResponseError("InvenTree returned an inconsistent assignment")
        templates[template_id] = assignment.template
        matches[template_id].append(
            TemplateAssignment(
                assignment_id=assignment.assignment_id,
                category_id=assignment.category_id,
                category_name=_required_text(detail, "name", "category name", 200),
                category_pathstring=_required_text(detail, "pathstring", "category path", 300),
                default_value=assignment.default_value,
            )
        )
    retrieval = Retrieval.from_paged(paged, 0)
    results = []
    for template_id in template_ids:
        template = templates.get(template_id)
        if template is None:
            payload = await ops.get_json(
                Endpoint.PARAMETER_TEMPLATE_DETAIL, budget=budget, object_id=template_id
            )
            template = parse_template(payload)
            if template.template_id != template_id:
                raise UnexpectedResponseError("InvenTree returned a different parameter template")
        assignments = matches[template_id]
        results.append(
            TemplateAssignmentsResult(
                template_id=template_id,
                template=_template(template),
                direct_assignments=tuple(
                    sorted(assignments, key=lambda m: m.category_pathstring.casefold())
                ),
                assigned_anywhere=True if assignments else False if retrieval.complete else None,
                retrieval=retrieval,
            )
        )
    return TemplateAssignmentsBatch(templates=results)


async def get_selection_list(
    ops: ProtectedOperations, budget: OperationBudget, *, selection_list_id: int
) -> SelectionList:
    payload = await ops.get_json(
        Endpoint.SELECTION_LIST_DETAIL, budget=budget, object_id=selection_list_id
    )
    parsed = parse_selection_list(payload)
    if parsed.selection_list_id != selection_list_id:
        raise UnexpectedResponseError("InvenTree returned a different selection list")
    return SelectionList(
        selection_list_id=parsed.selection_list_id,
        name=parsed.name,
        description=parsed.description,
        active=parsed.active,
        locked=parsed.locked,
        entry_count=parsed.entry_count,
        entries=tuple(
            SelectionEntry(
                entry_id=e.entry_id,
                value=e.value,
                label=e.label,
                description=e.description,
                active=e.active,
            )
            for e in parsed.entries
        ),
        complete=len(parsed.entries) == parsed.entry_count,
    )


async def list_parameter_instances(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    template_id: int | None,
    part_id: int | None,
    category_id: int | None,
    include_descendants: bool,
    limit: int,
    offset: int,
) -> ParameterInstancesResult:
    if template_id is None and part_id is None and category_id is None:
        raise InvalidInputError("specify a template, part or category")
    if include_descendants and category_id is None:
        raise InvalidInputError("include_descendants requires a category")
    params: dict[str, QueryValue] = {}
    part_ids: set[int] | None = None
    if category_id is not None:
        await _fetch_category(ops, budget, category_id)
        if part_id is not None:
            part = await fetch_part(ops, budget, part_id)
            part_ids = set()
            if part.category_id == category_id or (
                include_descendants
                and part.category_path is not None
                and any(entry.category_id == category_id for entry in part.category_path)
            ):
                part_ids.add(part_id)
        else:
            parts = await ops.get_paginated(
                Endpoint.PART_LIST,
                {"category": category_id, "cascade": include_descendants},
                budget=budget,
                ordering=PART_ORDERING,
            )
            if not parts.complete:
                raise UnexpectedResponseError(
                    "category part membership could not be read completely"
                )
            part_ids = {_required_id(row, "pk", "part identifier") for row in parts.items}
    if category_id is not None or part_id is not None:
        params["model_type"] = "part.part"
    if part_id is not None:
        params["model_id"] = part_id
    if template_id is not None:
        params["template"] = template_id
    # The generic ParameterList has no unique ordering across models. Keep an upstream
    # window and expose its completeness exactly, including when category membership is local.
    paged = await ops.get_paginated(
        Endpoint.PARAMETER_LIST,
        params,
        budget=budget,
        ordering=PARAMETER_ORDERING if part_id is not None else None,
        requested_limit=limit,
        start_offset=offset,
    )
    instances = []
    for row in paged.items:
        model = _required_text(row, "model_type", "parameter model type", 100)
        identifier = _required_id(row, "model_id", "parameter target")
        template = _required_id(row, "template", "parameter template")
        if (
            (template_id is not None and template != template_id)
            or ("model_type" in params and model != "part.part")
            or (part_id is not None and identifier != part_id)
        ):
            raise UnexpectedResponseError("InvenTree returned a parameter outside the query")
        if part_ids is not None and identifier not in part_ids:
            continue
        data = row.get("data")
        if not isinstance(data, str) or len(data) > 500:
            raise UnexpectedResponseError("InvenTree returned an invalid parameter value")
        numeric = parse_decimal(row.get("data_numeric"), "parameter numeric value")
        instances.append(
            ParameterInstance(
                parameter_id=_required_id(row, "pk", "parameter identifier"),
                model_type=model,
                model_id=identifier,
                part_id=identifier if model == "part.part" else None,
                template_id=template,
                value=data,
                numeric_value=numeric,
            )
        )
    return ParameterInstancesResult(
        instances=instances,
        retrieval=Retrieval.from_paged(paged, offset),
        has_matching_instances=True if instances else False if paged.complete else None,
    )
