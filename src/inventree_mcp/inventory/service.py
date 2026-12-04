"""Category and parameter discovery services.

Each function performs one bounded operation through :class:`ProtectedOperations`. The
account gate runs for every request, and all requests share the caller's budget. There is no
parallel fetching and no caching. Request counts per call:

* ``list_categories``: 1 page, plus 1 detail request when ``parent_id`` is given;
* ``get_category``: 2 (detail, plus a direct-children count);
* ``get_category_parameters``: 1 (detail) + 1 page (up to 4 pages for very large sets);
* ``list_parameter_templates``: 1 page.

Plus one compatibility probe if its cached result has expired.
"""

from __future__ import annotations

from typing import Final

from pydantic import ValidationError

from inventree_mcp.budget import OperationBudget
from inventree_mcp.client import Endpoint, QueryValue
from inventree_mcp.errors import UnexpectedResponseError
from inventree_mcp.inventory.models import (
    Category,
    CategoryDetail,
    CategoryListResult,
    CategoryParameterAssignment,
    CategoryParametersResult,
    CategoryRef,
    ParameterTemplate,
    ParameterTemplateListResult,
    Retrieval,
    SelectionListsResult,
    SelectionListSummary,
)
from inventree_mcp.inventory.upstream import (
    UpstreamAssignment,
    UpstreamCategory,
    UpstreamTemplate,
    parse_assignment,
    parse_category,
    parse_template,
)
from inventree_mcp.operations import ProtectedOperations
from inventree_mcp.pagination import PaginationLimits, parse_page

__all__ = [
    "get_category",
    "get_category_parameters",
    "list_categories",
    "list_parameter_templates",
    "list_selection_lists",
]

#: Unique ordering of the category list: MPTT (tree_id, lft) is unique per category
#: (CategoryList.ordering_fields include both; its default ordering is tree_id, lft, name).
CATEGORY_ORDERING: Final = "tree_id,lft"
#: Template names are unique (ParameterTemplate.name unique=True; also case-insensitively).
TEMPLATE_ORDERING: Final = "name"
#: The category-parameter list has no ordering support, so a whole set is fetched in as few
#: pages as possible; a multi-page result is marked ordering_not_guaranteed.
ASSIGNMENT_LIMITS: Final = PaginationLimits(page_size=250, max_pages=4, max_items=1000)


def _category(c: UpstreamCategory) -> Category:
    return Category(
        category_id=c.category_id,
        name=c.name,
        description=c.description,
        parent_id=c.parent_id,
        category_path=tuple(e.name for e in c.path),
        category_path_ids=tuple(e.category_id for e in c.path),
        hierarchy_level=c.level,
        structural=c.structural,
        part_count_including_subcategories=c.part_count_including_subcategories,
        subcategory_count_all_levels=c.subcategory_count_all_levels,
    )


def _ref(c: UpstreamCategory) -> CategoryRef:
    return CategoryRef(
        category_id=c.category_id, name=c.name, category_path=tuple(e.name for e in c.path)
    )


def _template(t: UpstreamTemplate) -> ParameterTemplate:
    return ParameterTemplate(
        template_id=t.template_id,
        name=t.name,
        description=t.description,
        units=t.units,
        checkbox=t.checkbox,
        choices=t.choices,
        selection_list_id=t.selection_list_id,
        enabled=t.enabled,
        model_type=t.model_type,
        uniqueness=t.uniqueness,  # type: ignore[arg-type]  # validated against UNIQUENESS
    )


async def _fetch_category(
    ops: ProtectedOperations, budget: OperationBudget, category_id: int
) -> UpstreamCategory:
    payload = await ops.get_json(
        Endpoint.CATEGORY_DETAIL, {"path_detail": True}, budget=budget, object_id=category_id
    )
    category = parse_category(payload)
    if category.category_id != category_id:
        raise UnexpectedResponseError("InvenTree returned a different category than requested")
    return category


# ------------------------------------------------------------------------ categories


