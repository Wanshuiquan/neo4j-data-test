# Millennium natural-language query specification

> This historical specification describes the older four-theory migration from the source revision recorded below. The current paper uses D1–D9 and revised NRA formulas. See the [reproducibility guide](reproducibility.md#revised-nra-workload).

The archived workload used WALK existential semantics with no implicit hop cap. The
regular languages are: `r01=(e1/e2/e3)/(e3)*`, `r02=e1*`,
`r03=e1/e2/e3`, `r04=e1*/e2`, `r05=(e1|e2|e3)*`, `r06=e1+`,
`r07=e1?/e2?/e3?`, `r08=e1/(e2|e3)`, `r09=e1/e2?/e3?`,
`r10=e1/e2*|e3`, `r11=e1?/e2*`, and `r12=e1/e2/e3*`.

The archived source query suite contained twelve constraints. In that suite, LRA uses D1--D3, LIA uses D4--D6, NRA uses D7--D9, and NIA uses D10--D12.
All constraints are existential path constraints; Spanner translations put the
complete quantified pattern and its group-variable predicate inside `MATCH ANY`
so selection cannot discard a satisfying path via an outer filter.

The translation uses normalized `x`, `y`, `label`, and `kind` properties.
Horizontal aggregates over quantified group variables provide a consistent
backend-neutral interpretation of extrema and arithmetic constraints. Register
updates are interpreted as the corresponding path-order aggregate; this is a
documented natural-language interpretation rather than a byte-level reproduction
of the historical executor.

## Chosen benchmark semantics

| Constraint | Consistent natural-language predicate |
| --- | --- |
| D1 | All start-inclusive endpoint points lie in an existential 2-D Manhattan/L1 ball represented by transformed ranges at most `2*spec.two_d_threshold`. |
| D2 | Every later point differs in `x` from the start and is within `spec.two_d_threshold` L1 distance of the start. |
| D3 | The start-inclusive visited `x` range is at most `2*spec.scalar_threshold`, and the endpoint gap is at most `spec.end_gap`. |
| D4 | `x` is nondecreasing along the path, with total increment at most `spec.range_threshold`. |
| D5 | `x` is nonincreasing and the endpoint `x` is even. |
| D6 | The endpoint `x` is even and every visited value satisfies the endpoint rule. |
| D7 | Squared Euclidean distance from the start is bounded by the configured threshold. |
| D8 | The maximum visited `x` is bounded by the start register multiplied by the configured coefficient. |
| D9 | The maximum visited `x*y` satisfies the start-register bilinear bound. |
| D10 | Integer squared `x` drift from the start is bounded by the configured threshold. |
| D11 | The integer product constraint is evaluated over the visited endpoint values and start registers. |
| D12 | The mixed bilinear constraint is evaluated over the visited endpoint values and start registers. |

The current Spanner generator uses the normalized dataset thresholds and one
quantified WALK subpath. `ARRAY_TRANSFORM`, `ARRAY_FILTER`, `LOGICAL_AND`, and
horizontal `MIN`/`MAX` are the intended group-array operations. This is a
natural-language interpretation shared by the benchmark design; it is not a
claim of byte-level equivalence to the historical MQL register executor.
Spanner parser/executor compatibility remains pending a real Omni run.

## Provenance and execution rules

The history provenance is `MillenniumDB/copilot-history/sessions/21fa7981-6b7f-4886-be9c-61f20b0824c1.md` and `MillenniumDB/copilot-history/sessions/46b25c34-2187-4276-a92a-5f9848725f5d.md` (the twelve constraints, 12 templates, fixed chain, and LIGHT/MID/HEAVY execution semantics). The observed source revision is `b51c4b0d1ce60eb048b80f71d7f5597d3bc1bc8c`; verify it with `git -C ../MillenniumDB rev-parse HEAD` before a reproduction. A dirty source checkout is not equivalent to this revision and its changed files must be recorded separately. The recorded benchmark rule was 100 random starts per regular template, a 10-second query timeout, and LIGHT/MID/HEAVY as execution strategies only; they do not change query meaning. The recorded families were LRA (D1--D3), LIA (D4--D6), NRA (D7--D9), and NIA (D10--D12).

Zero-hop branches have no transition constraints and therefore satisfy the
transition portion vacuously; node/start constraints remain in scope. The
Spanner generator is parser-unverified until Omni is available.
