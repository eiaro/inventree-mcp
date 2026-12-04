# InvenTree categories and parameters: API contract

- **Target:** InvenTree 1.7.4, API 570.
- **Sources:**
  - the InvenTree source at tag `1.7.4`: `part/api.py`, `part/serializers.py`,
    `part/filters.py`, `part/models.py`, `common/api.py`, `common/serializers.py`,
    `common/models.py`, `common/filters.py`, `InvenTree/permissions.py`,
    `InvenTree/settings.py`, `data_exporter/mixins.py`, `InvenTree/models.py`;
  - the official API v570 OpenAPI schema (`github.com/inventree/schema`, `export/570/api.yaml`).
- **Verification status:** source-verified and mock-tested. The test fixtures are
  validated against the v570 component schemas in `tests/schema/`. §7 describes the bounded
  live-verification script.

## 1. Concepts, kept apart

| Concept | InvenTree model | Endpoint | Exposed by |
|---|---|---|---|
| Part category (tree) | `PartCategory` (MPTT tree) | `/api/part/category/`, `/api/part/category/{id}/` | `list_categories`, `get_category` |
| Global parameter **template** (definition) | `common.ParameterTemplate` (the generic parameter system) | `/api/parameter/template/` | `list_parameter_templates`; embedded in assignments |
| Category parameter **assignment** | `PartCategoryParameterTemplate` (category, template, `default_value`; unique per pair) | `/api/part/category/parameters/` | `get_category_parameters` |
| **Inherited** assignment | An assignment on an ancestor category | Same, with `fetch_parent=true` | `get_category_parameters` (`inherited: true`) |
| Parameter **instance** (a value on a part) | `common.Parameter` (`data`, `data_numeric`) | `/api/parameter/` | `get_part_parameters`, `list_parameter_instances` |

The legacy part-parameter endpoints are not used. Since the generic parameter system,
templates and instances live in the `common` app, and the template's `model_type` restricts
which model it applies to (`null` means every model).

## 2. Endpoints and endpoint safety verification

All four are GET-only, **protected** (they need an access-gate permit), and on the allowlist
with exactly the query parameters listed. Every view's write methods are unreachable,
because the client is GET-only.

### 2.1 `GET /api/part/category/`: list categories

| Item | Verified finding |
|---|---|
| View | `CategoryList` (`CategoryMixin`, `BulkUpdateMixin`, `DataExportViewMixin`, `OutputOptionsMixin`, `ListCreateAPI`); serializer `CategorySerializer` with `annotate_queryset` |
| Permission | Default classes: `IsAuthenticated`, `ModelPermission`, `RolePermission` and `InvenTreeTokenMatchesOASRequirements`. The model is `part_partcategory`, so the **`part_category` or `build` role, `view`**. |
| Query parameters used | `limit`, `offset`, `ordering=tree_id,lft`, `parent`, `cascade`, `search`, `path_detail=true` |
| Filter semantics (`CategoryFilter`) | no `parent` with `cascade=false`: top level (`parent=None`). No `parent` with `cascade=true`: all. `parent=X` with `cascade=false`: direct children. `parent=X` with `cascade=true`: all descendants of X. A non-existent `parent` gives HTTP 400. The tool checks the parent first. |
| Pagination | DRF `LimitOffsetPagination` with `count`, `next`, `previous` and `results`; there is no page cap upstream. |
| Ordering | `ordering_fields` = name, pathstring, level, tree_id, lft, part_count. `(tree_id, lft)` is unique in the MPTT tree. The default ordering is `tree_id, lft, name`. |
| Side effects | `DataExportViewMixin` creates a `DataOutput` export when `export` is present, so `export` is **not allowed**. `starred` only reads the user's stars. There are no other side effects on GET. |
| Version notes | No `api_version.py` entry between 570 and the target changes these fields. Future versions must be reviewed (ADR-0011). |

### 2.2 `GET /api/part/category/{id}/`: one category

| Item | Verified finding |
|---|---|
| View | `CategoryDetail` (`CategoryMixin`, `OutputOptionsMixin`, `CustomRetrieveUpdateDestroyAPI`). PUT, PATCH and DELETE exist, but this client cannot send them. |
| Permission | As 2.1 (`part_category`/`build` view). |
| Path parameter | `{id}`, a positive integer only (path-template allowlist, `docs/security.md` §16). |
| Query parameters used | `path_detail=true` |
| Not found | HTTP 404, reported as `[not_found]`. |
| Side effects | None on GET. |

### 2.3 `GET /api/part/category/parameters/`: category parameter assignments

