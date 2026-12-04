# ADR-0010: Inventory quantity semantics and precision

- **Status:** Accepted (2026-11-29). Fully implemented: decimal-string
  output via `inventory/decimals.DecimalString`; stock semantics in
  `docs/inventree-parts-stock.md` §5. JSON parsing to `Decimal` is implemented in
  `client.parse_json`.

## Context

InvenTree 1.7.4 computes stock figures with specific semantics:

- "In stock" includes the statuses OK, Attention, Damaged and Returned. It also includes
  expired items and items in external locations.
- `unallocated_stock` subtracts build-order and sales-order allocations, but not
  transfer-order allocations.
- `required_for_*` are serialised as integers.
- All quantities are serialised as JSON floats.

Source: InvenTree 1.7.4 `part/serializers.py`, `part/filters.py`, `stock/models.py` and
`stock/status_codes.py`.

## Decision

### Semantics

- Expose InvenTree's figures **under names that state what they are**, and never describe
  them as "usable" or "available for use":

  | Concept | Status | Source |
  |---|---|---|
  | Reported stock | Implemented | `in_stock`, `total_in_stock` (InvenTree's definition) |
  | Unallocated stock | Implemented | `unallocated_stock` (not "available", not "usable") |
  | Incoming stock | Implemented | `ordering` (open purchase-order quantity) |
  | Local stock | **Deferred** | Requires a verified rule for external locations |
  | Usable stock | **Deferred** | Requires verified business rules for status, expiry, external location and allocation |

- Output models leave room for `local_stock` and `usable_stock` fields, but no custom
  calculation is implemented until its rules are verified and approved.
- Every stock figure is accompanied by a fixed, server-authored definition note.

### Precision

Verified with a scratch experiment against the installed releases
(`mcp` 2.3.0, `pydantic` 2.14.4):

- `json.loads(..., parse_float=Decimal)` preserves the exact JSON number text, for example
  `0.1`, `12345678901234567.123456789` and `1E-12`.
- Pydantic serialises `Decimal` in JSON mode as a **string** by default, for example `"0.1"`.
- The MCP SDK passes that string through unchanged to both `structured_content` and the text
  `content`.
- The generated output schema advertises `anyOf: [number, string]`, which is imprecise.
- Default serialisation can produce exponent notation, for example `"1E-12"`.

Therefore:

1. Quantities are carried as `Decimal` from the JSON parser to the output model. No `float`
   conversion happens anywhere.
2. In MCP output, quantities are **decimal strings** in plain positional notation, and the
   output schema must describe exactly that: `type: string`, a decimal pattern, and a
   description stating "decimal number encoded as a string". Representation rules:
   - Always positional, never exponent form. Upstream `1E-12` is emitted as
     `"0.000000000001"`, and `1.5E+3` as `"1500"`.
   - Significant digits are kept as received. Trailing zeros present upstream are preserved
     (`100.000` stays `"100.000"`). No rounding.
   - Negative zero is emitted as `"0"`. Other negatives keep a leading `-`.
   - A value whose adjusted exponent is outside ±40 is not a plausible inventory quantity. It
     is rejected as an unexpected response, not emitted, so pathological values cannot produce
     huge strings.
   - The exact pattern: `^-?(0|[1-9][0-9]*)(\.[0-9]+)?$`.
3. Exact JSON numbers are **not** used. Pydantic and the SDK do not emit them for `Decimal`
   without a custom serializer, and many clients parse JSON numbers as binary floats anyway.
4. Tests cover fractional values, values with high precision (more than 17 significant
   digits), very small and very large magnitudes, negative values where upstream permits them,
   and integer-valued decimals. They follow the full path InvenTree JSON → client → Pydantic →
   MCP structured output.
5. Precision already lost upstream (the float serialisation in InvenTree, and the integer
   `required_for_*` fields) is documented as a limitation, not hidden.

## Implementation notes

- **Output type.** `DecimalString` is a pydantic `PlainSerializer` (`format(value, "f")`,
  with `-0` mapped to `0`) plus `WithJsonSchema` `{type: string, pattern}`. The advertised
  schema equals the serialised form. Tested on the full path: upstream JSON (`1E-7`,
  `734.250`, `0.125`, `12345678901234567.123456789`) → client → domain model → MCP
  structured output → schema.
- **Stock semantics** are re-verified from the 1.7.4 source, with one refinement:
  item-level `allocated` includes **transfer-order** allocations, but part-level
  `unallocated_stock` does not subtract them. The two are never combined.
- **Numeric parameter values** (`data_numeric`) are floats upstream, in the template's
  units, and are published as decimal strings next to the stored text.
- **Unchanged.** Local, usable and available stock remain deferred.

## Alternatives considered

- **JSON numbers.** Rejected; see point 3 above.
- **Floats internally.** Rejected because they add silent precision loss.

## Consequences

- Clients receive quantity strings and must parse them. The tool descriptions say so.
