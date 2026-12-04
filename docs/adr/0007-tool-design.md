# ADR-0007: MCP tool design

- **Status:** Accepted (2026-11-29). The current tool catalog is in `docs/tools.md`.

## Context

Tools must be semantically meaningful inventory operations, not REST passthrough. Output must
be compact and AI-oriented, and its limits and uncertainty must be explicit.

## Decision (initial read-only set)

- The tools are `get_server_info`, `search_parts`, `get_part` (which includes the stock
  summary), `get_part_locations`, `list_stock_items`, `list_categories`, `list_locations`,
  `get_low_stock_parts` and `get_part_suppliers`. Their specification is in
  the original architecture review, as amended by ADR-0005, ADR-0006, ADR-0010
  and ADR-0011.
- List results use a common envelope: items, counts, offsets, `has_more`, plus the
  completeness fields from ADR-0006.
- Every tool carries the annotations `read_only_hint=True`, `open_world_hint=False` and
  `destructive_hint=False`. ChatGPT's documentation lists `openWorldHint` and `destructiveHint`
  as required metadata for its app review (see `docs/remote-access.md`).
- Expected failures raise `ToolError` with a category prefix. Unexpected exceptions go through
  the SDK's sanitised path.
- Upstream strings, including InvenTree error messages, are untrusted data. They are returned
  only in data fields, truncated, and never concatenated into instructions.

## Implementation notes

- **`get_server_info`.** Specified in `docs/tools.md`. Its annotations follow this ADR:
  `read_only_hint=True`, `destructive_hint=False` and `open_world_hint=False`, plus
  `idempotent_hint=True` and a title. Annotations are descriptive metadata only; they are
  not a security control.
- **Unexpected exceptions.** They do **not** go through the SDK's path. The installed SDK
  (`mcp` 2.3.0) turns an unexpected exception into `"Error executing tool <name>: <str(exc)>"`,
  which would expose exception text to the client. Tools therefore catch every exception
  that is not a cancellation and raise a fixed `[internal_error]` `ToolError` instead
  (`tools/errors.py`). The exception type is logged on stderr.
- **Error prefix.** Expected failures use the category prefix `[<error category>]`, for
  example `[connection]`, `[timeout]` or `[deadline_exceeded]`, with fixed text.
- **Findings vs failures.** A diagnostic finding (refused account, unsupported version,
  rejected token) is a normal result. A failure to diagnose at all is a tool error
  (`docs/tools.md`).
- **Extra arguments.** Superseded. All tools now reject unknown arguments and
  wrongly typed values (strict argument models, `docs/security.md` §15).

## Implementation notes

- **Tools.** The tool set follows the revised roadmap: `list_categories`, `get_category`,
  `get_category_parameters` and `list_parameter_templates`. `get_parameter_template` is
  omitted, because the list returns the complete definition (`docs/tools.md`).
- **Decimal strings.** No decimal-valued field exists in these tools, so ADR-0010 decimal
  strings first apply to parameter values.
- **Concepts.** Templates, category assignments, inherited assignments and part parameter
  values are kept as distinct concepts and outputs.
- **Generic.** The tools are domain-independent: nothing electronics-specific is hardcoded,
  and the examples in descriptions are illustrative.

## Implementation notes

- **Tools.** `search_parts`, `get_part`, `get_part_parameters`, `get_part_stock`,
  `list_stock_locations`, `list_template_assignments` and `get_selection_list`. The planned
  `get_part_locations`, `list_stock_items` and `get_low_stock_parts` are replaced by
  `get_part_stock` and `list_stock_locations` for now.
- **Parameter-based search** is partly met by InvenTree's **native** parametric
  filters, exposed as structured `parameter_filters` (template id, operator, value; unit
  conversion upstream). Discovery of templates goes through `list_parameter_templates`;
  nothing is hardcoded. Advanced search remains future work.

## Future requirement: parameter-based search

The inventory holds electronic components. Future discovery and intelligence work must support
search by structured InvenTree **parameters**: resistance, capacitance, voltage rating,
package and dimensions, tolerance, temperature characteristics, dielectric, and any
user-defined parameter template.

Constraints recorded now:

- Do not hardcode categories, parameter names or units. Discover templates through
  `/api/parameter/template/` and values through `/api/parameter/` (both verified to exist in
  v570).
- Numeric comparison must use `data_numeric` and template `units` where present. Unit
  conversion and engineering-notation parsing must be designed explicitly.
- Matching must report ambiguity rather than guess (consistent with the BOM-matching rules).
- **Not implemented in the initial design.** A dedicated ADR is required before implementation. An
  electronics-specific layer, if one is ever built, must be optional.

## Alternatives considered

- One tool per REST endpoint. Rejected by the project specification.

## Consequences

- Tool names are stable once released, so naming is reviewed before a tool is first released.