| Item | Verified finding |
|---|---|
| View | `CategoryParameterList` (`DataExportViewMixin`, `OutputOptionsMixin`, `ListCreateAPI`); serializer `CategoryParameterTemplateSerializer`. `template_detail` and `category_detail` are included by default. |
| Permission | Default classes. The model is `part_partcategoryparametertemplate`, so the **`part_category` role, `view`**. |
| Query parameters used | `limit`, `offset`, `category`, `fetch_parent`. These are **undocumented in the schema**, which lists only limit and offset, but are read by `get_queryset`. |
| Filter semantics | `category=X` with `fetch_parent=true` (the default) returns the assignments of X **and all its ancestors**; `fetch_parent=false` returns only those of X. **A non-existent category is silently ignored and every assignment is returned.** The tool therefore fetches the category first, and rejects any assignment outside the expected set. |
| Ordering | **None:** no ordering filter and no model ordering. A result spanning several pages is marked `ordering_not_guaranteed`, so the tool uses 250-item pages to keep typical sets in one page. |
| Side effects | `export`, as in 2.1: not allowed. |

### 2.4 `GET /api/parameter/template/`: global parameter templates

| Item | Verified finding |
|---|---|
| View | `ParameterTemplateList` (`DataExportViewMixin`, `ListCreateAPI`); serializer `ParameterTemplateSerializer` |
| Permission | `permission_classes = [IsStaffOrReadOnlyScope]`: **any authenticated user may read**, and only staff may write. The model is ignore-listed for rulesets, and `check_permission` mirrors this. |
| Query parameters used | `limit`, `offset`, `ordering=name`, `search` (name, description), `for_model`, `enabled` |
| `for_model` vs `model_type` | `for_model=X` returns the templates restricted to X **and** those without a model type, which apply to all. `model_type=X` would exclude the latter, and is not used. |
| Ordering | `ordering_fields` = name, units, checkbox. `name` is unique (`unique=True`, and also case-insensitive in `validate_unique`). |
| Side effects | `export`: not allowed. The `exists_for_*` filters are not allowed; they are not needed, and some raise validation errors. |

`/api/parameter/template/{id}/` is described in
`docs/inventree-parts-stock.md` §1. Assigned templates still arrive in full through
`template_detail`. The detail endpoint is requested only by `list_template_assignments`, and
only when no assignment uses the template.
`/api/part/category/tree/` is **not** added either: `CategoryTreeSerializer` has no part
counts, and the list endpoint already provides levels and paths.

## 3. Field semantics

**Categories** (`CategorySerializer`):

| Field | Meaning |
|---|---|
| `part_count` | Parts in the category **and all descendants**: `annotate_category_parts` uses the subtree. The output name is `part_count_including_subcategories`. The number of parts *directly* in the category is not provided by this endpoint, and is not fabricated. |
| `subcategories` | **All descendant** categories, at every depth (`annotate_sub_categories`). The output name is `subcategory_count_all_levels`. The number of direct children is derived by `get_category` from a `parent=X&cascade=false&limit=1` count, as `direct_subcategory_count`. |
| `level` | 0 for top-level categories. |
| `path` (with `path_detail`) | `{pk, name}` from the root to the category. It is computed from the tree. `pathstring` is a cached, length-limited (250) field, rebuilt in the background after moves, so the tools use `path`. |
| `structural` | Parts cannot be assigned directly, only to subcategories. |

**Templates** (`ParameterTemplate`):

- **No explicit data type field.** InvenTree uses these flags instead:
  - `checkbox` (boolean; cannot have units or choices, by `clean`);
  - `choices` (a comma-separated list of allowed values; split exactly like
    `get_choices`: on `,`, stripped, empty entries dropped);
  - `selectionlist` (a selection list supplies the choices instead);
  - `units` (a physical unit; values are converted and checked when
    `PARAMETER_ENFORCE_UNITS` is set);
  - otherwise unrestricted text.

  The tools report these flags as they are, and never infer a type from a name.
- **No** "required" flag, numeric min/max or template-level default exists at API 570. Defaults
  belong to category assignments (`default_value`, text, max 500).
- `unique`: 0 none, 1 per model type, 2 global.
- `enabled`: a disabled template is kept, and is reported as disabled.

**Values.** `default_value` is a stored string. It is passed through verbatim, including any
unit text, and `''` is reported as `null`. No field in these endpoints is decimal-valued, so
ADR-0010's decimal strings apply to parameter *instances* (`data_numeric`).

## 4. Inheritance (verified rule)

`Part.copy_category_parameters(category)` (`part/models.py`) runs when a part is created
with `copy_category_parameters` (default **true** in `PartSerializer`):

1. It takes the assignments of the category **and all its ancestors**, ordered by
   `-category__level`, so the nearest category comes first.
2. It skips a template the part already has, or one already taken from a nearer category.
   **The nearest assignment wins**, including its `default_value`.
3. It skips templates with `unique` ≠ none.

`get_category_parameters` reports every assignment with `inherited`, `source_category`,
`effective` (whether it is the nearest one for its template) and
`applied_on_part_creation` (effective, and uniqueness none). With `include_inherited=false`,
effectiveness cannot be determined, and both fields are `null`.

