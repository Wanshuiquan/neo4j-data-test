# ReCAP Bounded WALK Baseline

Self-contained baseline harness implementing `review/recap-bounded-comparison-plan.md`
under `neo4j-evaluation/` without modifying any existing tracked files or the formal
REMP workload fingerprint.

## Pinned Upstream Version

- Repository: `https://github.com/northeastern-datalab/ReCAP.git`
- Pinned commit: `225f94b643a6dbba9f582d9d21eb1b3091daaee5`
- Compiler entrypoint: `compiler/src/recap_compiler/optimizer.py` (`build_optimized_query`)

## Workspace Temporary Directory

All scratch files, the upstream ReCAP checkout, the isolated Python virtualenv, pip cache,
DuckDB spill directories, and pytest temporary artifacts live under:

```bash
export RECAP_TMP="$PWD/../.tmp/recap-bounded"   # when cwd is neo4j-evaluation/
mkdir -p "$RECAP_TMP"
export TMPDIR="$RECAP_TMP" TMP="$RECAP_TMP" TEMP="$RECAP_TMP" GOTMPDIR="$RECAP_TMP" SQLITE_TMPDIR="$RECAP_TMP"
```

## Setup

From `neo4j-evaluation/`:

```bash
bash scripts/setup_recap_baseline.sh
```

This script:

1. Clones `northeastern-datalab/ReCAP` into `.tmp/recap-bounded/upstream-ReCAP` and checks
   out commit `225f94b643a6dbba9f582d9d21eb1b3091daaee5`.
2. Creates `.tmp/recap-bounded/venv` with `duckdb==1.4.4`, `pandas`, `pyformlang`,
   `sqlglot`, `pytest`, and editable `recap-compiler` (`--no-deps`).
3. Runs upstream `compiler/tests` to confirm Stages A–G pass.

## Engines & Semantics

All engines answer the same **bounded WALK** existence task: given a start vertex, REMP,
`D1 simple` constraint, and total graph-edge bound `H`, decide whether a matching walk of
at most `H` real edges exists (edge reuse permitted, direction, vertex labels, missing
attribute pruning, and D1 equality boundaries preserved).

- **`mdb`**: Read-only MillenniumDB `build/Release/bin/mdb` HTTP server running
  `DATA_TEST REAL MID`. `Q4` replaces `a1*` with `a1{0,H-1}` (e.g., `a1{0,5}/a2` for `H=6`);
  `Q3` stays exact 3 hops.
- **`recap_official`**: Unmodified upstream `recap_compiler` preserving the `a1 a2 a3` /
  `a1* a2` automata, passing `length_bound=H` to `build_optimized_query`, using
  `DECIMAL(38, 15)` (or optional `--real-type double`) for the D1 `(u=x+y, v=x-y)` interval
  dictionary with explicit `dst_x IS NOT NULL AND dst_y IS NOT NULL` guards (because DuckDB
  `GREATEST`/`LEAST` ignore `NULL`), and wrapping the output in `SELECT EXISTS (...) AS hit`.
  Intermediate path recounting is kept strictly outside timed execution (`--diagnostics`).
- **`recap_style_sql`** *(optional fallback)*: Reuses `src/remp` read-only with `UNION ALL`
  and a `depth` column bounded by `w.depth < H`.
- **`remp_bounded_union_sql`** *(optional third-row control)*: Same AST-compiled bounded
  SQL with `UNION` deduplication.

## Verification & Experiments

From `neo4j-evaluation/`:

```bash
PY="$PWD/../.tmp/recap-bounded/venv/bin/python"

# 1. Unit & small-graph boundary tests
"$PY" -m pytest -v tests/test_recap_bounded_baseline.py --basetemp="$RECAP_TMP/pytest-recap"

# 2. Stage A pilot (ldbc01, Q3, H=3, first 20 frozen starts)
"$PY" scripts/run_recap_bounded_comparison.py \
  --stage A --engines mdb,recap_official,recap_style_sql \
  --limit-starts 20 --repeats 1 --run-id pilot-stage-a

# 3. Stage A formal (100 starts, warmup + 3 alternating repeats)
"$PY" scripts/run_recap_bounded_comparison.py \
  --stage A --engines mdb,recap_official \
  --limit-starts 100 --repeats 3 --warmup-count 3 --run-id stage-a

# 4. Stage B formal (ldbc01, Q4, H=6 and H=3, 100 starts, 3 alternating repeats)
"$PY" scripts/run_recap_bounded_comparison.py \
  --stage B --engines mdb,recap_official \
  --limit-starts 100 --repeats 3 --warmup-count 3 --run-id stage-b

# 5. Stage C (paradise, reverse edge ^:REGISTERED_ADDRESS -> Officer)
"$PY" scripts/run_recap_bounded_comparison.py \
  --stage C --engines mdb,recap_official \
  --limit-starts 100 --repeats 3 --warmup-count 3 --run-id stage-c
```

Add `--diagnostics` to run untimed `EXPLAIN` and ReCAP `intermediate_paths` prefix counts
separately into `diagnostics.jsonl`.

## Output Layout (`runs/recap-bounded-<run-id>/`)

- `config.json`: Versions, commit hashes, binary/data/start SHA-256s, DuckDB settings,
  and REMP workload fingerprint.
- `queries/`: Representative generated SQL/MQL queries and ReCAP transition tables.
- `oracle_truth.{json,csv}`: Independent exact `Decimal` BFS bounded truth and witness walks.
- `warmup.jsonl`: Excluded warmup timings.
- `results.{jsonl,csv}`: Timed records containing
  `engine,graph,shape,profile,constraint,hop_bound,start_id,repeat,status,hit,client_ms,setup_ms`
  plus diagnostic columns.
- `failures.jsonl`: Timeouts, unknowns, errors, and worker recoveries.
- `discrepancies.jsonl`: Written only if a completed answer diverges from the oracle.
- `summary.{json,csv,md}`: Per-config completion rates, common-completed paired geometric
  means/ratios, and separately labeled 10 s penalty-scored summaries.
