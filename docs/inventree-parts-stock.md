# InvenTree parts, parameters and stock: API contract

- **Target:** InvenTree 1.7.4, API 570.
- **Sources:**
  - the InvenTree source at tag `1.7.4`: `part/api.py`, `part/serializers.py`,
    `part/filters.py`, `part/models.py`, `common/api.py`, `common/serializers.py`,
    `common/models.py`, `common/filters.py`, `InvenTree/api.py`, `stock/api.py`,
    `stock/serializers.py`, `stock/models.py`, `stock/filters.py`, `stock/status_codes.py`;
  - the v570 OpenAPI schema.
- **Verification status:** source-verified and mock-tested, with fixtures validated against
  the v570 component schemas. §8 describes the bounded live-verification script.

## 1. Endpoints and endpoint verification records

All are GET, **protected** (they need a permit) and allowlisted with exactly the parameters
listed. Every list view mixes in `DataExportViewMixin`, which creates a `DataOutput` export
when the `export` query parameter is present, so `export` is never allowed. No other GET
side effect was found.

| Endpoint | View / serializer | Permission (role, view) | Allowed parameters | Ordering used |
|---|---|---|---|---|
| `/api/part/` | `PartList` (`ParameterListMixin`, `BulkUpdateMixin`, `DataExportViewMixin`) / `PartSerializer` | default classes; model `part_part`, so the `part` or `build` role | `limit`, `offset`, `ordering`, `search`, `IPN`, `category`, `cascade`, `active`, `path_detail`, plus names matching `parameter_<id>[_gt\|_gte\|_lt\|_lte\|_ne\|_icontains]` | `name,id` (`id` is unique) |
| `/api/part/{id}/` | `PartDetail` / `PartSerializer` | as above | `path_detail` | — |
| `/api/parameter/` | `ParameterList` / `ParameterSerializer` | `IsAuthenticatedOrReadScope`. The queryset is scoped to models the user may **view** (`check_user_permission`), so part parameters need the `part` view role. | `limit`, `offset`, `ordering`, `model_type` (`part.part` for part/category queries), `model_id`, `template` | With a fixed part, `template` (unique per part: `unique_together` model_type, model_id, template) |
| `/api/stock/` | `StockList` / `StockItemSerializer` | default classes; model `stock_stockitem`, so the `stock` or `build` role | `limit`, `offset`, `part`, `include_variants`, `in_stock`, `location_detail`, `path_detail` | **none unique**: `pk` is not an ordering field, and the default is part name, quantity, location. Multi-page results are marked `ordering_not_guaranteed`. |
| `/api/stock/location/` | `StockLocationList` / `LocationSerializer` | default classes; model `stock_stocklocation`, so the `stock_location` or `build` role | `limit`, `offset`, `ordering`, `parent`, `cascade`, `search`, `path_detail` | `tree_id,lft` (unique) |
| `/api/selection/{id}/` | `SelectionListDetail` / `SelectionListSerializer` | `IsStaffOrReadOnlyScope`: any authenticated user may read | none | — |
| `/api/parameter/template/{id}/` | `ParameterTemplateDetail` (`ParameterTemplateMixin`, `RetrieveUpdateDestroyAPI`) / `ParameterTemplateSerializer` | `IsStaffOrReadOnlyScope`, as for the list | none | — |

**Re-used without change:** `/api/part/category/parameters/` for the reverse
template lookup, now also requested without a category filter.

**Not added:**

- part/stock/location detail endpoints beyond `/api/part/{id}/`;
- `/api/selection/{id}/entry/`: the detail endpoint already embeds every entry;

**Endpoint verification record for `/api/parameter/template/{id}/`**, from InvenTree 1.7.4
`common/api.py`:

- **View:** `ParameterTemplateDetail` (`ParameterTemplateMixin`, `RetrieveUpdateDestroyAPI`).
  The mixin sets the queryset (`ParameterTemplate.objects.all()`), the serializer
  (`ParameterTemplateSerializer`) and `permission_classes = [IsStaffOrReadOnlyScope]`.
- **Side effects:** none. No `get_queryset` override, no export or output-options mixin,
  and no query parameters are allowed.
- **Not found:** an unknown id gives 404, reported as `[not_found]`.
- **Use:** requested only by `list_template_assignments`, and only when no assignment
  embeds the template.

Remaining excluded detail endpoints:

- `/api/stock/location/{id}/`: the location list with paths suffices, and no location
  detail tool is needed;
