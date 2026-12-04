"""Parameter template discovery tool: list_parameter_templates.

``get_parameter_template`` is deliberately not provided. The list returns the
complete template definition: the same serializer and every field the detail endpoint
returns. ``get_category_parameters`` embeds the full definition of each assigned template. A
detail tool would add an endpoint without adding information.
"""

# No ``from __future__ import annotations``: the SDK inspects these signatures for schemas.

from typing import Annotated, Any, Final, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.tools.base import Tool
from pydantic import AfterValidator, Field

from inventree_mcp.client import MAX_OBJECT_ID
from inventree_mcp.inventory import part_service, service
from inventree_mcp.inventory.models import ParameterTemplateListResult
from inventree_mcp.inventory.part_models import (
    ParameterInstancesResult,
    SelectionList,
    TemplateAssignmentsBatch,
    TemplateAssignmentsResult,
)
from inventree_mcp.server import AppContext
from inventree_mcp.tools.common import (
    SEARCH_MAX_LENGTH,
    no_control_characters,
    run_operation,
    strict_tool,
)

__all__ = ["parameter_tools"]

#: ModelTypeD42Enum of the API v570 schema: the model types a template can be restricted to.
ModelType = Literal[
    "build.build",
    "company.company",
    "company.manufacturerpart",
    "company.supplierpart",
    "order.purchaseorder",
    "order.returnorder",
    "order.salesorder",
    "order.salesordershipment",
    "order.transferorder",
    "part.part",
    "part.partcategory",
    "stock.stocklocation",
]

DESCRIPTION: Final = """\
List the global InvenTree parameter templates: the definitions of technical parameters \
such as names, units, checkbox, allowed choices, selection list and uniqueness (read-only).

These are definitions, not category assignments (use get_category_parameters for those) \
and not values of parts. Ordered by name; names are unique. InvenTree has no explicit data \
type field: a template is a checkbox, offers choices or a selection list, carries physical \
units, or is unrestricted text, as its fields state. model_type returns the templates for \
that model type plus templates that apply to every model type. Paginated: check \
retrieval.complete and use retrieval.next_offset for more."""


async def list_parameter_templates(
    ctx: Context[AppContext, Any],
    search: Annotated[
        str | None,
        Field(
            min_length=1, max_length=SEARCH_MAX_LENGTH, description="Search name and description."
        ),
        AfterValidator(no_control_characters),
    ] = None,
    model_type: Annotated[
        ModelType | None, Field(description="Templates usable for this model type.")
    ] = None,
    enabled: Annotated[
        bool | None, Field(description="Only enabled (true) or only disabled (false).")
    ] = None,
    limit: Annotated[int, Field(ge=1, le=200, description="Maximum templates (1-200).")] = 100,
    offset: Annotated[
        int, Field(ge=0, le=100_000, description="Index of the first template to return.")
    ] = 0,
) -> ParameterTemplateListResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_parameter_templates",
        lambda budget: service.list_parameter_templates(
            app.operations,
            budget,
            search=search,
            model_type=model_type,
            enabled=enabled,
            limit=limit,
            offset=offset,
        ),
    )


ASSIGNMENTS_DESCRIPTION: Final = (
    "Find the categories a parameter template is assigned to (read-only reverse lookup). "
    "Returns the DIRECT category assignments of the template, with each category's "
    "identifier, name, path text and default value. Every subcategory of an assigned category "
    "inherits the template (effective inherited usage); enumerate them with list_categories "
    "(parent_id, include_descendants=true). assigned_anywhere is false only when the complete "
    "assignment collection was read and none uses the template; it is null when retrieval was "
    "incomplete. The template definition is always returned (assigned or not); an unknown "
    "template_id is a not_found error. The lookup reads the whole assignment collection, "
    "because InvenTree cannot filter assignments by template."
)

SELECTION_DESCRIPTION: Final = (
    "Show the entries of an InvenTree selection list (read-only): the allowed values of "
    "parameter templates that have selection_list_id set. Each entry has its stored value, "
    "display label, description and active flag; 'complete' says whether every reported "
    "entry was returned."
)


async def list_template_assignments(
    ctx: Context[AppContext, Any],
    template_id: Annotated[
        int, Field(ge=1, le=MAX_OBJECT_ID, description="Parameter template identifier.")
    ],
) -> TemplateAssignmentsResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_template_assignments",
        lambda budget: part_service.list_template_assignments(
            app.operations, budget, template_id=template_id
        ),
    )


async def get_selection_list(
    ctx: Context[AppContext, Any],
    selection_list_id: Annotated[
        int, Field(ge=1, le=MAX_OBJECT_ID, description="Selection list identifier.")
    ],
) -> SelectionList:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "get_selection_list",
        lambda budget: part_service.get_selection_list(
            app.operations, budget, selection_list_id=selection_list_id
        ),
    )


ObjectId = Annotated[int, Field(ge=1, le=MAX_OBJECT_ID)]


async def list_parameter_instances(
    ctx: Context[AppContext, Any],
    template_id: ObjectId | None = None,
    part_id: ObjectId | None = None,
    category_id: ObjectId | None = None,
    include_descendants: bool = False,
    limit: Annotated[int, Field(ge=1, le=100)] = 50,
    offset: Annotated[int, Field(ge=0, le=100_000)] = 0,
) -> ParameterInstancesResult:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_parameter_instances",
        lambda budget: part_service.list_parameter_instances(
            app.operations,
            budget,
            template_id=template_id,
            part_id=part_id,
            category_id=category_id,
            include_descendants=include_descendants,
            limit=limit,
            offset=offset,
        ),
    )


async def list_template_assignments_batch(
    ctx: Context[AppContext, Any],
    template_ids: Annotated[list[ObjectId], Field(min_length=1, max_length=10)],
) -> TemplateAssignmentsBatch:
    app = ctx.request_context.lifespan_context
    return await run_operation(
        app,
        "list_template_assignments_batch",
        lambda budget: part_service.list_template_assignments_batch(
            app.operations, budget, template_ids=template_ids
        ),
    )


def parameter_tools() -> list[Tool]:
    return [
        strict_tool(
            list_parameter_templates,
            name="list_parameter_templates",
            title="List parameter templates",
            description=DESCRIPTION,
        ),
        strict_tool(
            list_template_assignments,
            name="list_template_assignments",
            title="Categories using a template",
            description=ASSIGNMENTS_DESCRIPTION,
        ),
        strict_tool(
            get_selection_list,
            name="get_selection_list",
            title="Selection list entries",
            description=SELECTION_DESCRIPTION,
        ),
        strict_tool(
            list_parameter_instances,
            name="list_parameter_instances",
            title="List parameter instances",
            description=(
                "Query stored parameter values. Supply a template, part or category. "
                "Template-only queries include every visible model type; use limit=1 and "
                "offset=0 to check usage. False has_matching_instances means the complete "
                "visible result is empty. With category filters, limit and next_offset "
                "refer to upstream rows before category filtering. A page can be empty "
                "with more rows to scan."
            ),
        ),
        strict_tool(
            list_template_assignments_batch,
            name="list_template_assignments_batch",
            title="Find category assignments for multiple templates",
            description=(
                "Find direct category assignments for 1-10 distinct template IDs "
                "using one scan of the assignment collection."
            ),
        ),
    ]
