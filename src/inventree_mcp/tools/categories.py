"""Category discovery tools: list_categories, get_category, get_category_parameters."""

# No ``from __future__ import annotations``: the SDK inspects these signatures for schemas.

from typing import Annotated, Any, Final

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.tools.base import Tool
from pydantic import AfterValidator, Field

from inventree_mcp.client import MAX_OBJECT_ID
from inventree_mcp.inventory import service
from inventree_mcp.inventory.models import (
    CategoryDetail,
    CategoryListResult,
    CategoryParametersResult,
    SelectionListsResult,
)
from inventree_mcp.server import AppContext
from inventree_mcp.tools.common import (
    SEARCH_MAX_LENGTH,
    no_control_characters,
    run_operation,
    strict_tool,
)

__all__ = ["category_tools", "selection_list_tool"]

CategoryId = Annotated[
    int, Field(ge=1, le=MAX_OBJECT_ID, description="InvenTree category identifier.")
]
Search = Annotated[
    str | None,
    Field(min_length=1, max_length=SEARCH_MAX_LENGTH),
    AfterValidator(no_control_characters),
]

LIST_DESCRIPTION: Final = """\
List InvenTree part categories to explore the category hierarchy (read-only).

Scopes:
- no parent_id, include_descendants=false (default): top-level categories only;
- no parent_id, include_descendants=true: every category;
- parent_id: its direct children; with include_descendants=true, every category below it.
search filters within the chosen scope (name, description, path). Results come in tree order \
with each category's full path, level, structural flag, and counts. part_count_including_\
subcategories and subcategory_count_all_levels include ALL levels below the category. Use \
get_category for one category's details (including its direct-child count), and \
get_category_parameters for its parameter templates. Paginated: check retrieval.complete and \
use retrieval.next_offset for more."""

GET_DESCRIPTION: Final = """\
Get one InvenTree part category by identifier (read-only): path, parent, structural flag, \
recursive part and subcategory counts, the number of DIRECT subcategories, default location \
and keywords. InvenTree does not report the number of parts directly in a category here. \
Use list_categories to browse, get_category_parameters for its parameter templates."""

PARAMETERS_DESCRIPTION: Final = """\
Show which parameter templates apply to an InvenTree part category (read-only).

Returns the category's template ASSIGNMENTS (not parameter values of parts). With \
include_inherited=true (default) it also returns assignments made on every ancestor \
category: 'inherited' says whether an assignment comes from an ancestor, 'source_category' \
where it is defined. When the same template is assigned at several levels, the nearest \
category wins ('effective'). 'applied_on_part_creation' says whether InvenTree copies it to \
a new part created in this category. Each assignment includes the full template definition \
(units, checkbox, choices, selection list, uniqueness) and the category's default value. \
Use list_parameter_templates for all global templates, assigned or not."""


async def list_categories(
    ctx: Context[AppContext, Any],
    parent_id: Annotated[
        int | None,
        Field(ge=1, le=MAX_OBJECT_ID, description="Restrict to categories below this one."),
    ] = None,
    include_descendants: Annotated[
        bool, Field(description="Include every level below, not just one level.")
    ] = False,
    search: Search = None,
    limit: Annotated[int, Field(ge=1, le=100, description="Maximum categories (1-100).")] = 50,
    offset: Annotated[
        int, Field(ge=0, le=100_000, description="Index of the first category to return.")
    ] = 0,
) -> CategoryListResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_categories",
        lambda budget: service.list_categories(
            app.operations,
            budget,
            parent_id=parent_id,
            include_descendants=include_descendants,
            search=search,
            limit=limit,
            offset=offset,
        ),
    )


async def get_category(ctx: Context[AppContext, Any], category_id: CategoryId) -> CategoryDetail:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_category",
        lambda budget: service.get_category(app.operations, budget, category_id=category_id),
    )


async def get_category_parameters(
    ctx: Context[AppContext, Any],
    category_id: CategoryId,
    include_inherited: Annotated[
        bool, Field(description="Also return assignments of ancestor categories.")
    ] = True,
) -> CategoryParametersResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_category_parameters",
        lambda budget: service.get_category_parameters(
            app.operations, budget, category_id=category_id, include_inherited=include_inherited
        ),
    )


def category_tools() -> list[Tool]:
    return [
        strict_tool(
            list_categories,
            name="list_categories",
            title="List part categories",
            description=LIST_DESCRIPTION,
        ),
        strict_tool(
            get_category,
            name="get_category",
            title="Get a part category",
            description=GET_DESCRIPTION,
        ),
        strict_tool(
            get_category_parameters,
            name="get_category_parameters",
            title="Category parameter templates",
            description=PARAMETERS_DESCRIPTION,
        ),
    ]


async def list_selection_lists(
    ctx: Context[AppContext, Any],
    limit: Annotated[int, Field(ge=1, le=100)] = 50,
    offset: Annotated[int, Field(ge=0, le=100_000)] = 0,
) -> SelectionListsResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_selection_lists",
        lambda budget: service.list_selection_lists(
            app.operations, budget, limit=limit, offset=offset
        ),
    )


def selection_list_tool() -> Tool:
    return strict_tool(
        list_selection_lists,
        name="list_selection_lists",
        title="List selection lists",
        description=(
            "List selection lists by name, with their IDs, descriptions, flags and entry counts. "
            "Use retrieval.next_offset for more lists and get_selection_list for entries."
        ),
    )