- the regex filters (`IPN_regex`, `name_regex`), which are a ReDoS and ambiguity risk.

## 2. Filter semantics (verified)

- **Parts.**
  - `category=X` with `cascade=true` includes subcategories; `cascade=false` means only X.
  - `IPN` is exact.
  - `search` covers name, description, IPN, revision, keywords, category name,
    `manufacturer_parts__MPN`, `supplier_parts__SKU` and tags. That makes it suitable for
    duplicate checks by MPN or SKU.
- **Stock.** `part=X` **includes variants by default** (`include_variants` defaults to
  `True` in `StockFilter.filter_part`). The tool always sends it explicitly, so an
  exact-part view never silently mixes in variant stock.
  - `in_stock=true` applies `StockItem.IN_STOCK_FILTER`.
- **Locations.** The same parent/cascade/top-level rules as categories
  (`StockLocationFilter`).
- **Parameters.** `model_type=part.part&model_id=X` returns the part's parameter instances.

## 3. Native parameter search

`PartList` includes `ParameterListMixin`, which calls `filter_parametric_data`
(`common/filters.py`).

- **Filter names.** `parameter_<template id>` means equals. `parameter_<id>_<op>` takes an
  operator from `gt`, `gte`, `lt`, `lte`, `ne` and `icontains`.
- **Numeric comparisons** run on `data_numeric`, with a tolerance range
  (`InvenTree.conversion.numeric_range`) to absorb floating-point conversion error.
- **Units.** For a template **with units**, a value that is not a plain number is converted
  into the template's units first, for example `100nF` against `F`. An unconvertible value
  returns *no* parts.
- **Checkboxes** match booleans exactly.
- **Text** matches `data` exactly, or with `icontains`.
- **Parts without the parameter** are excluded.
- **An unknown template id** raises `ValueError` upstream, and surfaces as `[upstream]`.

**Verdict.** The use case "capacitors ≥ 100 nF, ≥ 25 V, X7R, 0402" is supported natively in
one request:

```text
category=<capacitors>&parameter_<C>_gte=100nF&parameter_<V>_gte=25V&parameter_<diel>=X7R&parameter_<pkg>=0402
```

`search_parts` exposes this as structured input: up to 5 filters, each a template id, an
operator and a value. No free-form filter expression exists. The parameter names are
pattern-checked on the allowlist. Ranges over unit families and fuzzy text search are not
supported.

Limitations:

- The semantics depend on InvenTree's unit conversion and on `data_numeric` being populated.
  Values stored before units were set may lack it.
- A text "equals" is exact, and case-sensitive by database collation.

## 4. Parameter instances (verified)

- **Fields.** `Parameter`: `data` (text, max 500), `data_numeric` (a **float** computed by
  `calculate_numeric_value`, in the template's units when it has units, otherwise
  `float(data)`; NaN and infinity become null), `note`, and `template_detail`.
- **Checkboxes** store `data` as `"True"` or `"False"`, and `data_numeric` as 1 or 0.
- **Empty values exist** even though the model validator requires a length of at least 1:
  `copy_category_parameters` bulk-creates parameters from blank category defaults without
  validation. The v570 schema (`minLength: 1`) reflects only write validation.
- **Number-like text gets a numeric value.** InvenTree's own numeric parse can make text
  look numeric: package `"0402"` gets a `data_numeric` of 402. The tools report both values
  verbatim, and never re-parse or convert.
- **Comparison with the category** (`get_part_parameters`) uses the effective
  assignments (nearest category wins):
  - *absent* means an effective template with no parameter on the part;
  - *empty* means a parameter with empty `data`;
  - *not from category* means the template is not an effective assignment;
  - `copied_on_part_creation` is false for templates with uniqueness.

  Absent parameters are listed **only** when both retrievals are complete. They are category
  defaults, not requirements: InvenTree has no required-parameter concept.

## 5. Stock quantity semantics (verified)

**Part level** (`PartSerializer.annotate_queryset`):

