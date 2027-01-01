# MillenniumDB workload migration review

> This review records validation of the historical four-theory workload. The current paper uses D1–D9 and revised NRA formulas. See the [reproducibility guide](reproducibility.md#revised-nra-workload).

Source: `../MillenniumDB/evaluation/query_suite.py`
and `run_constraints_benchmark.py`. The directory name and introductory
README are historical; the executable query suite defines all four
arithmetic families below.

## Coverage

| Arithmetic | Constraints | Templates per profile |
| --- | --- | ---: |
| LRA | D1, D2, D3 | 36 |
| LIA | D4, D5, D6 | 36 |
| NRA | D7, D8, D9 | 36 |
| NIA | D10, D11, D12 | 36 |

Each constraint is combined with regular01 through regular12. There are
144 combinations per dataset for one profile. Following the source runner,
`both` profiles execute all four arithmetic families for both profiles,
yielding 288 combinations per dataset. LIGHT/MID/HEAVY are source execution
strategies, not three additional query meanings.

The target's existing `regular` and `conditions` workloads have different
formulas and dataset mappings. Their historical results do not validate
the migrated D1–D12 workload.

## Semantics required by the source

- Given a start node, return at most one existence witness (`RETURN 1`,
  `LIMIT 1`). Stable `qm_id` values are suitable for cross-engine starts.
- Preserve the node label attached to each edge alternative, including
  optional paths and zero-hop witnesses. A single fixed end label does
  not describe all twelve source templates.
- A formula slot belongs to the regular-expression syntax, not to a hop
  number. All repetitions of the starred segment in regular02 execute
  slot 1; taking only the third optional segment of regular07 executes
  slot 3 on the first hop.
- Registers (`??name`) persist along the path. A transition overwrites
  its assigned registers before checking its guard.
- Ordinary variables (`?x`, `?g`, `?half`, etc.) are shared existential
  variables for the entire path. Replacing them with constants or choosing
  them independently at each hop changes the query.
- In the current source REAL executors, register assignments convert
  attribute values to `int64_t`. Source-execution compatibility must make
  this conversion explicit; retaining real-valued registers represents a
  different, mathematical interpretation.
- The source's only dataset-specific integer scaling is telecom x1000.
  Existing target x10 integer bundles must not silently substitute for it.
- The default target mode is unbounded: metadata records
  `max_depth: null, path_mode: unbounded`. An explicit `--max-depth 0..8`
  is only a finite expansion test and must be recorded as such.

## Review counterexamples

| Case | Required behavior |
| --- | --- |
| D1, points far from origin but close together | The existential center may be far from zero. |
| D3, no slot 3 | Do not add the slot-3 gap constraint. |
| D4, regular02, start 10 then 20 then 15 | Both repeated slot-1 guards compare with start 10. |
| D5, two slot-3 values 4 and 6 | Reject: one shared `half` cannot satisfy both. |
| D6, no slot 3 | `pe` can be chosen above all doubled values. |
| D9, starting register zero | Require every later attribute product to be nonpositive. |
| D10, second starting register zero | Require later attr1 to equal the first starting register. |
| D12, both starting registers zero | Require every later attribute product to be nonpositive. |

D7/D8/D10/D11 contain unbounded existential amplitudes. On a finite path,
their simple-profile arithmetic inequalities can be eliminated once
required attributes/register assignments are valid. Complex-profile
register guards still apply. D9/D12 retain the zero-coefficient cases
listed above. Such elimination must be documented because it can change
the nature of the measured computation while preserving the existence
result.

## Verification status

Two code-reviewer agents inspected the source and target code, and a
doc-reader inspected the target documentation. An independent reviewer
also checked register update order in the source C++ execution code.

Initial environment checks found GraphLite 0.0.1 available, an existing
stopped Neo4j 5.26 container belonging to another checkout, and a DuckDB
1.5.1 process crash when loading the locally installed DuckPGQ extension.
Engine tests must use isolated temporary resources. Native `GRAPH_TABLE`
validation and ordinary DuckDB SQL validation are separate results.

Implemented modules:

- `src/millennium_queries.py`: D1–D12 slot-aware Cypher, GQL, SQL and native
  SQL/PGQ branch generation.
- `src/benchmark_millennium_queries.py`: export or real execution with common
  start IDs, deadlines and per-query provenance.
- `src/prepare_millennium_duckdb.py`: exact source QM to a new normalized
  database, preserving integer values and recording numeric mode/scale.
- `src/import_millennium_graph.py`: source labels and both source properties
  into empty Neo4j/GraphLite graphs. Existing targets are refused.

Earlier finite-path checks on 2026-09-10:

| Check | Result |
| --- | --- |
| Persisted pytest suite | 17 passed in 48.39 seconds |
| Independent exact oracle versus executed SQL | 3,755 comparisons passed across D1–D12, both profiles and 144 distinct paths |
| Neo4j full CLI matrix, depth 3 | 240 rows, zero failures |
| Native DuckPGQ full CLI matrix, depth 3 | 240 rows, zero failures; every hit agrees with Neo4j |
| GraphLite all D1–D12 generated branches, both nonlinear profiles, depth 4 | 3,560 executed branches, zero errors |
| Independent GraphLite D9 complex depth-4 regression | 178 branches, zero errors (21 hits, 157 valid negatives) |
| Source QM → normalized DB → graph import → real LRA CLI | Neo4j, GraphLite and native DuckPGQ each passed 36 rows; all 36 hits agree |
| Reusing the same self-loop twice | All three engines returned the expected witness |

Additional unbounded checks:

| Check | Result |
| --- | --- |
| `tests/test_millennium_unbounded.py` | 5 passed |
| SQL unbounded-vs-finite DAG comparison | 1,248 comparisons agree |
| 13-hop witness (12 `a` + 1 `b`) | Correctly hits beyond depth 4 |
| Negative cycle termination | Terminates without false hit |
| Cross-slot reuse of the same edge kind | Correctly preserved |
| Neo4j unbounded smoke matrix | 240 workloads / 260 queries, 0 errors, 176 hits (`/tmp/cpq-smoke/neo4j-unbounded-240.json`) |
| Neo4j versus SQL unbounded results | All 240 workloads agree, 176 hits, zero errors (`/tmp/cpq-smoke/duckdb-unbounded-240.json`) |
| Native DuckPGQ unbounded versus SQL | 312 comparisons agree; 13-hop witness and negative cycle pass |
| Updated persisted regression suite | 34 passed in 59.06 seconds; native DuckPGQ optional suite: 2 passed |

The independent matrix tests use a small prepared fixture with explicit
`--allow-unverified-data`; the import integration tests use checked source
metadata. These establish small-scale correctness, not full-dataset runtime
or unbounded-path equivalence.

Persisted tests: `tests/test_millennium_pipeline.py`, `tests/test_millennium_runner.py`,
`tests/test_millennium_semantics.py`, `tests/test_millennium_unbounded.py`, and
optional `tests/test_millennium_unbounded_duckpgq.py`. Run the optional suite
with a compatible DuckDB 1.4.4 environment and the local extension installed.
Raw engine runs are under
`/tmp/cpq-smoke/` and `/tmp/cpq-import-check-DUcQyb/`.

DuckPGQ was verified with DuckDB 1.4.4 and a corresponding extension in an
isolated `/tmp` environment. Native SQL/PGQ is deliberately two statements:
`GRAPH_TABLE` materializes single-hop adjacency into
`temp.main.cpq_millennium_adjacency`, followed by SQL recursive `UNION` state.
Embedding `GRAPH_TABLE` inside recursive `WITH` segfaults on the tested DuckPGQ / DuckDB 1.4.4 build,
even with `AS MATERIALIZED`. GraphLite syntax fixes include one MATCH chain,
unquoted ordinary property identifiers, and `CAST(... AS INTEGER)` for
compact source-compatible truncation. Source node-label tests are expressed
as `WHERE 'label' IN labels(n)` to avoid the engine's unimplemented
`NodeIndexScan` on longer chains. Synthetic `--allow-scaffold` timings are
not used by the new runner. GraphLite does not claim complete unbounded
arithmetic support: star templates return `unsupported` with `hit=null` and
non-zero exit; star-free regular03/07/08/09 remain executable. Explicit
depth-3/4 GraphLite tests are finite historical checks, not unbounded evidence.

Both temporary Neo4j test containers were stopped after validation. Their
bind-mounted source data and raw results remain under the `/tmp` locations
above; the pre-existing `neo4j-evaluation` container and volumes were not changed.
