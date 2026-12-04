"""Strict parsing of InvenTree category and parameter payloads.

Sources (InvenTree 1.7.4, API v570; see ``docs/inventree-categories-parameters.md``):

* ``CategorySerializer`` (``part/serializers.py``): ``pk``, ``name``, ``description``,
  ``parent``, ``level``, ``part_count`` (parts in the category **and all descendants**,
  ``annotate_category_parts``), ``subcategories`` (**all descendant** categories,
  ``annotate_sub_categories``), ``pathstring``, ``path`` (``path_detail=true``: a list of
  ``{pk, name}`` from the root to the category itself), ``structural``,
  ``default_location``, ``default_keywords``.
* ``ParameterTemplateSerializer`` (``common/serializers.py``): ``pk``, ``name``, ``units``,
  ``description``, ``model_type``, ``checkbox``, ``choices`` (comma-separated),
  ``selectionlist``, ``enabled``, ``unique`` (0, 1, 2).
* ``CategoryParameterTemplateSerializer`` (``part/serializers.py``): ``pk``, ``category``,
  ``template``, ``template_detail`` (included by default), ``default_value``.

Types are checked exactly (``type(x) is int``; ``bool`` is not an ``int``). A violation raises
:class:`UnexpectedResponseError` with fixed text; upstream values are never echoed. Upstream
strings are untrusted data. They are length-bounded, and are never interpreted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

from inventree_mcp.client import MAX_OBJECT_ID, JsonValue
from inventree_mcp.errors import UnexpectedResponseError

__all__ = [
    "UpstreamAssignment",
    "UpstreamCategory",
    "UpstreamTemplate",
    "parse_assignment",
    "parse_category",
    "parse_template",
]

_ELLIPSIS: Final = "…"
_MODEL_TYPE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}\.[a-z][a-z0-9_]{0,63}")
UNIQUENESS: Final = {0: "none", 1: "model_type", 2: "global"}


def _fail(message: str) -> UnexpectedResponseError:
    return UnexpectedResponseError(f"InvenTree returned an unexpected {message}")


def _identifier(value: JsonValue, what: str, *, nullable: bool = False) -> int | None:
    if value is None and nullable:
        return None
    if type(value) is not int or not 1 <= value <= MAX_OBJECT_ID:
        raise _fail(what)
    return value


def _required_id(obj: dict[str, JsonValue], key: str, what: str) -> int:
    value = _identifier(obj.get(key), what)
    if value is None:  # pragma: no cover - _identifier never returns None when not nullable
        raise _fail(what)
    return value


def _count(value: JsonValue, what: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise _fail(what)
    return value


def _flag(value: JsonValue, what: str) -> bool:
    if type(value) is not bool:
        raise _fail(what)
    return value


def _text(value: JsonValue, what: str, max_length: int, *, nullable: bool = False) -> str | None:
    """An untrusted string, bounded to ``max_length`` (truncated with an ellipsis)."""
    if value is None and nullable:
        return None
    if type(value) is not str:
        raise _fail(what)
    if len(value) > max_length:
        return value[: max_length - 1] + _ELLIPSIS
    return value


def _required_text(obj: dict[str, JsonValue], key: str, what: str, max_length: int) -> str:
    value = _text(obj.get(key), what, max_length)
    if value is None:  # pragma: no cover - _text never returns None when not nullable
        raise _fail(what)
    return value


def _optional_text(obj: dict[str, JsonValue], key: str, what: str, max_length: int) -> str:
    """A string field the serializer may omit (``required=False``); missing means empty."""
    if key not in obj:
        return ""
    return _required_text(obj, key, what, max_length)


def _object(value: JsonValue, what: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise _fail(what)
    return value


# ------------------------------------------------------------------------ categories


@dataclass(frozen=True, slots=True)
class PathEntry:
    category_id: int
    name: str


@dataclass(frozen=True, slots=True)
class UpstreamCategory:
    category_id: int
    name: str
    description: str
    parent_id: int | None
    level: int
    structural: bool
    part_count_including_subcategories: int | None
    subcategory_count_all_levels: int | None
    path: tuple[PathEntry, ...]  # root -> this category
    default_location_id: int | None
    default_keywords: str | None


def parse_category(payload: JsonValue) -> UpstreamCategory:
    """A category serialized with ``path_detail=true``."""
    obj = _object(payload, "category entry")
    category_id = _required_id(obj, "pk", "category identifier")
    level = obj.get("level")
    if type(level) is not int or level < 0:
        raise _fail("category level")
    raw_path = obj.get("path")
    if not isinstance(raw_path, list) or not raw_path:
        raise _fail("category path")
    path = tuple(
        PathEntry(
            category_id=_required_id(_object(entry, "category path"), "pk", "category path"),
            name=_required_text(_object(entry, "category path"), "name", "category path", 200),
        )
        for entry in raw_path
    )
    parent_id = _identifier(obj.get("parent"), "category parent", nullable=True)
    # Consistency of the tree data (all computed from the same MPTT tree upstream). An
    # inconsistent tree is reported as a failure rather than guessed at.
    if (
        path[-1].category_id != category_id
        or len(path) != level + 1
        or (parent_id is None) != (level == 0)
        or (parent_id is not None and path[-2].category_id != parent_id)
    ):
        raise _fail("category hierarchy")
    return UpstreamCategory(
        category_id=category_id,
        name=_required_text(obj, "name", "category name", 200),
        description=_optional_text(obj, "description", "category description", 500),
        parent_id=parent_id,
        level=level,
        structural=_flag(obj.get("structural"), "category structural flag"),
        part_count_including_subcategories=_count(obj.get("part_count"), "category part count"),
        subcategory_count_all_levels=_count(obj.get("subcategories"), "category subcategory count"),
        path=path,
        default_location_id=_identifier(
            obj.get("default_location"), "category default location", nullable=True
        ),
        default_keywords=_text(
            obj.get("default_keywords"), "category keywords", 500, nullable=True
        ),
    )


# ----------------------------------------------------------------------- templates


@dataclass(frozen=True, slots=True)
class UpstreamTemplate:
    template_id: int
    name: str
    description: str
    units: str | None  # None when the template has no units ('' upstream)
    checkbox: bool
    choices: tuple[str, ...]  # ParameterTemplate.get_choices() semantics for ``choices``
    selection_list_id: int | None
    enabled: bool
    model_type: str | None  # None when the template applies to every model type
    uniqueness: str


def parse_template(payload: JsonValue) -> UpstreamTemplate:
    obj = _object(payload, "parameter template")
    units = _optional_text(obj, "units", "parameter template units", 100)
    choices = _optional_text(obj, "choices", "parameter template choices", 5000)
    model_type = obj.get("model_type")
    if model_type in (None, ""):
        model_type = None
    elif type(model_type) is not str or not _MODEL_TYPE.fullmatch(model_type):
        raise _fail("parameter template model type")
    unique = obj.get("unique", 0)
    if type(unique) is not int or unique not in UNIQUENESS:
        raise _fail("parameter template uniqueness")
    return UpstreamTemplate(
        template_id=_required_id(obj, "pk", "parameter template identifier"),
        name=_required_text(obj, "name", "parameter template name", 200),
        description=_optional_text(obj, "description", "parameter template description", 500),
        units=units or None,
        checkbox=_flag(obj.get("checkbox", False), "parameter template checkbox flag"),
        # Exactly InvenTree's own rule: split on ',', strip, drop empty entries.
        choices=tuple(c.strip()[:200] for c in choices.split(",") if c.strip()),
        selection_list_id=_identifier(
            obj.get("selectionlist"), "parameter template selection list", nullable=True
        ),
        enabled=_flag(obj.get("enabled", True), "parameter template enabled flag"),
        model_type=model_type,
        uniqueness=UNIQUENESS[unique],
    )


# --------------------------------------------------------------------- assignments


@dataclass(frozen=True, slots=True)
class UpstreamAssignment:
    assignment_id: int
    category_id: int
    template: UpstreamTemplate
    default_value: str | None  # None when blank ('' upstream)


def parse_assignment(payload: JsonValue) -> UpstreamAssignment:
    obj = _object(payload, "category parameter assignment")
    template_id = _required_id(obj, "template", "assignment template")
    template = parse_template(obj.get("template_detail"))
    if template.template_id != template_id:
        raise _fail("assignment template detail")
    default_value = _optional_text(obj, "default_value", "assignment default value", 500)
    return UpstreamAssignment(
        assignment_id=_required_id(obj, "pk", "assignment identifier"),
        category_id=_required_id(obj, "category", "assignment category"),
        template=template,
        default_value=default_value or None,
    )
