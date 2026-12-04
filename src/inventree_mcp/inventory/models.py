"""Public output models of the category and parameter tools.

These are MCP output contracts: field names are stable once released. Every field is either
taken from InvenTree (*source*) or *derived* by a documented rule; the descriptions say which.
No decimal-valued field exists in these models (ADR-0010 applies from the first one).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from inventree_mcp.pagination import IncompleteReason, PagedResult

__all__ = [
    "Category",
    "CategoryDetail",
    "CategoryListResult",
    "CategoryParameterAssignment",
    "CategoryParametersResult",
    "CategoryRef",
    "ParameterTemplate",
    "ParameterTemplateListResult",
    "Retrieval",
]

_CONFIG = ConfigDict(frozen=True, extra="forbid")


class Retrieval(BaseModel):
    """Pagination and completeness of a list result (ADR-0006)."""

    model_config = _CONFIG

    total_reported: int | None = Field(
        description="Number of matching items InvenTree reported (source: 'count')."
    )
    returned: int = Field(description="Number of items in this result.")
    offset: int = Field(description="Offset of the first returned item.")
    next_offset: int | None = Field(
        description="Offset to request next for more items; null when the result is complete."
    )
    has_more: bool = Field(description="More matching items exist after this window.")
    complete: bool = Field(
        description=(
            "True only if every matching item was retrieved and no inconsistency was "
            "detected. Never treat an incomplete result as an exact total."
        )
    )
    incomplete_reasons: tuple[IncompleteReason, ...] = Field(
        description=(
            "Why the result is not complete. 'requested_limit' and 'requested_offset' are the "
            "caller's own window; the others are limits or consistency problems."
        )
    )
    consistency_warnings: tuple[str, ...] = Field(description="Fixed-text explanations.")
    requests_consumed: int = Field(description="Upstream requests used for this retrieval.")

    @classmethod
    def from_paged(cls, paged: PagedResult, offset: int) -> Retrieval:
        return cls(
            total_reported=paged.total_reported,
            returned=paged.returned,
            offset=offset,
            next_offset=paged.next_offset if paged.has_more else None,
            has_more=paged.has_more,
            complete=paged.complete,
            incomplete_reasons=paged.incomplete_reasons,
            consistency_warnings=paged.consistency_warnings,
            requests_consumed=paged.requests_consumed,
        )


# ------------------------------------------------------------------------ categories


class CategoryRef(BaseModel):
    """A compact reference to a category."""

    model_config = _CONFIG

    category_id: int
    name: str
    category_path: tuple[str, ...] = Field(
        description="Category names from the top-level category down to this one (source)."
    )


class Category(BaseModel):
    model_config = _CONFIG

    category_id: int = Field(description="Stable InvenTree category identifier (source: pk).")
    name: str
    description: str
    parent_id: int | None = Field(description="Parent category; null for a top-level category.")
    category_path: tuple[str, ...] = Field(
        description="Names from the top-level category down to this one (source: path_detail)."
    )
    category_path_ids: tuple[int, ...] = Field(
        description="Identifiers along category_path (source: path_detail)."
    )
    hierarchy_level: int = Field(description="0 for a top-level category (source: level).")
    structural: bool = Field(
        description="Structural categories cannot hold parts directly, only via subcategories."
    )
    part_count_including_subcategories: int | None = Field(
        description=(
            "Parts in this category AND all its subcategories (source: part_count). Not the "
            "number of parts directly in this category, which InvenTree does not report here."
        )
    )
    subcategory_count_all_levels: int | None = Field(
        description=(
            "All descendant categories at every depth (source: subcategories). Not the number "
            "of direct children."
        )
    )


class CategoryDetail(Category):
    direct_subcategory_count: int = Field(
        description="Direct child categories (derived: count of categories whose parent is this)."
    )
    default_location_id: int | None = Field(description="Default stock location (source).")
    default_keywords: str | None = Field(description="Default part keywords (source).")


class CategoryListResult(BaseModel):
    model_config = _CONFIG

    scope: Literal["top_level", "all", "children", "descendants"] = Field(
        description=(
            "top_level: categories without a parent; all: every category; children: direct "
            "children of parent; descendants: every category below parent."
        )
    )
    parent: CategoryRef | None
    search: str | None
    categories: tuple[Category, ...] = Field(description="In hierarchy (tree) order.")
    retrieval: Retrieval


# ------------------------------------------------------------------------ parameters


class ParameterTemplate(BaseModel):
    """A global parameter template definition (not a category assignment)."""

    model_config = _CONFIG

    template_id: int = Field(description="Stable InvenTree parameter template identifier.")
    name: str = Field(description="Unique, case-insensitively, across all templates.")
    description: str
    units: str | None = Field(
        description="Physical units (source); null when the template defines no units."
    )
    checkbox: bool = Field(description="A true/false parameter (source).")
    choices: tuple[str, ...] = Field(
        description=(
            "Allowed values from the template's comma-separated choices, split exactly as "
            "InvenTree does; empty when unrestricted."
        )
    )
    selection_list_id: int | None = Field(
        description=(
            "Selection list providing the allowed values instead of 'choices' (source). Its "
            "entries are not retrieved by this tool."
        )
    )
    enabled: bool = Field(description="Disabled templates are kept but not in active use.")
    model_type: str | None = Field(
        description=(
            "The model type the template is restricted to, e.g. 'part.part'; null means it "
            "applies to every model type."
        )
    )
    uniqueness: Literal["none", "model_type", "global"] = Field(
        description="Whether parameter values for this template must be unique (source)."
    )


class CategoryParameterAssignment(BaseModel):
    """A template assigned to a category (PartCategoryParameterTemplate)."""

    model_config = _CONFIG

    assignment_id: int = Field(description="Identifier of the category assignment itself.")
    template: ParameterTemplate
    default_value: str | None = Field(
        description=(
            "Default value for parts in the source category, exactly as stored (text); null "
            "when no default is set."
        )
    )
    source_category: CategoryRef = Field(description="The category the template is assigned to.")
    inherited: bool = Field(
        description="True when assigned to an ancestor of the requested category, not to it."
    )
    effective: bool | None = Field(
        description=(
            "True for the assignment InvenTree applies when the same template is assigned at "
            "several levels: the nearest (deepest) category wins. null when inherited "
            "assignments were not requested, so it cannot be determined."
        )
    )
    applied_on_part_creation: bool | None = Field(
        description=(
            "Whether InvenTree copies this template to a new part created in the requested "
            "category (copy_category_parameters, the default): effective and uniqueness "
            "'none'. null when not determinable."
        )
    )


class CategoryParametersResult(BaseModel):
    model_config = _CONFIG

    category: CategoryRef
    include_inherited: bool
    assignments: tuple[CategoryParameterAssignment, ...] = Field(
        description="Sorted by template name, then from the nearest to the farthest category."
    )
    retrieval: Retrieval


class ParameterTemplateListResult(BaseModel):
    model_config = _CONFIG

    search: str | None
    model_type: str | None
    enabled: bool | None
    templates: tuple[ParameterTemplate, ...] = Field(description="Ordered by name.")
    retrieval: Retrieval


class SelectionListSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    selection_list_id: int = Field(gt=0, le=2_147_483_647)
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(max_length=250)
    active: bool
    locked: bool
    entry_count: int = Field(ge=0)


class SelectionListsResult(BaseModel):
    model_config = _CONFIG

    selection_lists: list[SelectionListSummary]
    retrieval: Retrieval