**Clarification.** Inherited assignments are **not** excluded from part
creation. An inherited assignment that no nearer category overrides is `effective`, and is
copied exactly like a direct one, with the ancestor's default value. Only overridden
assignments and templates with uniqueness are skipped. `get_part_parameters` uses the same
rule for `copied_on_part_creation`. Tests: `test_category_tools.py` (Tolerance inherited
from Passives) and `test_part_tools.py`.

The rule describes what InvenTree does **when a part is created** through the API with
`copy_category_parameters=true` (the serializer default). It does not tell whether a given
existing part received the parameters: parts created with the flag off, created before the
assignment existed, or moved to another category later are not back-filled. That is why
`get_part_parameters` reports *absent* parameters rather than assuming them.

## 5. Known limitations

- **Assignment pages.** The category-parameter list has no ordering. A multi-page result
  (more than 250 assignments on one category chain) is reported as `ordering_not_guaranteed`.
- **Reverse lookup.** There is no upstream filter by template.
  `list_template_assignments` scans the whole assignment collection in pages of
  1000, and filters locally.
- **Direct part count.** The number of parts directly in a category is not available from
  these endpoints; it needs the part list.
- **Selection lists.** Their entries are available through `get_selection_list`.
- **Pagination is not a snapshot** (`docs/security.md` §10.3).

## 6. Permissions required by the service account

- `part_category`, **view**: categories and category parameter assignments.
- No role for templates: any authenticated user can read them.

## 7. Live-verification script

Live verification uses one session of **at most 20 upstream GETs**, with diagnostics and
retries included. Separate MCP Inspector calls cannot guarantee that, because every call
starts a fresh server with its own budget. Use the script instead:

```powershell
uv run python scripts/live_verification.py --env-file .env
uv run python scripts/live_verification.py --env-file .env --category-id <id>
```

- **Protocol.** It uses the actual MCP protocol in one process: the SDK client, through
  `InMemoryTransport`, the real server and the real HTTPS client with TLS.
- **Hard cap.** The real transport is wrapped in a counter that refuses to *send* a
  21st request.
- **Steps:**
  1. `get_server_info`;
  2. `list_categories` (all levels, 50);
  3. `get_category` for the deepest category, or the one given with `--category-id`;
  4. `get_category_parameters` for it, retrying once on the second-deepest if no inherited
     assignment is found;
  5. `list_parameter_templates` (5).
- **Requests:** typically 8–10.
- **Inheritance** is reported as `exercised`, or **`NOT TESTED`** (separately from pass or
  fail) when the chosen category has no inherited assignments.
- **Unexpected structures** fail as `[unexpected_response]`, and validation is never relaxed.
- **Output** is a sanitised pass/fail summary with counts only. No inventory names, values,
  identifiers or credentials are printed, and nothing is stored. Exit status: 0 pass,
  1 fail, 2 request cap reached, 3 usage error.

Run it only against an InvenTree installation you are authorised to query.

## 8. Reverse lookup and selection lists

`list_template_assignments` and `get_selection_list` close two limitations from §5. See
`docs/inventree-parts-stock.md` §7 and `docs/tools.md`.

## 9. Operating ranges

**Decision: represent a range as two ordinary scalar templates (a minimum and a maximum) with
the same unit. No new storage, tool or endpoint.** Verified against InvenTree 1.7.4
(`common/models.py` `Parameter`, `common/filters.py` `filter_parametric_data`):

- **No native range type.** A parameter has one text `data` and one float `data_numeric`
  (a single value in the template's units).
- **A range in one text value is not representable.** `4.5V to 40V` does not convert to a
  number: `data_numeric` is `null`, numeric filters never match it, and when the global
  setting `PARAMETER_ENFORCE_UNITS` is on (the default) InvenTree rejects the value for a
  template with units.
- **Two scalar templates are fully native.** E.g. `Input Voltage Min` and `Input Voltage Max`,
  unit `V`. Unit conversion (`100mV` to `0.1`), the `data_numeric` index, numeric filters and the
  write path (`change_part_parameter_values`) all apply unchanged; existing scalar parameters
  are untouched.

Query semantics, using the existing `search_parts` `parameter_filters` (all filters are ANDed;
InvenTree converts a filter value with a unit into the template's unit; a part lacking a
parameter is excluded):

| Question | Filters |
|---|---|
| Supports value `x` | `min lte x` and `max gte x` |
| Covers the whole interval `[a, b]` | `min lte a` and `max gte b` |
| Overlaps the interval `[a, b]` | `min lte b` and `max gte a` |

Limits, stated rather than hidden:

- InvenTree does not link the pair or enforce `min <= max`; the naming is a convention.
  `get_part_parameters` returns both values and their numeric forms, so a reader can check.
- A part with only one bound set (an open-ended range) is excluded by any query that filters
  both templates. Query a single bound for those.
- `search_parts` accepts at most 5 filters, so one range question uses 2 of them.
- Comparison is on `data_numeric` (a float), so equality at a bound is subject to float
  rounding; use `gte` / `lte`, not `equals`, for bounds.

Native range support or a dedicated pair abstraction would need an approved design; none is
implemented.