async def list_categories(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    parent_id: int | None,
    include_descendants: bool,
    search: str | None,
    limit: int,
    offset: int,
) -> CategoryListResult:
    """One window of categories. Upstream filter semantics (CategoryFilter, 1.7.4):

    * no parent, ``cascade=false``: top-level categories only;
    * no parent, ``cascade=true``: all categories;
    * ``parent=X``, ``cascade=false``: direct children of X;
    * ``parent=X``, ``cascade=true``: all descendants of X.
    """
    parent: CategoryRef | None = None
    params: dict[str, QueryValue] = {"cascade": include_descendants, "path_detail": True}
    if parent_id is not None:
        # Confirms that the parent exists (a missing one is reported as not found, not as an
        # upstream validation error) and supplies its path.
        parent = _ref(await _fetch_category(ops, budget, parent_id))
        params["parent"] = parent_id
    if search is not None:
        params["search"] = search
    paged = await ops.get_paginated(
        Endpoint.CATEGORY_LIST,
        params,
        budget=budget,
        ordering=CATEGORY_ORDERING,
        limits=PaginationLimits(page_size=limit, max_pages=1, max_items=limit),
        requested_limit=limit,
        start_offset=offset,
    )
    categories = tuple(_category(parse_category(item)) for item in paged.items)
    if parent_id is not None and any(parent_id not in c.category_path_ids[:-1] for c in categories):
        raise UnexpectedResponseError("InvenTree returned categories outside the requested parent")
    if (
        parent_id is not None
        and not include_descendants
        and any(c.parent_id != parent_id for c in categories)
    ):
        raise UnexpectedResponseError("InvenTree returned categories that are not direct children")
    if (
        parent_id is None
        and not include_descendants
        and any(c.parent_id is not None for c in categories)
    ):
        raise UnexpectedResponseError("InvenTree returned categories that are not top-level")
    if parent_id is None:
        scope = "all" if include_descendants else "top_level"
    else:
        scope = "descendants" if include_descendants else "children"
    return CategoryListResult(
        scope=scope,  # type: ignore[arg-type]
        parent=parent,
        search=search,
        categories=categories,
        retrieval=Retrieval.from_paged(paged, offset),
    )


async def get_category(
    ops: ProtectedOperations, budget: OperationBudget, *, category_id: int
) -> CategoryDetail:
    upstream = await _fetch_category(ops, budget, category_id)
    children = await ops.get_json(
        Endpoint.CATEGORY_LIST,
        {"parent": category_id, "cascade": False, "limit": 1, "offset": 0},
        budget=budget,
    )
    direct_children, _, _ = parse_page(children, limit=1, id_field="pk")
    base = _category(upstream)
    return CategoryDetail(
        **base.model_dump(),
        direct_subcategory_count=direct_children,
        default_location_id=upstream.default_location_id,
        default_keywords=upstream.default_keywords,
    )


# ------------------------------------------------------------------------ parameters


