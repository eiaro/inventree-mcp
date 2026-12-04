# MCP tool specification

Local stdio and remote HTTP provide the same 50 read-only tools. Opt-in write mode
(`INVENTREE_MCP_WRITE_ENABLED=true`) adds eight plan/apply tools on either transport
(58 in total). Remote plans are isolated per authenticated client.

| Area | Tools |
|---|---|
| Diagnostics | `get_server_info` |
| Categories and parameters | `list_categories`, `get_category`, `get_category_parameters`, `list_parameter_templates` |
| Parameter audits | `list_template_assignments`, `list_template_assignments_batch`, `list_parameter_instances`, `get_selection_list`, `list_selection_lists` |
| Parts and stock | `search_parts`, `get_part`, `get_part_parameters`, `get_part_stock`, `list_stock_locations`, `get_stock_location`, `get_stock_item`, `list_stock_items`, `list_stock_history` |
| Part requirements and variants | `get_part_requirements`, `list_part_variants` |
| Part pricing and quantity breaks | `get_part_pricing`, `list_part_prices` |
| Manufacturers and suppliers | `list_companies`, `get_company`, `list_manufacturer_parts`, `get_manufacturer_part`, `list_supplier_parts`, `get_supplier_part`, `list_supplier_price_breaks` |
| Sourcing dependencies | `get_sourcing_dependencies` |
| Bills of materials | `list_bom_items`, `get_bom_item`, `where_used`, `list_bom_substitutes`, `get_bom_tree`, `calculate_material_requirements` |
| Purchase orders | `list_purchase_orders`, `get_purchase_order`, `list_purchase_order_lines`, `list_purchase_order_history`, `get_currencies` |
| Sales orders | `list_sales_orders`, `get_sales_order`, `list_sales_order_records` |
| Build orders | `list_build_orders`, `get_build_order`, `get_build_lines`, `list_build_allocations`, `list_build_stock` |
| Part and parameter-value writes (write mode) | `plan_create_part`, `plan_update_parts`, `plan_part_parameter_values`, `plan_parameter_changes` |
| Structure, sourcing, stock, BOM, pricing and order writes (write mode) | `plan_structure_changes` |
| Applying and verifying (write mode) | `apply_write_plan`, `apply_structure_plan`, `verify_write_outcome` |

Discovery tools are read-only. `apply_write_plan` also accepts structure plans; structure
deletions require `confirm_deletions=true`. `apply_structure_plan` remains available.

**Dependent writes.** Apply runs approved steps in order. Each successful step commits
in InvenTree. If a later step conflicts, fails or has an uncertain outcome, inspect the
per-step results and re-read InvenTree before planning any remaining writes. Earlier
steps may already have taken effect. A plan cannot refer to an ID created within the
same plan. Use separate plans when a later step needs that ID or depends on a deletion
to change its preconditions.
The read API contracts are in
[inventree-categories-parameters.md](inventree-categories-parameters.md) and
[inventree-parts-stock.md](inventree-parts-stock.md).

**Quantities and numeric parameter values** are **decimal strings** in positional notation
(ADR-0010), matching `^-?(0|[1-9][0-9]*)(\.[0-9]+)?$`, for example `"734.250"` or
`"0.0000001"`. Identifiers and counts are integers.

**Common to all tools:**

- **Strict input.** Unknown arguments, wrongly typed values and out-of-range values are
  rejected before any request (`additionalProperties: false`).
- **Bounds.** One operation budget per call: 60 s and 30 upstream requests, including any
  account-gate revalidation.
- **Annotations.** Discovery and planning tools are marked read-only; apply tools are marked
  destructive and non-idempotent.
- **Errors.** Fixed-text tool errors `[category] …`. `[permission]` means InvenTree
  refused the request. `[incompatible_version]` directs callers to `get_server_info`.
- **Inventory text** (names, descriptions, units, default values) is returned as data only.

**Pagination block `retrieval`** (list tools):

| Field | Meaning |
|---|---|
| `total_reported` | Upstream count |
| `returned` | Items in this result |
| `offset` | Offset of the first returned item |
| `next_offset` | Where to continue; null when nothing follows |
| `has_more` | More items follow |
| `complete` | Every matching item was retrieved without inconsistency |
| `incomplete_reasons` | `requested_limit`/`requested_offset` are the caller's own window; the others are limits or consistency problems |
| `consistency_warnings` | Fixed-text explanations |
| `requests_consumed` | Upstream requests used |

Never treat an incomplete result as an exact total.

## `get_server_info`

Checks reachability and API compatibility with a bounded `GET /api/`. It takes no
arguments. The result contains the reported server and API versions, minimum and verified
API versions, compatibility status, warnings and blocking reasons.
`ordinary_operations_allowed` indicates whether the reported API version is verified.
InvenTree checks the configured token's permissions on each inventory request.

A reachable server with an unsupported or unverifiable API produces a diagnostic finding.
A connection, TLS, deadline or exhausted retry failure produces a fixed-text tool error.

### Decimal values

The tool has no decimal-valued field.

## `list_categories`

**Purpose:** browse the part category hierarchy.

- **Inputs** (all optional):
  - `parent_id` (int ≥ 1);
  - `include_descendants` (bool, default false);
  - `search` (1–100 visible characters; searches name, description and path);
  - `limit` (1–100, default 50);
  - `offset` (0–100000).
- **Scope** (`scope` in the output):

  | `parent_id` | `include_descendants` | Scope |
  |---|---|---|
  | none | false | `top_level` |
  | none | true | `all` |
  | X | false | `children` (direct children of X) |
  | X | true | `descendants` (every category below X) |

  `search` filters within the scope.
- **Output:** `scope`, `parent` (ref), `search`, `categories` in tree order, and
  `retrieval`.
- **Category fields:**

  | Field | Meaning |
  |---|---|
  | `category_id` | Identifier |
  | `name`, `description` | As stored |
  | `parent_id` | Null for top level |
  | `category_path` | Names, root to self |
  | `category_path_ids` | Identifiers along the path |
  | `hierarchy_level` | 0 for top level |
  | `structural` | No parts directly in the category |
  | `part_count_including_subcategories` | Recursive: the category and every category below it |
  | `subcategory_count_all_levels` | Every descendant, not just direct children |
- **Requests:** 1, plus 1 when `parent_id` is given. The parent is checked first, and an
  unknown parent is `[not_found]`.

## `get_category`

- **Input:** `category_id` (required).
- **Output:** the category fields, plus `direct_subcategory_count` (derived from a count of
  direct children), `default_location_id` and `default_keywords`.
- **Not provided:** the number of parts *directly* in the category. InvenTree does not
  report it at this endpoint, and it is not fabricated.
- **Requests:** 2.

## `get_category_parameters`

- **Inputs:** `category_id` (required); `include_inherited` (bool, default true).
- **Output:** `category` (ref), `include_inherited`, `assignments`, `retrieval`. Assignments
  are sorted by template name, then from the nearest to the farthest category.
