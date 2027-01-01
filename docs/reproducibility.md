# Reproducibility guide

## Paper workload

The paper covers six datasets, nine constraints, the simple and complex
profiles, and 12 path templates. For each dataset, use the same ordered
`<dataset>.starts-100-seed-0.json` for all 216 groups. This gives 129,600
instances per engine, including 43,200 without closure (Q3, Q7, Q8 and Q9).
Use the frozen start files described in the [snapshot restore guide](../README.md#pre-built-artifact-snapshots-google-drive).

| Arithmetic family | Constraints | Prepared graph | Runner settings |
| --- | --- | --- | --- |
| LRA | D1–D3 | REAL | `--arith lra` |
| LIA | D4–D6 | INT | `--arith lia` |
| NRA | D7–D9 | REAL | `--arith nra --nra-proposal` with the graph's thresholds |

The historical `--arith nia` runs D10–D12, which are outside the paper's
evaluation. Both `--arith all` and `scripts/run_millennium_full.sh` include NIA
and use the original NRA workload. The standalone
[historical audit](result-audit.md) follows that four-theory protocol.
See the [paper data map](paper-data-map.md) for the actual result sources.

The runner compiles the sibling MillenniumDB checkout's
`evaluation/query_suite.py`, or the frozen source specified by
`MILLENNIUM_QUERY_SUITE`. Use `--translator remp --register-semantics intended`
and record the workload, ordered start, and database snapshot digests. The
revised NRA workload hash also includes the supplied threshold arguments.
The logical dataset names are `icij-leak`, `paradise`, `ldbc01`, `ldbc10`,
`pokec`, and `telecom`. The converted bundles use `icij-paradise` and
`soc-pokec` as aliases. Telecom INT attributes and numeric thresholds use
scale 1,000, with the D6 parameter's integer lower bound kept at 1.
The external runner needs the source query suite. Build MillenniumDB
separately to reproduce its native measurements.

## Revised NRA workload

For a candidate walk with attribute pairs `(a_i,b_i)`, each condition holds
at every position, including the start. The parameters are existential reals
and one assignment applies to the whole walk.

| Constraint | Shared parameters | Condition | Runner threshold |
| --- | --- | --- | --- |
| D7 | Center `(x,y)` | `(a_i-x)^2 + (b_i-y)^2 <= rho^2` | `--center-radius RHO` |
| D8 | Slope `u` and intercept `v` | `abs(b_i - (u*a_i+v)) <= epsilon` | `--trend-epsilon EPSILON` |
| D9 | Slope `u` | `abs(b_i - u*a_i) <= epsilon` | `--trend-epsilon EPSILON` |

Both profiles use these conditions. The complex profile also checks
monotonicity relative to the register of the preceding syntactic slot and
bounds the drift from the start by the source workload's range threshold. It
checks both coordinates for D7 and D8 and only the first for D9. Missing
attributes fail the conditions that read them.

| Dataset | D7 radius `rho` | D8 and D9 tolerance `epsilon` |
| --- | ---: | ---: |
| `icij-leak` | 954890 | 954890 |
| `paradise` | 980469 | 23.8 |
| `ldbc01` | 10995116278042.6 | 10946779830744.5 |
| `ldbc10` | 12094627926724.8 | 5603636.7 |
| `pokec` | 25 | 25 |
| `telecom` | 0.374588 | 0.2567328 |

Thresholds are in source attribute units. Calibration sampled Q3 and Q8 walks
with defined attributes, using starts disjoint from the benchmark starts.
The ICIJ-Leaks calibration omitted composite Officer labels. The timed
queries and independent WALK checks include those labels.

Neo4j, DuckPGQ, and Spanner translate D7 and D8 using feasibility tests on
pairs and triples of positions. D9 uses single-position and pairwise slope
tests. These tests apply to the same candidate walk. Neo4j uses TRAIL within
each quantified segment, and Spanner caps each repeated segment at 100 hops.
DuckPGQ uses recursive SQL with WALK semantics. The four shapes without closure
allow the same edge reuse as WALK in all three engines. Inspect the result's
`numeric_contract`, since numeric representation can affect boundary
comparisons.

## Export and run a group

Install the Python dependencies from `requirements.txt` and prepare or
restore the databases for the engine being tested. The paper uses Neo4j
Community 5.26.35, DuckDB and DuckPGQ 1.4.4, and Spanner Omni
`2026.r2.1-beta`. See [the README](../README.md#pre-built-artifact-snapshots-google-drive)
for prepared data, checksums, and the pinned DuckPGQ extension.

Run from the `neo4j-evaluation` directory. This example exports Pokec D7–D9
for both profiles without connecting to Neo4j.

```bash
export MILLENNIUM_ROOT="$(cd ../MillenniumDB && pwd)"
export CPQ_TMP="$(cd .. && pwd)/.tmp"
mkdir -p "$CPQ_TMP"
export TMPDIR="$CPQ_TMP" TMP="$CPQ_TMP" TEMP="$CPQ_TMP" GOTMPDIR="$CPQ_TMP" SQLITE_TMPDIR="$CPQ_TMP"
python3 src/benchmark_millennium_queries.py \
  --engine neo4j --datasets pokec --arith nra --nra-proposal \
  --center-radius 25 --trend-epsilon 25 --query-profile both \
  --translator remp --register-semantics intended \
  --export-dir "$CPQ_TMP/pokec-nra-cypher"
```

For a timed Pokec D7 group on DuckPGQ, replace `DATA_ROOT`,
`FROZEN_STARTS_DIR`, and `DUCKPGQ_EXTENSION_DIR` with the directories used
for the restored database, start file, and pinned extension. Use a Python
environment with DuckDB 1.4.4.

```bash
python3 src/benchmark_millennium_queries.py \
  --engine duckpgq --datasets pokec --arith nra --nra-proposal \
  --center-radius 25 --trend-epsilon 25 --constraint D7 --template 3 --query-profile simple \
  --translator remp --register-semantics intended \
  --duckdb-path "$DATA_ROOT/pokec-real.duckdb" \
  --data-metadata "$DATA_ROOT/pokec-real.metadata.json" \
  --extension-directory "$DUCKPGQ_EXTENSION_DIR" \
  --start-ids-file "$FROZEN_STARTS_DIR/pokec.starts-100-seed-0.json" \
  --sample-size 100 --timeout-seconds 10 --execution-protocol restart-per-template-v2 \
  --results-dir "$CPQ_TMP/pokec-nra-duckpgq/d7-q3-simple"
```

For D8 or D9, change `--constraint` and the results directory. The archived
external runs passed both threshold flags for each group so their fingerprints
include both values. D7 reads the radius, while D8 and D9 read the tolerance.

For Neo4j, pass `--uri`, `--user`,
`--password`, `--database` and matching `--data-metadata`. For Spanner Omni,
pass `--spanner-database`, `--spanner-metadata` and `--spanner-max-hops 100`.
The README shows the database preparation and connection options.

For a smoke run, use the corresponding frozen 10-start file and
`--sample-size 10` with a separate result directory. For the paper protocol,
run each engine serially on its host, with one fresh server or worker per
100-start group. Combine all six datasets, the relevant constraints, both
profiles, and all 12 templates. Keep separate result directories for each
engine, dataset, constraint, shape and profile. The direct runner's
`--execution-protocol` option records the protocol in output rows. Service
restart, resource limits and checkpoint recovery are handled by the
orchestration used for each archived batch.

## Timing and validation

The result JSON retains the measured client time and the termination status.
Each operation has a 10 s deadline. When the archived linear runs issued
separate requests for alternatives, the runner summed their durations up to
termination. Revised
NRA submits all alternatives in one request. DuckPGQ includes adjacency
construction and recursive evaluation, each with its own deadline, and
records cleanup separately.

For the paper, each timeout contributes exactly 10,000 ms. Completed
executions and recorded Neo4j heap failures contribute their measured client
time, with failures counted separately. Calculate each whole-group geometric
mean and divide by the MillenniumDB geometric mean before rounding.
Inspect result statuses, start IDs, fingerprints, and Boolean answers. A
successful runner exit only confirms the process completed.