async def get_category_parameters(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    category_id: int,
    include_inherited: bool,
) -> CategoryParametersResult:
    """Assignments of the category and (optionally) of its ancestors.

    Upstream (CategoryParameterList.get_queryset, 1.7.4): ``category=X`` with
    ``fetch_parent=true`` returns the assignments of X **and all its ancestors**; with
    ``fetch_parent=false`` only those of X. For a non-existent category it silently ignores
    the filter and returns every assignment. So the category is fetched first, and every
    returned assignment must belong to the expected set of categories.

    Inheritance rule (Part.copy_category_parameters, 1.7.4): assignments are taken from the
    category and its ancestors, nearest first (``-category__level``); a template already
    taken is skipped (the nearest assignment wins), and templates with a uniqueness
    requirement are never copied.
    """
    category = await _fetch_category(ops, budget, category_id)
    by_id = {entry.category_id: index for index, entry in enumerate(category.path)}
    allowed = set(by_id) if include_inherited else {category_id}
    paged = await ops.get_paginated(
        Endpoint.CATEGORY_PARAMETER_LIST,
        {"category": category_id, "fetch_parent": include_inherited},
        budget=budget,
        ordering=None,  # the endpoint supports no ordering
        limits=ASSIGNMENT_LIMITS,
    )
    upstream = [parse_assignment(item) for item in paged.items]
    if any(a.category_id not in allowed for a in upstream):
        raise UnexpectedResponseError(
            "InvenTree returned parameter assignments of unrelated categories"
        )

    def source_ref(source_id: int) -> CategoryRef:
        depth = by_id[source_id]
        return CategoryRef(
            category_id=source_id,
            name=category.path[depth].name,
            category_path=tuple(e.name for e in category.path[: depth + 1]),
        )

    nearest: dict[int, UpstreamAssignment] = {}
    for a in upstream:
        best = nearest.get(a.template.template_id)
        if best is None or by_id[a.category_id] > by_id[best.category_id]:
            nearest[a.template.template_id] = a

    assignments = []
    for a in sorted(upstream, key=lambda a: (a.template.name.casefold(), -by_id[a.category_id])):
        effective = (nearest[a.template.template_id] is a) if include_inherited else None
        assignments.append(
            CategoryParameterAssignment(
                assignment_id=a.assignment_id,
                template=_template(a.template),
                default_value=a.default_value,
                source_category=source_ref(a.category_id),
                inherited=a.category_id != category_id,
                effective=effective,
                applied_on_part_creation=(
                    None if effective is None else effective and a.template.uniqueness == "none"
                ),
            )
        )
    return CategoryParametersResult(
        category=_ref(category),
        include_inherited=include_inherited,
        assignments=tuple(assignments),
        retrieval=Retrieval.from_paged(paged, 0),
    )


async def list_parameter_templates(
    ops: ProtectedOperations,
    budget: OperationBudget,
    *,
    search: str | None,
    model_type: str | None,
    enabled: bool | None,
    limit: int,
    offset: int,
) -> ParameterTemplateListResult:
    """One window of global templates, ordered by (unique) name.

    ``model_type`` maps to the upstream ``for_model`` filter: templates restricted to that
    model type **and** templates without a model type (which apply to every model).
    """
    params: dict[str, QueryValue] = {}
    if search is not None:
        params["search"] = search
    if model_type is not None:
        params["for_model"] = model_type
    if enabled is not None:
        params["enabled"] = enabled
    paged = await ops.get_paginated(
        Endpoint.PARAMETER_TEMPLATE_LIST,
        params,
        budget=budget,
        ordering=TEMPLATE_ORDERING,
        limits=PaginationLimits(page_size=limit, max_pages=1, max_items=limit),
        requested_limit=limit,
        start_offset=offset,
    )
    templates = tuple(_template(parse_template(item)) for item in paged.items)
    if enabled is not None and any(t.enabled is not enabled for t in templates):
        raise UnexpectedResponseError("InvenTree ignored the enabled filter")
    if model_type is not None and any(t.model_type not in (None, model_type) for t in templates):
        raise UnexpectedResponseError("InvenTree ignored the model type filter")
    return ParameterTemplateListResult(
        search=search,
        model_type=model_type,
        enabled=enabled,
        templates=templates,
        retrieval=Retrieval.from_paged(paged, offset),
    )


async def list_selection_lists(
    ops: ProtectedOperations, budget: OperationBudget, *, limit: int, offset: int
) -> SelectionListsResult:
    paged = await ops.get_paginated(
        Endpoint.SELECTION_LIST,
        {"choices": False},
        budget=budget,
        ordering="name",
        requested_limit=limit,
        start_offset=offset,
    )
    try:
        lists = [
            SelectionListSummary.model_validate(
                {
                    "selection_list_id": item.get("pk"),
                    **{
                        key: item.get(key)
                        for key in SelectionListSummary.model_fields
                        if key != "selection_list_id"
                    },
                }
            )
            for item in paged.items
        ]
    except ValidationError:
        raise UnexpectedResponseError("InvenTree returned an invalid selection list") from None
    return SelectionListsResult(
        selection_lists=lists, retrieval=Retrieval.from_paged(paged, offset)
    )