- **Assignment fields:**

  | Field | Meaning |
  |---|---|
  | `assignment_id` | Identifier of the assignment itself |
  | `template` | The full template definition, as below |
  | `default_value` | Text as stored; null if none |
  | `source_category` | Ref with path |
  | `inherited` | Assigned to an ancestor of the requested category |
  | `effective` | The nearest assignment of its template wins (InvenTree's rule); null if not determinable |
  | `applied_on_part_creation` | Effective and uniqueness `none`; null if not determinable |
- **Distinctions:** assignments are **not** parameter values of parts, and templates are
  **not** assignments.
- **Requests:** 1 for the category, plus 1 page of up to 250 assignments (at most 4 pages).
  A multi-page result is marked `ordering_not_guaranteed`, because the endpoint has no
  ordering.

## `list_parameter_templates`

- **Inputs** (all optional):
  - `search` (1–100 characters; searches name and description);
  - `model_type` (one of the v570 model types, e.g. `part.part`; returns templates for that
    model **plus** those without a model type);
  - `enabled` (bool);
  - `limit` (1–200, default 100);
  - `offset`.
- **Output:** `search`, `model_type`, `enabled`, `templates` ordered by (unique) name, and
  `retrieval`.
- **Template fields:**

  | Field | Meaning |
  |---|---|
  | `template_id` | Identifier |
  | `name` | Unique, case-insensitively |
  | `description` | As stored |
  | `units` | Null when none |
  | `checkbox` | A true/false parameter |
  | `choices` | Split exactly as InvenTree does |
  | `selection_list_id` | Its entries are not retrieved |
  | `enabled` | Disabled templates are kept but not in active use |
  | `model_type` | Null means every model type |
  | `uniqueness` | `none`, `model_type` or `global` |
- **No explicit data type:** InvenTree's flags are reported as they are, and nothing is
  inferred from names.
- **Requests:** 1.

**`get_parameter_template` is not provided.** The list already returns the complete
definition, from the same serializer the detail endpoint uses, and `get_category_parameters`
embeds the full definition of every assigned template.

### Example (synthetic data)

`get_category_parameters` with `{"category_id": 3}` returns 6 assignments. Two of them:

```json
{
  "assignment_id": 105,
  "template": {"template_id": 12, "name": "Package", "description": "", "units": null,
               "checkbox": false, "choices": ["0402", "0603", "0805", "1206"],
               "selection_list_id": null, "enabled": true, "model_type": null,
               "uniqueness": "none"},
  "default_value": "0402",
  "source_category": {"category_id": 3, "name": "Resistors",
                      "category_path": ["Electronics", "Passives", "Resistors"]},
  "inherited": false, "effective": true, "applied_on_part_creation": true
}
```

The second is the same template inherited from `Passives` (`assignment_id` 102, default
`"0603"`): `inherited: true`, `effective: false`, because the nearer assignment wins.

### Audit questions and how to answer them

| Question | How |
|---|---|
| The hierarchy | `list_categories` with `include_descendants: true`, paged |
| Empty categories | `part_count_including_subcategories == 0` |
| Categories with subcategories | `subcategory_count_all_levels > 0` |
| Categories without technical parameters | `get_category_parameters` per category: no assignments, or no non-inherited ones |
| Inherited vs direct parameters | The `inherited` and `effective` fields |
| Overlapping templates; inconsistent names or units | `list_parameter_templates`, comparing names, units and choices, which are reported verbatim |
| Which categories use a template | `list_template_assignments` |
| Parameters for, say, resistors | `get_category_parameters` for that category |


## `search_parts`

**Purpose:** find components, and check for duplicates before a future part creation.

- **Inputs** (all optional):
  - `search` (1–100 characters): name, description, IPN, revision, keywords, category name,
    MPN, supplier SKU and tags;
  - `ipn` (exact);
  - `category_id`, with `include_subcategories` (default true);
  - `active`;
  - `parameter_filters`: up to 5 filters, all of which must match. Each filter is
    `{template_id, operator: equals|not_equals|gt|gte|lt|lte|contains, value (1–100 characters)}`.
    The same template and operator may be used only once. These are InvenTree's native
    filters: values for a template with units are unit-converted (for example `"100nF"`);
    checkboxes are exact; text is exact or contains. Parts lacking the parameter are
    excluded.
  - `limit` (1–100, default 25) and `offset`.
- **Output:**

  | Field | Meaning |
  |---|---|
  | The inputs echoed | As applied |
  | `parameter_filters` | As sent to InvenTree, e.g. `parameter_11_gte=100nF` |
  | `parts` | Ordered by name, then id; see below |
  | `retrieval` | Pagination and completeness |

- **Part fields:**

  | Field | Meaning |
  |---|---|
  | `part_id`, `name`, `full_name`, `description`, `ipn`, `revision` | Identity |
  | `category` | Ref with path; null if none |
  | `units` | Units of measure |
  | `flags` | `active`, `assembly`, `component`, `purchaseable`, `salable`, `trackable`, `testable`, `virtual`, `is_template`, `locked` |
  | `total_in_stock`, `unallocated_stock` | Decimal strings; **not** usable stock |
- **Requests:** 1, plus 1 when `category_id` is given. An unknown category is
  `[not_found]`.

## `get_part`

- **Input:** `part_id`.
- **Output:** the part fields, plus `keywords`, `variant_of`, `minimum_stock`,
  `stock_item_count`, and `stock`.
- **`stock`:** `in_stock`, `variant_stock`, `total_in_stock`, `external_stock`,
  `allocated_to_build_orders`, `allocated_to_sales_orders`, `unallocated_stock`, `on_order`
  and `in_production`, all decimal strings, plus `definitions` (fixed text). See
  `docs/inventree-parts-stock.md` §5. None of these figures is "usable" or "available".
- **Not provided:** manufacturer and supplier references, because they are not part of the
  part serializer.
- **Requests:** 1.

## Part templates and variants

`search_parts` and `get_part` use the native requirements availability
for a template's `unallocated_stock`. The native calculation accounts for
allocations across the entire variant tree. The detail tool also reports
requirements-based build allocations and pending sales allocations for that
same tree. If a search uses its request budget, unchecked template availability
is null. Search pagination metadata describes which parts were retrieved.


`list_part_variants` is a read tool. Omit `template_id` to list templates.
Set it to list the template's direct variants, or set `include_descendants=true`
for every level below it. Rows report the immediate `variant_of` ID. Check the
retrieval metadata and request subsequent offsets as needed. `get_part` also
reports an individual part's immediate parent.

With writes enabled, use `plan_create_part` or `plan_update_parts`. Set
`is_template=true` to designate a template and set `variant_of` to a template
ID to attach a variant. An explicit null `variant_of` detaches it. Planning
checks the parent chain and rejects cycles and non-template parents. Apply checks
the chain again and verifies the stored relationship. Detach direct children
before clearing a template flag. Relationship changes can change the effective
BOM. They leave existing BOM records and physical stock in place.

- InvenTree stores parameter values per part. Use `get_part_parameters` and the
  existing parameter plans on the variant ID for variant-specific values.
  Category template assignments still follow native category inheritance.
- `list_bom_items` and BOM trees surface inherited rows through InvenTree. The
  assembly ID on a row identifies its owning part. Edit the original row to
  change an inherited row. InvenTree determines which rows descendants inherit.
- Read a variant's stock, native pricing and requirements using its own part ID.
  Supplier parts link to the exact purchased variant. Build lines permitting
  variants can use eligible variant stock. Sales allocations use native part
  relationships and stock validation.
- Use the existing `part_delete` plan to review dependencies and confirm permanent
  deletion. InvenTree clears direct children?s parent links when deleting a
  template. `stock_items` counts only stock on the deleted part.
  `retained_variant_stock_items` counts stock on descendants and is null if
  the necessary counts are unavailable. Native restrictions still apply.

## `get_part_requirements`

Read InvenTree's native requirements for one part by `part_id`. This tool
is available in read-only mode. It returns `not_found` for an unknown part.

- `total_stock` and `unallocated_stock` report native total and available stock.
  In this endpoint `unallocated_stock` comes from `Part.available_stock`.
- `can_build` reports buildable quantity from available components. `building`
  reports quantity in production and `scheduled_to_build` reports native scheduled quantity.
- `ordering` reports inbound quantity on purchase orders.
- `required_for_build_orders` and `required_for_sales_orders` report native demand
  for active orders. The corresponding `allocated_to_*_orders` fields report allocations.

Quantities are decimal strings preserving the digits returned by the API. Missing
or null values are returned as `null` and set `complete=false`. A returned zero
remains distinct from missing information. InvenTree does not return a net shortage
in this endpoint, so the tool supplies the native fields directly.

## `get_part_parameters`

- **Input:** `part_id`.
- **Output:**

  | Field | Meaning |
  |---|---|
  | `category` | Ref |
  | `parameters` | One per template; see below |
  | `comparison_complete` | Both retrievals were complete |
  | `absent_expected_parameters` | Effective category templates with no value; **null when the comparison is incomplete**. They are not mandatory requirements. |
  | `empty_parameter_ids` | Parameters with an empty stored value |
  | `parameters_not_from_category` | Null when category retrieval was incomplete |
  | `parameter_retrieval`, `category_assignment_retrieval` | Completeness of each retrieval |

- **Parameter fields:**

  | Field | Meaning |
  |---|---|
  | `parameter_id` | Identifier |
  | `template` | Full definition |
  | `stored_value` | The text exactly as stored |
  | `is_empty` | The stored value is empty |
  | `numeric_value` | InvenTree's own parsed value, as a decimal string in the template's units; null if not numeric |
  | `note` | As stored |
  | `from_category_configuration` | True, false, or null when not determinable |
- **No normalisation or unit conversion is performed.**
- **Requests:** 4 (part, parameters, category detail, assignments). The category
  requests are skipped when the part has no category.

## `get_part_stock`

- **Inputs:** `part_id`; `include_variants` (default **false**, always sent explicitly,
  because the upstream default is true); `in_stock_only` (default true); `limit` (1–100);
  `offset`.
- **Output:** `items`, `quantity_total_of_items`, `retrieval`.
  `quantity_total_of_items` is the sum of the item quantities, **only when retrieval is
  complete and consistent**, otherwise null. It is not usable stock.
- **Item fields:**

  | Field | Meaning |
  |---|---|
  | `stock_item_id`, `part_id` | Identifiers |
  | `quantity` | Decimal |
  | `allocated` | Decimal; includes sales, transfer and build allocations |
  | `in_stock` | InvenTree counts the item as in stock |
  | `status`, `status_code` | `ok`, `attention`, `damaged`, `destroyed`, `rejected`, `lost`, `quarantined` or `returned` |
  | `location_id`, `location_path` | Where the item is |
  | `serial`, `batch`, `expiry_date`, `expired`, `owner_id` | As stored |
- **Requests:** 2 (part check, one window). The stock list has no unique ordering, so a
  multi-page set is `ordering_not_guaranteed`.

## `list_stock_locations`

- **Inputs:** `parent_id`, `include_descendants`, `search`, `limit`, `offset`. The scopes
  are as for `list_categories`.
- **Location fields:**

  | Field | Meaning |
  |---|---|
  | `location_id`, `name`, `description`, `parent_id` | Identity |
  | `location_path`, `location_path_ids`, `hierarchy_level` | Position in the tree |
  | `structural` | Stock cannot be placed directly here |
  | `external` | An external location |
  | `stock_item_count_including_sublocations` | All items, of any status |
  | `sublocation_count_all_levels` | Every descendant |
- **No location-detail tool:** the list already provides every field.
- **Errors:** an unknown `parent_id` is `[invalid_input]`, because no location-detail
  endpoint is allowlisted to pre-check it.

## `list_template_assignments`

- **Input:** `template_id`.
- **Output:**
  - `template`: its definition, always (assigned or not). An unassigned template costs one
    extra request (`/api/parameter/template/{id}/`); an unknown `template_id` is
    `[not_found]`;
  - `direct_assignments`: each with `assignment_id`, `category_id`, `category_name`,
    `category_pathstring` (InvenTree's cached path text) and `default_value`;
  - `assigned_anywhere`: **false only after a complete scan**, null when the scan was
    incomplete;
  - `retrieval`, which describes the scanned assignment collection.
- **Effective inherited usage:** every subcategory of an assigned category inherits the
  template. Enumerate them with `list_categories`.
- **Scan:** the whole collection, in pages of 1000 (up to 3000), filtered locally, because
  InvenTree cannot filter by template.

## `get_selection_list`

- **Input:** `selection_list_id`, from a template's `selection_list_id`.
- **Output:** `name`, `description`, `active`, `locked`, `entry_count`, and `entries`
  (`entry_id`, `value`, `label`, `description`, `active`), plus `complete`, which is true
  when every reported entry was returned.
- **Requests:** 1.

### Example (synthetic data)

`get_part_parameters` with `{"part_id": 202}` (a ceramic capacitor):

- `Capacitance`: `stored_value` `"100nF"`, `numeric_value` `"0.0000001"`, from upstream JSON
  `1E-7`, units `F`.
- `Package`: `stored_value` `"0402"`, `numeric_value` `"402.0"`, InvenTree's own parse.
- `absent_expected_parameters`: `Tolerance` (inherited from Passives) and `Serial code`
  (`copied_on_part_creation: false`).
- `empty_parameter_ids`: `[505]` (RoHS).
- `parameters_not_from_category`: `[506]`.

`get_part_stock` with `{"part_id": 203}` (bulk filament, units `g`): quantities `"734.250"`,
`"0.125"` and `"0.001"`; `quantity_total_of_items` `"734.376"`.

## Structure management

`list_selection_lists` is available with or without writes enabled. It
accepts `limit` (1-100, default 50) and `offset` (default 0), lists IDs, names, descriptions,
flags and entry counts in name order, and reports pagination via `retrieval`. Use
`get_selection_list` for the actual entries.

With `INVENTREE_MCP_WRITE_ENABLED=true`, call `plan_structure_changes` with an ordered
`changes` array of 1-10 items. Each item has an `action` and the arguments below. Omitted
update fields are preserved. Use `null` for a root category, an unrestricted template model
type or a cleared selection-list link, and an empty string to clear a default or choices.

| Action | Arguments |
|---|---|
| `category_create` / `category_update` | `fields` / `object_id` and `changes`, with `name`, `description`, `parent`, `structural`. Create requires `name`. Updating `parent` moves the category. |
| `template_create` / `template_update` | `fields` / `object_id` and `changes`, with `name`, `description`, `units`, `choices` (comma-separated), `checkbox`, `selectionlist`, `enabled`, `unique` (0 none, 1 per model, 2 global), `model_type` (`app.model` or null). Create requires `name`. |
| `assignment_create` | `fields` with `category`, `template`, optional `default_value`. |
| `assignment_update` | Assignment `object_id` from `get_category_parameters`, with `changes.default_value`. |
| `selection_list_create` / `selection_list_update` | `fields` / `object_id` and `changes`, with `name`, `description`, `active`, `locked`. Create requires `name`. InvenTree blocks editing an already locked list. |
| `selection_entry_create` / `selection_entry_update` | `list_id` and `fields` / `list_id`, entry `object_id` and `changes`, with `value`, `label`, `description`, `active`. Create requires `value` and `label`. |
| `category_delete`, `template_delete`, `assignment_delete`, `selection_entry_delete` | `object_id` and, for an entry, its `list_id`. |

Example move to the root and clear an assignment default in one batch

```json
{
  "changes": [
    {"action": "category_update", "object_id": 12, "changes": {"parent": null}},
    {"action": "assignment_update", "object_id": 31, "changes": {"default_value": ""}}
  ]
}
```

Review the plan summary and obtain one approval covering the batch. Call
`apply_structure_plan` or `apply_write_plan` with its `plan_id` and `digest`. If
`requires_delete_approval` is true, the user must explicitly approve the deletions and the call must set
`confirm_deletions=true`. Category deletion preserves parts and child categories by
reparenting them and removes category assignments. Template deletion can cascade to linked
values and assignments.

Plans expire after 10 minutes and apply once. Existing targets appear at most once per
batch. Every ID refers to an existing object, so operations that need the ID produced by
a create use a later plan. Apply rereads existing targets immediately before their step
and stops at the first conflict or unsuccessful operation. Earlier successes persist.
`created`, `updated` and `deleted` report HTTP outcomes. Inspect InvenTree before
retrying an `unknown` step. State checks and mutations are separate requests, and may
race with other writers. Entries on lists above the response-size limit cannot be compared
through the list detail.

Both apply tools report structure outcomes with `action`, `object_id`, HTTP status and
safe diagnostics. Category, parameter template and category parameter assignment changes, as well as
company and sourcing changes, are read back once from their detail endpoint and report
`verified`:
- `true` when the stored fields equal those sent, or when a deleted object is confirmed
  absent (HTTP 404);
- `false` on a mismatch, or when a deleted object still exists;
- `null` when the read-back failed or was inconclusive (a read error is never taken as
  absence).

A plan with an unverified step is not `completed`. `apply_write_plan` then reports
`verification_unavailable: true` for a `null` result. The read-back never resends the
mutation. Selection list and selection entry changes are not read back.

## Part and parameter-value writes

With write mode enabled, `plan_create_part` accepts part fields and reports possible
duplicates; `plan_update_parts` plans changes to up to eight existing parts.
`plan_part_parameter_values` plans creation of up to ten values on one part, while
`plan_parameter_changes` plans up to eight set or remove operations on at most four parts.
Set creates a missing value or updates an existing one; remove deletes a value.

Review the complete summary, including duplicates and removals, and approve it before
calling `apply_write_plan` with the plan ID and digest. Plans expire after ten minutes
and apply once. Apply checks the planned state, stops at the first conflict or failure,
and reads successful part and value changes back. A successful mutation remains reported
as such if read-back fails; inspect InvenTree before retrying an `unknown` outcome.

A created part's step reports its `ipn` as read back. InvenTree 1.7.4 core never generates
IPNs, but an event plugin (such as the IPN generator) may assign one in the background
worker after a part is created with no or an empty IPN. Such a part is verified on the
requested fields, not on the IPN. If it has no IPN at read-back, it is re-read at most twice,
one second apart, within the operation deadline. If it still has none, the step reports
`ipn_pending: true`. The creation itself remains `verified` and `completed`, because
InvenTree may simply not generate IPNs. Call `verify_write_outcome` later to read the final
`ipn` without sending anything again. Without automatic generation the part stays pending
until the one-hour retention ends. A requested IPN is verified as before and never re-read.

These contracts were exercised extensively against a live InvenTree; individual mutation
contracts may still lack endpoint-specific live verification. See
[security.md](security.md#122-part-and-parameter-value-mutations).

To permanently delete an inactive part, call `plan_structure_changes` with
`{"action": "part_delete", "object_id": 123}` in `changes`. The plan shows the part's
identity, parent variant and InvenTree's reported counts for stock, BOM and where-used
links, child variants, sourcing records, purchase and sales order lines, and builds.
Null counts are unavailable. Counts are read from bounded first pages, and indirect
dependencies are only partially checked. InvenTree may cascade deletions or clear
references, and its native restrictions still apply.

Obtain explicit deletion approval, then use `apply_structure_plan` or `apply_write_plan`
with `confirm_deletions=true`. Apply rechecks the snapshot and sends one native DELETE.
A step is verified only when a subsequent part detail read confirms absence.


## Direct parameter instance and batch assignment queries

`list_parameter_instances` accepts at least one of `template_id`, `part_id` and
`category_id`. Set `include_descendants=true` with a category to include its subtree.
The response includes the parameter, model, part and template IDs, stored text, and
numeric value as a decimal string. Non-part models have a null part ID.

Use a template alone with `limit=1` and `offset=0` to check for instances across every
model type visible to the service account. `has_matching_instances=false` means the
complete visible result was empty. Check assignments separately with
`list_template_assignments` or `list_template_assignments_batch`. The batch tool accepts
1-10 distinct template IDs and shares one category assignment scan across them.

For category queries, the part membership scan is bounded to 1,000 parts. The returned
`retrieval` describes upstream parameter rows before category filtering. A page may
contain no category matches even when it has a next offset. Cross-part ordering is
unverified by the upstream contract, so such pagination cannot prove absence across
multiple pages.

Write results include the failed action and target, the upstream HTTP status when known,
and diagnostics for recognized error messages and staff-only endpoints. Arbitrary
upstream messages are suppressed because they may echo submitted or sensitive values.

## Manufacturers and suppliers

Read tools are always available; changes need `INVENTREE_MCP_WRITE_ENABLED=true`.
Endpoints and fields follow the InvenTree API v570 schema: `/api/company/`,
`/api/company/part/manufacturer/` (manufacturer parts) and `/api/company/part/` (supplier
parts). Lists accept `search` plus exact filters; related objects are identifiers. Upstream
offers no unique ordering key, so a window is never reported as complete unless it covers
every match. Datasheets are attachments in InvenTree 1.x, not a field; `link` is the product
link.

Additional `plan_structure_changes` actions (at most 6 per plan; apply with
`apply_structure_plan` or `apply_write_plan`; deletions need `confirm_deletions=true`):

| Action | Arguments |
|---|---|
| `company_create` | `fields`: `name`, and at least one of `is_customer`, `is_manufacturer` or `is_supplier`; optional `description`, `website`, `link`, `active` |
| `company_update` | `object_id`, `changes` (same fields) |
| `company_delete` | `object_id` of an inactive company (at most two per plan) |
| `manufacturer_part_create` | `fields`: `part`, `manufacturer`, `MPN`; optional `description`, `link` |
| `manufacturer_part_update` / `_delete` | `object_id`, `changes` / none |
| `supplier_part_create` | `fields`: `part`, `supplier`, `SKU`; optional `manufacturer_part` (must belong to the same part), `description`, `link`, `active` |
| `supplier_part_update` / `_delete` | `object_id`, `changes` / none |
| `supplier_price_break_create` | `fields`: `part` (supplier part id), `quantity`, `price` (nonnegative decimal string), `price_currency` |
| `supplier_price_break_update` / `_delete` | `object_id`, `changes` (`quantity`, `price`, `price_currency`) / none |

`list_supplier_price_breaks` (`supplier_part_id`, `limit`, `offset`) returns the native price
breaks of one supplier part: `price_break_id`, `quantity`, `price` and `currency` as stored by
InvenTree, plus `updated`. Quantities and prices are decimal strings; a null price means no
price, unlike `"0"`. No price calculation or currency conversion is performed. Planning
refuses quantities below 1 or with more than 5 decimal places, prices that are negative or
have more than 6 decimal places or cannot be verified after InvenTree's floating-point
serialization, currencies not enabled in InvenTree (`CURRENCY_CODES`), and
a quantity that the supplier part already has (compared numerically, also within the plan).
Creation requires a price. Updates can omit it when the record already has a price. Explicit null prices are refused on both
operations because InvenTree model validation requires a nonblank price. Legacy null values
remain visible in reads. Replace a threshold by updating its price break, or delete and recreate it in separate plans.

Planning checks that the part exists, that the company has the manufacturer or supplier role,
and that the MPN (per manufacturer), SKU (per supplier) and company name are not already used.
Company creation includes the explicit defaults `active=true`, `is_customer=false`,
`is_manufacturer=false`, `is_supplier=false`, and empty description, website and link.
The approved plan and read-back include these defaults. Company reads expose all three roles.
Updates change only supplied fields. Null and empty descriptions and links are equivalent.
Apply compares the stored snapshot first, then reads each change back (`verified`). A plan
cannot refer to an object created in the same plan. Part pricing and BOM costs are not changed.
Deleting a manufacturer part also deletes linked supplier parts; deleting a supplier part
deletes its price breaks and clears its links from stock items and purchase order lines.
Other dependencies are not comprehensively established and may have additional consequences.

To permanently delete a company, deactivate it first, then plan
`{"action": "company_delete", "object_id": 123}`. The plan shows the company snapshot
(including `is_customer`) and InvenTree's reported counts for `manufacturer_parts`,
`supplier_parts`, `supplier_price_breaks`, `contacts`, `addresses`, `purchase_orders`,
`sales_orders`, `return_orders` and `customer_stock_items`. InvenTree deletes contacts,
addresses, manufacturer parts, supplier parts and their price breaks, and clears the company
on purchase orders, sales orders and customer stock items. Return order handling is
unverified. A null count is unavailable: its lookup failed, or InvenTree filters it only for
companies with the matching manufacturer, supplier or customer role. The summary then
states that the dependency information is incomplete. Indirect links (such as stock and
order lines that use deleted supplier parts) are not counted. Nothing dependent is deleted
by this server; InvenTree's native behaviour and restrictions apply.

Obtain explicit deletion approval, then apply with `confirm_deletions=true`. Apply rechecks
the snapshot and counts (a change is a `conflict`), sends one native DELETE, and reports
`verified: true` only when a subsequent company detail read returns 404.

## Stock management

The server offers `get_stock_location(location_id)`, `get_stock_item(stock_item_id)`,
`list_stock_items` and `list_stock_history(stock_item_id)`. Existing
`list_stock_locations` and `get_part_stock` remain available. To browse inventory in a
location, pass `location_id` and optionally `include_descendants=true` to
`list_stock_items`. It also accepts `search`, `part_id` (exact part), `category_id`
(including part subcategories), `status_code`, `in_stock`, `limit` and `offset`.
Stock detail and lists expose quantity, allocated quantity and `available` (quantity
less allocations, floored at zero). Use the separate status and location fields to
assess suitability. InvenTree supplies the history events, quantity and location changes,
and visible reference IDs. Optional `event_type` narrows history; results depend on audit
settings and retention. List pages expose InvenTree's ordering limitations through
`retrieval`.

With write mode enabled, send up to five stock changes to `plan_structure_changes`.
Use `apply_write_plan` or `apply_structure_plan` with the returned plan ID and digest
after user approval. Stock location and stock item deletion require `confirm_deletions=true`.

| Action | Arguments |
|---|---|
| `stock_location_create` | `fields` with required `name`, optional `description`, `parent`, `structural`, `external`. |
| `stock_location_update` | Location `object_id` and `changes` using the same fields. Set `parent` to null to move to root. |
| `stock_location_delete` | Location `object_id`. The location must have no stock or child locations. |
| `stock_item_create` | `fields` with `part`, `location`, `quantity`, and optional metadata listed below. Creates one bulk item. |
| `stock_item_update` | Stock item `object_id` and `changes` with `batch`, `packaging`, `expiry_date` or `delete_on_deplete`. |
| `stock_add`, `stock_remove`, `stock_count` | Stock item `object_id`, decimal-string `quantity`, optional `notes`. Count takes the reconciled balance and allows zero when the item can be retained. |
| `stock_transfer` | Stock item `object_id`, destination `location`, decimal-string `quantity`, optional `notes`. A partial transfer splits the item; automatic merging is disabled. |
| `stock_change_status` | Stock item `object_id`, one of built-in status codes 10/50/55/60/65/70/75/85, optional `note`. |
| `stock_item_delete` | Stock item `object_id`. Refused for serialized items, items with allocations, installed or child items, and items linked to sales orders, customers, installation or production. Consumed stock (`consumed_by` set) is eligible. |

Quantities use up to 10 integer digits and five fractional digits. Removal and partial
transfer are limited to unallocated quantity. InvenTree supports moving a full item with
its allocations. Counts must cover allocations. Whole-item transfers and unchanged
counts are available for existing serialized stock. The tools refuse operations that
could delete a stock item through `delete_on_deplete`.
Items created here are sent `delete_on_deplete=false` unless set, so depletion keeps them;
use `stock_item_delete` to remove them. InvenTree also skips depletion deletion when the
item has allocations, installed items or sales links.

`stock_item_delete` uses the native `DELETE /api/stock/{id}/`, which does not apply
InvenTree's own deletion checks, so the plan enforces them. The plan snapshot records the
checked dependencies (`allocated`, `installed_items`, `child_items`, links). It also lists
`unverified_dependencies`: tracking history, test results, return order lines, closed order
allocations and attachments. The stock detail endpoint cannot count these, and InvenTree
deletes them with the item. Success is verified by a not-found readback.

Consumed stock (`consumed_by` set by a build order) can be deleted; every other stock action
still refuses it. InvenTree 1.7.4 deletes it natively. The build line's consumed quantity is
stored on the line, so it does not change, but the item no longer appears in the build's
consumed stock (`list_build_stock`), and its tracking history is deleted. The plan snapshot
shows `consumed_by`, `parent` and `child_items`, and the summary states these consequences.
Consumed items installed into a build output (`belongs_to`), still allocated, or with child
items remain refused. Each refusal names the blocking link. InvenTree re-links child items to
the deleted item's parent, so items with children are not deleted here.

Apply checks source state and destination before each write and stops if a stock
success cannot be verified. Confirmed writes keep their HTTP outcome, with observed
`stock` and, for a unique verified split, `transferred_stock`. The source item can be
verified even when split attribution is unavailable. The read/compare check and mutation
are separate REST requests. Empty-location deletion sets both cascade flags to false so
a concurrent arrival is preserved by InvenTree's reparenting behavior. Split attribution
requires a complete destination-child lookup of up to 100 rows.

## Bills of materials

Read tools are always available; changes need `INVENTREE_MCP_WRITE_ENABLED=true`.
Source: InvenTree API v570 (`/api/bom/`, `/api/bom/{id}/`, `/api/bom/substitute/`).
One request returns a whole BOM level with component details (`sub_part_detail`), so no
per-part requests are made. The BOM list has no unique ordering key: a window is complete only
if it covers every item. `where_used` uses InvenTree's `uses` filter, which also matches
variant, template and substitute relations; those rows are `relation: related`.

`get_bom_tree` is bounded (depth 1-6, at most 20 assemblies read), reports cycles instead of
following them and says whether it is `complete`.

`calculate_material_requirements` (read-only) returns per-component required quantity
(`quantity x piece_count x build quantity`, plus attrition percent and setup quantity, rounded
up to the rounding multiple: this tool's reading of those fields; InvenTree's build calculation
is authoritative), aggregated per component and kind. Items are `mandatory`, `optional` or
`consumable`; a child of a non-mandatory sub-assembly inherits that kind. Stock is InvenTree's
`available_stock` per item (in stock less allocations to builds and sales orders); variant and
substitute stock are shown separately (`shortage_with_alternates` counts them and may double
count). Multilevel expands sub-assemblies assumed built from components; with
`use_subassembly_stock` their available stock is subtracted first. The `assessment` covers
mandatory items only for populated assembly BOMs and reports `shortages_found`,
`no_shortages_in_available_stock` or `insufficient_information`. It reports `not_an_assembly`
for a non-assembly part and `no_bom` for an assembly whose BOM was fully read and found empty.
`complete` describes whether the traversal finished. A complete traversal can still yield
`insufficient_information` when mandatory stock is unknown. The assessment does not establish
manufacturing readiness because it omits expiry, status, location, reservations by other plans,
purchasing and lead times.

`plan_structure_changes` actions (at most 8 BOM changes per plan; deletions need
`confirm_deletions=true`):

| Action | Arguments |
|---|---|
| `bom_item_create` | `fields`: `part` (assembly), `sub_part`, `quantity` (decimal string); optional `piece_count`, `reference`, `note`, `optional`, `consumable`, `allow_variants`, `inherited`, `setup_quantity`, `attrition`, `rounding_multiple` |
| `bom_item_update` / `_delete` | `object_id`, `changes` (same fields except `part`) / none |
| `bom_substitute_create` | `fields`: `bom_item`, `part` |
| `bom_substitute_update` / `_delete` | `object_id`, `changes`: `part` / none |

Planning requires the parent to be an assembly and unlocked and the component to be a
component (flags are never changed), refuses duplicates, self-containment and cycles (checked
with the where-used filter, so it errs towards refusing; refused if too deep to check) and bad
quantities. BOM validation (`validated`) is never written. A plan cannot refer to an object
created in the same plan.

BOM item deletion plans list active and historical build orders with build lines linked
directly to the item. The lookup reports up to 25 orders per group at plan time and flags
incomplete results. InvenTree deletes linked build lines and their allocations with the BOM
item, which can leave historical orders with empty build lines. Other consequences are unknown.

## Part pricing

`get_part_pricing(part_id)` returns InvenTree's cached BOM costs, purchase
history costs, internal costs, supplier and variant ranges, overall costs, sale
price ranges and sale history. It includes the calculation currency,
`updated` and `scheduled_for_update`. Price break writes can take time to appear
in these ranges because InvenTree recalculates them in the background.

`list_part_prices(part_id, kind, limit, offset)` lists internal or sale
price breaks (`kind` is `internal` or `sale`). Each record has its own ID,
quantity threshold, unit price and currency. The result includes retrieval
metadata. Both reads use decimal strings for amounts and distinguish an
explicit zero from a missing value (`null`).

With writes enabled, use `plan_structure_changes` with
`internal_price_create`, `internal_price_update`, `internal_price_delete`,
`sale_price_create`, `sale_price_update` or `sale_price_delete`.
Creation takes `fields` with `part`, `quantity`, `price` and
`price_currency`. Updates take the price break `object_id` and
`changes` with any of `quantity`, `price` or `price_currency`. Setting
price to `null` clears it. The native quantity threshold is at least 1
with up to five fractional digits. The unit price is nonnegative with up
to six fractional digits, and the currency must be enabled in InvenTree.
Apply the approved plan with `apply_structure_plan`. Deletion takes the
price break `object_id` and requires `confirm_deletions=true` at apply.
MCP reads back creates and updates and checks for confirmed absence after deletion.

InvenTree 1.7.4 encodes monetary responses as floating-point numbers. MCP
preserves the decimal digits delivered by the API and rejects write amounts
that would lose digits or could be confused with an adjacent six-place amount.

## Sales order management

The read tools are available in read-only mode.

- `list_sales_orders` filters by search text, customer and native status. A
  customer filter requires a company with `is_customer=true`.
- `get_sales_order` returns the order, customer, native total and order currency.
- `list_sales_order_records` retrieves `lines`, `allocations`, `shipments` or
  `history` for one order. Use `retrieval` to check completeness before using a
  page for decisions. Line quantities, shipped amounts, allocation quantities
  and monetary amounts are decimal strings. Line `total_price` is null when the
  endpoint does not supply it, as in InvenTree 1.7.4. Use `get_part_requirements` for
  native part demand across orders.

With write mode enabled, plan one or more actions through
`plan_structure_changes` and apply the approved plan with
`apply_structure_plan`. Creates take `fields`, updates take
`object_id` and `changes`, and other actions take `object_id`.

| Actions | Inputs and behavior |
|---|---|
| `sales_order_create`, `sales_order_update` | Create with `customer` and optional `order_currency`. Set `description`, `customer_reference` and `target_date` on create or update. |
| `sales_line_create`, `sales_line_update` | Create with `order`, salable `part` and positive decimal `quantity`. Set `quantity`, `reference`, `target_date`, `sale_price` and `sale_price_currency`. |
| `sales_shipment_create`, `sales_shipment_update` | Create with `order` and shipment `reference`. Manage `tracking_number` and `delivery_date`. |
| `sales_order_allocate` | The order ID and `fields` containing `shipment` and one `items` entry with `line_item`, `stock_item` and decimal `quantity`. The line and shipment must belong to that order. |
| `sales_allocation_delete` | Unallocate by allocation ID before shipping. |
| `sales_shipment_ship` | Ship the allocations in one shipment. Use multiple shipments for partial deliveries. If InvenTree requires a shipment check, complete that check in InvenTree first. |
| `sales_order_issue`, `sales_order_hold`, `sales_order_cancel`, `sales_order_complete` | Use the native status transitions. Completion requires finished shipments and fulfilled non-virtual lines. Depending on InvenTree settings, completion can first mark the order shipped. Cancellation removes native allocations. |
| `sales_line_delete`, `sales_shipment_delete`, `sales_order_delete` | Delete unshipped, unallocated lines or empty shipments. Pending or cancelled orders can be deleted with their dependent lines, extra lines, allocations and shipments. The plan lists the affected records. Shipped stock remains with the customer and loses its order link. |

Prices use InvenTree currencies and native totals. Planning rejects amounts that
cannot be distinguished after the API's floating-point serialization. Quantities
must cover existing shipped and allocated quantities. All deletions and order
cancellation require `confirm_deletions=true`.

If shipping returns `verification_pending=true`, call `verify_write_outcome`
with the original plan ID and digest to check the shipment date and shipped line
quantities. Use that read-only check while the task is pending. A write with an
uncertain result is never automatically retried.

## Purchase order management

The server offers `list_purchase_orders`, `get_purchase_order`,
`list_purchase_order_lines` and `list_purchase_order_history`. Search orders by text,
supplier, status or internal part. Browse lines by order and optional internal part.
Line balances are in supplier pack units. Use `list_stock_items(purchase_order_id=...)`
for received stock and `list_stock_history` for individual stock events. Purchase order
history shows retained audit events on the order itself.

With write mode enabled, pass up to four purchasing actions to
`plan_structure_changes` and apply the approved plan with `apply_write_plan` or
`apply_structure_plan`.

| Action | Arguments |
|---|---|
| `purchase_order_create` | `fields.supplier`, with optional `description`, `supplier_reference`, `target_date` and `destination`. InvenTree generates the reference. |
| `purchase_order_update` | Order `object_id` and `changes` using the optional header fields above. |
| `purchase_order_delete` | Order `object_id`. Permanently deletes the order. Apply requires `confirm_deletions=true`. |
| `purchase_line_create` | `fields` with `order`, supplier-part ID `part`, ordered `quantity`, and optional `reference`, `target_date`, `destination`, `purchase_price`, `purchase_price_currency`. |
| `purchase_line_update` | Line `object_id` and `changes` with any of `quantity`, `reference`, `target_date`, `destination`, `purchase_price` (`null` clears it), `purchase_price_currency`. |
| `purchase_line_delete` | Line `object_id` with zero receipts. Apply requires `confirm_deletions=true`. |
| `purchase_order_issue`, `purchase_order_hold`, `purchase_order_cancel`, `purchase_order_complete` | Order `object_id`. Completion requires all lines to be received. |
| `purchase_order_receive` | Placed order `object_id`, `line_id`, destination `location`, receipt `quantity`, optional `batch_code`. |

Order deletion removes its item and extra lines, including their recorded received
quantities. Linked stock remains, with its purchase order reference cleared. The plan
shows up to 25 IDs per dependency group and received quantities in `line_id:quantity`
format. Empty strings mean the lookup returned no matches in the preview and `null`
means the lookup was unavailable. Check each group's completeness flag. Other links,
including attachments, parameters and audit history, are unverified.
The native whole-order DELETE has no status gate. InvenTree still enforces its
permission and integrity rules. Apply rechecks the preview and verifies deletion
with a subsequent detail GET that confirms absence.

Pricing uses InvenTree's native fields. `purchase_price` is the unit price per supplier pack,
sent as a non-negative decimal string with at most 13 integer digits and six fractional digits.
`purchase_price_currency` must be one of InvenTree's supported currency codes. Planning and
apply both read the live `CURRENCY_CODES` setting and refuse any other code before mutation.
InvenTree 1.7.4 answers an unknown code with HTTP 500 instead of a validation error.
Line creation always sends `auto_pricing=false`. A price-only update must keep the line's
currency, otherwise the result is reported as unverified.

`get_currencies` reports the live supported codes separately from InvenTree's base currency
and the currencies that currently have exchange rates (`exchange_rates`, with
`rates_updated`). A code can be supported without having a rate.

Lines report `unit_price`, `currency` and InvenTree's line `total_price`. Orders report
InvenTree's `total_price` and `order_currency`. A `null` order currency means InvenTree uses
the supplier's currency or the default currency. Use `unit_price` to tell unpriced lines
(`null`) from zero-priced lines (`"0"`). Totals follow InvenTree 1.7.4 behaviour:

- A line total is `null` both for an unpriced line and for a zero unit price, because
  InvenTree computes no total for a zero price. Line totals include any line discount.
- The order total skips unpriced and zero-priced lines and is converted to the order
  currency. It is `null` when a needed exchange rate is missing.

Write results report `unit_price`, `currency`, `line_total`, `order_total` and
`order_currency` as read back from InvenTree. No prices, totals or conversions are
calculated locally.

Send quantities as positional decimal strings (at most five fractional digits). Receipt
quantities cannot exceed the outstanding balance. One receipt action handles one bulk
line, with partial deliveries supported. The result includes observed order status,
line quantities and received stock quantities and locations. InvenTree may auto-complete
orders when all lines are received. Serialized and build-linked receipt workflows are
outside this contract. An acknowledged mutation remains acknowledged when verification
fails, and the remaining plan stops. Inspect InvenTree before retrying an unknown result.

## Sourcing dependency discovery

Use `get_sourcing_dependencies(kind, object_id)` for a `company`,
`manufacturer_part` or `supplier_part`. The tool works with write mode disabled.
The report shows IDs for related records, available counts, completeness, and parent IDs
such as a supplier part's internal part, supplier and manufacturer part.

| Target | Relationships queried |
|---|---|
| Company | Its manufacturer parts, directly supplied parts, purchase orders as supplier, stock through supplier parts or the linked manufacturer, supplier price breaks, contacts and addresses. |
| Manufacturer part | Supplier parts that point to it and stock linked through those parts. Follow those supplier-part reports for purchasing and price breaks. |
| Supplier part | Matching purchase orders and lines, stock of any status and supplier price breaks. |
| All targets | Direct attachment IDs and attachment, note and parameter counts. |

Each group reports `present`, `absent`, `partial`, `inaccessible` or `unknown`.
Only `absent` indicates confirmed zero in the queried scope. A forbidden or
unsuccessful read does not erase results from other groups. Attachment listings can be
permission-filtered, so the report compares them with the instance count. An unconfirmed
empty note count remains unknown. Follow `retrieval.next_offset` with the same target,
`relationship` and `offset` to page one group. Non-unique upstream ordering can
limit completeness across pages.

Review the explicit `unqueried` entries for purchasing through related supplier parts,
receiving-company and customer roles. To investigate company purchase lines, inspect the
listed purchase orders or individual supplier parts. Consolidation requires checking those
relationships as well as the reported groups.

In the 1.7.4 models, deleting a manufacturer part can cascade to linked supplier parts.
Purchase lines and stock items retain their records but lose the supplier-part link when it
is deleted. Supplier price breaks cascade with their supplier part. Direct attachment
cleanup is handled by the model's deletion method. Company contacts and addresses cascade
when their company is deleted. This tool only reports dependencies.

## Build orders

Read tools are always available; changes need `INVENTREE_MCP_WRITE_ENABLED=true`.
Sources: InvenTree 1.7.4 `build/api.py`, `build/serializers.py`, `build/models.py`
and the API v570 schema. InvenTree's own build calculations and validation are authoritative.
Build lists have no unique ordering key: a window is complete only if it covers every match.

Reads:

- `list_build_orders` (search, assembly, status, outstanding, overdue) and `get_build_order`.
- `get_build_lines`: the components a build requires with InvenTree's required, allocated and
  consumed quantities and its available, variant, substitute, external and on-order figures.
  `unallocated` (required - allocated - consumed) and `shortfall` (unallocated - available
  stock) are derived and labelled. The summary keeps mandatory, optional and consumable lines
  apart; its `assessment` (`shortages_found`, `no_shortages_in_available_stock`,
  `insufficient_information`) covers mandatory untracked lines only and is never a statement
  that the build can be completed (`caveats`). Empty build lines yield
  `insufficient_information`.
- `list_build_allocations` (stock allocated to the build or one line) and `list_build_stock`
  (`outputs`: stock produced by the build, in production or completed; `consumed`).

`plan_structure_changes` actions (at most 2 build changes per plan, each on a different build
order; a plan applies one action per build):

| Action | Arguments | Native endpoint |
|---|---|---|
| `build_create` | `fields`: `part` (assembly), `reference`, `quantity`; optional `title`, `batch`, `destination`, `start_date`, `target_date`, `link`, `priority` | `POST /api/build/` |
| `build_update` | `object_id`, `changes` (same optional fields, `quantity`) | `PATCH /api/build/{id}/` |
| `build_issue` | `object_id` (pending or on hold -> production) | `POST .../issue/` |
| `build_hold` | `object_id` (pending or production -> on hold) | `POST .../hold/` |
| `build_cancel` | `object_id`; `remove_allocated_stock`, `remove_incomplete_outputs` (need `confirm_deletions`); pending, production or on hold -> cancelled, irreversible | `POST .../cancel/` |
| `build_order_delete` | `object_id` of a cancelled build. Permanent. Apply requires `confirm_deletions=true`. | `DELETE /api/build/{id}/` |
| `build_finish` | `object_id`; `accept_overallocated` (`reject`, `accept`, `trim`), `accept_unallocated`, `accept_incomplete`; production -> complete | `POST .../finish/` |
| `build_allocate` | `object_id`, `allocations`: up to 8 of `build_line`, `stock_item`, `quantity` | `POST .../allocate/` |
| `build_unallocate` | `object_id`, `build_line` | `POST .../unallocate/` |
| `build_output_create` | `object_id`, `quantity` (whole number); optional `batch_code`, `location` | `POST .../create-output/` |
| `build_output_complete` | `object_id`, `output`, `quantity` (whole, may be partial), `location`; optional `status`, `accept_incomplete_allocation`, `notes` | `POST .../complete/` |

Planning refuses an invalid status transition, a part that is not an assembly, a duplicate
reference (case-insensitive), dates out of order, a quantity below the completed quantity, a
structural destination, allocations beyond a line's requirement or a stock item's unallocated
stock, and substitutes. Variants of the component can be allocated when the native build
line allows variants and the tracking flags match. MCP also rejects
stock linked to another record, and tracked (serialized) components or outputs. Apply compares
the planned state first (a change in between is a `conflict`, nothing sent), sends each
mutation once, and reads the build, line or output back. `build_finish` is `verified` when the
build is complete and no allocation remains; completion, cancellation and output completion
run in InvenTree 1.7.4's background worker (`DEFERRABLE` transitions; output completion
returns a `TaskDetail`). The build is re-read at most twice, one second apart, within the
operation deadline. If it still shows the old state, the step is `updated` with
`verified: null` and `verification_pending: true`. The plan is then not `completed`, and the
result has `verification_pending: true`, not `verification_unavailable`. Call
`verify_write_outcome` with the plan ID and digest later. It reads each pending step once and
never sends a mutation again. A finished step reports `verified: true`, or `false` if the
action did not take effect. If output completion reports a finished task without the change,
the step is `verified: false` immediately. Pending results are kept in memory for one hour.
Later steps of the plan stay `not_attempted`. Never apply the same change again while a
step is pending. The component consumption itself is
InvenTree's: read it with `get_build_lines` and `list_build_stock` (`consumed`).

Build deletion removes build lines, their allocations and consumed stock. It clears
references on surviving outputs, child builds and linked purchase order lines.
The plan previews up to 25 IDs each for lines, allocations, outputs, consumed stock and
child builds. Each group has a reported count and a completeness flag. Empty ID strings
mean no records were returned in that window and `null` means the lookup was unavailable.
Linked purchase order lines, attachments and audit history are unverified. Apply rechecks
the status and dependency preview before sending one native DELETE. Verification requires
a detail read that confirms the build is absent.

Not provided: deleting or scrapping outputs, consuming stock outside
completion, auto-allocation, serialized outputs and allocations, automatic substitution,
purchasing and scheduling.