| Output field | Upstream | Definition |
|---|---|---|
| `in_stock` | `in_stock` | Sum of `quantity` over this part's items matching `IN_STOCK_FILTER`: quantity > 0, `sales_order`, `belongs_to`, `customer` and `consumed_by` all null, `is_building` false, status in {OK 10, Attention 50, Damaged 55, Returned 85}. **It includes expired stock, damaged stock and stock in external locations.** |
| `variant_stock` | `variant_stock` | The same for variant parts. |
| `total_in_stock` | `total_in_stock` | `in_stock + variant_stock` |
| `external_stock` | `external_stock` | The part of `in_stock` in locations with `external=True`. |
| `allocated_to_build_orders`, `allocated_to_sales_orders` | same | Allocations to open orders. |
| `unallocated_stock` | `unallocated_stock` | `max(0, total_in_stock − SO allocations − BO allocations)`. **Transfer-order allocations are not subtracted** (source comment). It is not usable stock. |
| `on_order`, `in_production` | `ordering`, `building` | Open purchase-order quantity; quantity in open builds. |

**Item level** (`StockItemSerializer`):

- `quantity` is the item's quantity.
- `allocated` is **sales orders (open, not shipped) + transfer orders (open) + builds**.
  This differs from the part level, which ignores transfer orders. The tools never subtract
  item allocations from part figures, which would count allocations twice.
- `in_stock` is the `IN_STOCK_FILTER` result for the item.
- `status`, `serial`, `batch`, `expiry_date`, `expired` and `owner` are passed through.
- The location's `external` flag is not in the item payload; `list_stock_locations` reports
  it.

**Location level.** `items` counts **all** stock items in the subtree, of any status or
quantity. `sublocations` counts all descendants.

**Not provided** (needs verified rules): "usable", "available" or "local" stock. ADR-0010
keeps these deferred.

**Aggregates.** `get_part_stock.quantity_total_of_items` is the sum of the returned items'
quantities, given **only** for a complete, consistent retrieval. Otherwise it is null.
Variant items appear only with `include_variants=true`, each labelled by its `part_id`.

## 6. Decimal representation (ADR-0010)

- **Parsing.** JSON numbers are parsed as `Decimal` (`parse_float=Decimal`), so the exact
  number text survives, for example `734.250`, `1E-7` and `0.125`.
- **Output.** Quantities and numeric parameter values are published as positional decimal
  strings (`DecimalString`), with the exact schema
  `{"type": "string", "pattern": "^-?(0|[1-9][0-9]*)(\\.[0-9]+)?$"}`:
  - digits and trailing zeros are kept;
  - `-0` becomes `0`;
  - exponents beyond ±40 are rejected.
- **Unchanged.** Identifiers and counts stay integers.
- **Upstream precision is a limitation.** InvenTree serialises quantities as JSON floats, and
  `data_numeric` is a float field, so precision lost upstream cannot be recovered. It is
  documented, not hidden.
- **Bulk materials** work: fractional quantities such as `"0.125"` are tested end to end.

## 7. Selection lists

- `GET /api/selection/{id}/` returns `choices`, every entry (included by default), and
  `entry_count`.
- `get_selection_list` reports `complete = (number of returned entries == entry_count)`.
- Each entry has an id, value, label, description and active flag.

## 8. Live-verification script

- **Command:**

  ```powershell
  uv run python scripts/live_verification.py --env-file .env --group parts
  ```

- **One session of at most 20 upstream GETs**, enforced by the script's capped transport.
  The steps are:
  1. `get_server_info`;
  2. `search_parts` (5 active parts);
  3. `get_part`, `get_part_parameters` and `get_part_stock` for the first part;
  4. `list_stock_locations` (5);
  5. `list_parameter_templates` (20);
  6. `list_template_assignments` for the first template;
  7. `get_selection_list`, if a template uses a selection list.
- **Pass criteria:** no `[unexpected_response]`, and plausible completeness flags.
  `selection lists: NOT TESTED` is reported separately when none is found.
- **Output:** sanitised. Only pass or fail, error categories, counts and booleans are
  printed. Nothing is written. Inventory text, values and identifiers never appear.


## Parameter instance lookup

InvenTree 1.7.4 [ParameterFilter and ParameterList](https://github.com/inventree/InvenTree/blob/1.7.4/src/backend/InvenTree/common/api.py#L1253)
implement the integer template foreign-key filter and the existing model filters. The
DRF limit/offset envelope and permission scoping remain the same. The allowlist excludes
export and other output options. The list has no unique supported ordering across
multiple instances of a model, so cross-part pagination reports that limitation.

The parameter endpoint provides no category filter. The local tool resolves bounded part
membership through the existing native category/cascade filter on `/api/part/` (or the
part detail for one part) and intersects the upstream parameter window with it. Incomplete
part membership fails explicitly. This operation reads inventory without side effects.
