# Benchmarking List Processing with MillenniumDB datasets and queries

This repository is organized around three reproducible workflows:

1. **Smoke validation:** run the formal Pokec 10-start gate with
   `DATASET_ORDER=pokec SAMPLE_SIZE=10` using
   [`scripts/run_millennium_full.sh`](scripts/run_millennium_full.sh).
2. **Full experiment:** run the six-dataset, three-engine, D1--D12,
   12-template, two-profile workload with 100 starts per group in a new
   `RUN_ROOT`.
3. **Paper-result audit:** audit one selected batch, then inspect the
   publication allowlist and staged blobs.

The complete commands and source/data provenance rules are in
[`docs/reproducibility.md`](docs/reproducibility.md). The paper-result audit is
documented in [`docs/result-audit.md`](docs/result-audit.md), the table/figure
provenance map in [`docs/paper-data-map.md`](docs/paper-data-map.md), and the
third-party dependency record in [`THIRD_PARTY.md`](THIRD_PARTY.md).

Set `MILLENNIUM_ROOT` to the sibling MillenniumDB checkout before using the
source workload examples:

```bash
export MILLENNIUM_ROOT="${MILLENNIUM_ROOT:-../MillenniumDB}"
```

This repository contains a practical comparison workflow for loading MillenniumDB `.qm` datasets into Neo4j and benchmarking Cypher, GQL and SQL/PGQ queries.

# DATASETS
Datasets used for benchmark experiments are available on Zenodo:

| Name | Dataset | \|V\| | \|E\| | \|Le\| | \|Lv\| | \|E\|/\|V\| | Link |
|------|---------|------:|------:|------:|------:|----------:|------|
| IL | ICIJ-Leaks | 1.9M | 3.2M | 14 | 5 | 1.68 | https://zenodo.org/records/19634094/files/icij-leak.qm?download=1 |
| IP | ICIJ-Paradise | 163K | 364K | 6 | 5 | 2.23 | https://zenodo.org/records/19634094/files/icij-paradise.qm?download=1 |
| L0 | LDBC01 | 180K | 768K | 8 | 15 | 4.17 | https://zenodo.org/records/19634094/files/ldbc01.qm?download=1 |
| L1 | LDBC10 | 30M | 178M | 9 | 15 | 5.93 | https://zenodo.org/records/19634094/files/ldbc10.qm?download=1 |
| PO | Pokec | 1.6M | 30.6M | 3 | 1 | 18.7 | https://zenodo.org/records/19634094/files/soc-pokec.qm?download=1 |
| TE | Telecom | 170K | 50M | 3 | 4 | 294 | https://zenodo.org/records/17314547/files/telecom.qm?download=1|

## What the scripts do

- `src/convert_qm_to_csv.py` parses `.qm` files and creates dataset bundles under `neo4j/import/`.
- `src/import_to_neo4j.py` starts Neo4j in Docker, waits for readiness, and loads one converted dataset bundle.
- `src/import_with_neo4j_admin.py` performs offline `neo4j-admin` import, useful for large datasets that exceed online Cypher loader memory.
- Each bundle contains node CSV files, relationship CSV files, a generated `load.cypher`, and a `manifest.json` with inferred property types.
- `src/run_queries.py` discovers runnable Cypher queries, executes them against Neo4j, and writes timing reports under `results/`.

## Important limitation

The workload files in `${MILLENNIUM_ROOT}/evaluation/script` are MillenniumDB-specific Python modules and query strings, not Cypher. They cannot be sent directly to Neo4j without translation. The benchmark runner will detect those files and record them as skipped rather than pretending to execute them.

## Setup

1. Install Python dependencies.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
# Optional test dependency:
.venv/bin/python -m pip install pytest
```

1. Start Neo4j.

```bash
docker compose up -d
```

Neo4j will be available at `bolt://localhost:7687` and `http://localhost:7474` with username `neo4j` and password `password`.

## Convert `.qm` data

Convert all datasets from the MillenniumDB evaluation directory:

```bash
python3 src/convert_qm_to_csv.py
```

Convert only one dataset, for example `ldbc01`:

```bash
python3 src/convert_qm_to_csv.py --datasets ldbc01
```

This writes files like these:

- `neo4j/import/ldbc01/nodes_person.csv`
- `neo4j/import/ldbc01/relationships_knows.csv`
- `neo4j/import/ldbc01/load.cypher`
- `neo4j/import/ldbc01/manifest.json`

## Load a dataset into Neo4j

After conversion, load one dataset with the helper script:

```bash
python3 src/import_to_neo4j.py ldbc01 --clear
```

This will:

- start `neo4j` with `docker compose`
- wait until `cypher-shell` is ready
- optionally clear the current database
- execute `/import/<dataset>/load.cypher`

If you want the manual command instead, this is the direct `cypher-shell` form:

```bash
docker compose exec neo4j cypher-shell -u neo4j -p password -f /import/ldbc01/load.cypher
```

## Load Large Datasets with neo4j-admin

For large datasets (for example `soc-pokec`, `ldbc10`) use offline import:

```bash
python3 src/import_with_neo4j_admin.py soc-pokec
```

This command will:

- generate temporary admin header/data files from `manifest.json`
- stop and remove Neo4j volumes (`docker compose down -v`)
- run `neo4j-admin database import full`
- start Neo4j again and print node/relationship counts

Note: this mode is destructive for existing Neo4j data because it recreates volumes.

The generated loader creates a shared `:Entity` label and a unique constraint on `qm_id`, then loads every node and relationship CSV for that dataset.

## Benchmark queries

Run all Cypher queries discovered in a directory:

```bash
python3 src/run_queries.py --query-root /path/to/cypher-workload
```

The runner supports:

- `.cypher` and `.cql` files
- `.json` files containing query specs with optional parameters and repeat counts
- `.py` files with uppercase string constants, but only if those strings are actually Cypher

Example JSON workload entry:

```json
[
  {
    "name": "person_by_oid",
    "query": "MATCH (n:person:Entity {qm_id: $qm_id}) RETURN n LIMIT 1",
    "parameters": [{"qm_id": "N1"}, {"qm_id": "N10"}],
    "repeat": 3
  }
]
```

Results are written to `neo4j-results/by-engine/<engine>/...` as both CSV and JSON.

## Benchmark template workload across engines

Use the template benchmark runner to execute workload families over 12 path patterns.

- `--template-group regular`: original 5 templates
- `--template-group conditions`: new condition group
- `--template-group all`: both groups

The new `conditions` group includes:

- all values different than the first one
- increasing values along the path
- sum of all values below threshold
- odd/even edge-position values constant by parity and different across parity
- cycle path that starts/ends at the same node and preserves the amount

Arithmetic mode:

- default (or `--lra`): floating-point LRA
- `--lia`: integer-scaled LIA (uses `*-integer` datasets)

Neo4j:

```bash
python3 src/benchmark_template_queries.py --engine neo4j --datasets ldbc01 --sample-size 100
```

Neo4j, new condition group in LRA:

```bash
python3 src/benchmark_template_queries.py --engine neo4j --template-group conditions --lra --datasets ldbc01 --sample-size 100
```

Neo4j, new condition group in LIA:

```bash
python3 src/benchmark_template_queries.py --engine neo4j --template-group conditions --lia --datasets ldbc01 --sample-size 100
```

Legacy GraphLite (separate entrypoint; not an active baseline):

```bash
python3 src/benchmark_graphlite_queries.py --datasets ldbc01 --sample-size 100 --skip-import
```

Legacy GraphLite, new condition group in LRA:

```bash
python3 src/benchmark_graphlite_queries.py --template-group conditions --lra --datasets ldbc01 --sample-size 100 --skip-import
```

Legacy GraphLite, new condition group in LIA:

```bash
python3 src/benchmark_graphlite_queries.py --template-group conditions --lia --datasets ldbc01 --sample-size 100 --skip-import
```

Legacy GraphLite optional scaffold mode (synthetic timings):

```bash
python3 src/benchmark_graphlite_queries.py --datasets ldbc01 --sample-size 100 --skip-import --allow-scaffold
```

DuckPGQ (separate entrypoint):

```bash
python3 src/benchmark_duckpgq_queries.py --datasets ldbc01 --sample-size 100 --skip-import
```

DuckPGQ, new condition group in LRA:

```bash
python3 src/benchmark_duckpgq_queries.py --template-group conditions --lra --datasets ldbc01 --sample-size 100 --skip-import
```

DuckPGQ, new condition group in LIA:

```bash
python3 src/benchmark_duckpgq_queries.py --template-group conditions --lia --datasets ldbc01 --sample-size 100 --skip-import
```

Optional scaffold mode (synthetic timings, useful when `duckdb` is not installed):

```bash
python3 src/benchmark_duckpgq_queries.py --datasets ldbc01 --sample-size 100 --skip-import --allow-scaffold
```

Current implementation status:

- Shared benchmark core and output schema are wired for all engines.
- Raw and summary outputs now include an `engine` column for cross-engine comparability.
- Graphlite and DuckPGQ adapters are scaffolded but query execution and loader automation are not implemented yet.
- DuckPGQ now executes benchmark queries through a DuckDB-backed adapter that loads from `neo4j/import/<dataset>/` bundles.
- Graphlite now executes benchmark queries through a Graphlite-backed adapter that loads from `neo4j/import/<dataset>/` bundles.
- `--allow-scaffold` generates deterministic synthetic timings so you can test the full benchmark/reporting pipeline before wiring real engine connectivity.
- Neo4j remains fully functional and now runs through the shared adapter interface.

## Compute dataset graph diameters

Compute structural graph statistics from the converted Neo4j import bundles under `neo4j/import/`:

```bash
python3 src/compute_graph_diameters.py
```

By default this treats each dataset as an undirected graph over all node types and relationship types, computes connected-component statistics, and writes outputs under `dataset-stat/`:

- `dataset-stat/diameter_summary.csv`
- `dataset-stat/diameter_summary.json`
- `dataset-stat/<dataset>.json`

For smaller datasets the script computes the exact diameter of the largest connected component. For larger datasets it switches to a bounded `networkit` range computation and records the lower/upper bound in the output.

## Release and publication checks

Keep the repository in three publication groups:

- code and environment: `src/`, `tests/`, the full launcher, dependencies, and Compose files;
- reproduction and metadata: `README.md`, `docs/`, import manifests, and download/checksum instructions;
- paper provenance: the selected result archive, audit report, protocol/status files, and table/figure mapping.

Do not use `git add .`: generated databases, CSV inputs, caches, historical
batches, logs, and local development records remain outside the normal commit.
The inventory is read-only by default:

```bash
python3 scripts/publication_inventory.py
python3 scripts/publication_inventory.py --check-staged
```

`--check-staged` checks staged blobs only. An empty index is reported as empty
and is not a release approval. Audit a selected candidate batch before using
its numbers in a paper:

```bash
python3 scripts/audit_paper_results.py \
  --batch .millennium-query-refresh-full-100-v3 \
  --json-out release/paper-results-audit.json \
  --markdown-out release/paper-results-audit.md
```

The candidate batch is not final merely because its phase processes exited
with code zero; inspect the audit counters and raw logs.

## Running against the MillenniumDB script directory

You can point the runner at `${MILLENNIUM_ROOT}/evaluation/script`, but expect it to skip the existing workload because those files are not Cypher:

```bash
python3 src/run_queries.py --query-root ${MILLENNIUM_ROOT}/evaluation/script
```

To compare Neo4j with MillenniumDB on the same workload, you still need translated Cypher equivalents of the MillenniumDB queries.

## MillenniumDB D1-D12 benchmark

`src/benchmark_millennium_queries.py` is a thin runner/exporter for the source
`regular01`--`regular12` workload. It reuses `benchmark_core.py` and the existing
Neo4j, Spanner Omni and DuckPGQ adapters. Queries are unbounded by default;
`--max-depth 0..8` explicitly selects finite branch expansion for tests.
The runner preserves source/register semantics and
writes one manifest plus executable branch file per arithmetic/constraint /
template/profile combination. `all --query-profile both` produces 288
combinations (24 constraint/profile groups × 12 regular templates).

| Arithmetic | Constraints | Queries per dataset/profile |
| --- | --- | ---: |
| LRA | D1–D3 | 36 |
| LIA | D4–D6 | 36 |
| NRA | D7–D9 | 36 |
| NIA | D10–D12 | 36 |

The source configuration is loaded from the sibling MillenniumDB repository's
`evaluation/query_suite.py`. Both `simple` and `complex` profiles are run by
default when `--query-profile both` is selected; profile is part of the result
directory and aggregation key. It supplies all six datasets'
labels, edge types, two attribute names and thresholds. This workload does
not use the older `regular`/`conditions` templates above.

`--export-dir` is export-only and never connects to an engine. Without
`--export-dir`, the runner executes the generated branches and records
status, duration and existence hits. Neo4j accepts `--uri`, `--user`,
`--password`, and `--database`; Spanner Omni accepts `--spanner-endpoint`, `--spanner-project`, `--spanner-instance`, `--spanner-database`, and `--spanner-container`; DuckDB/DuckPGQ accept `--duckdb-path` and
`--extension-directory`. `--timeout-seconds` bounds each query and `--seed`
makes sampling deterministic. `--allow-unverified-data` is required for a
test graph without matching metadata.

Export example:

```bash
python3 src/benchmark_millennium_queries.py --engine neo4j --arith all \
  --query-profile both --datasets ldbc01 --export-dir millennium-export
python3 src/benchmark_millennium_queries.py --engine duckpgq --arith lia \
  --datasets telecom --export-dir millennium-export-pgq
```

Set artifact paths through environment variables so commands do not depend on this machine's `/tmp` layout:

```bash
export CPQ_TMP="${CPQ_TMP:-/tmp/cpq}"
export DUCKPGQ_PYTHON="${DUCKPGQ_PYTHON:-python3}"
export DUCKPGQ_EXTENSION_DIR="${DUCKPGQ_EXTENSION_DIR:-}"
```

Prepare an isolated normalized database first:

```bash
python3 src/prepare_millennium_duckdb.py --dataset ldbc01 --arith lra \
  --qm ../MillenniumDB/evaluation/data/ldbc01.qm \
  --database ${CPQ_TMP}/ldbc01-lra.duckdb
```

Prepare a Spanner Omni import bundle from the normalized database:

```bash
.venv/bin/python src/prepare_spanner_omni_import.py \
  --database ${CPQ_TMP}/ldbc01-lra.duckdb \
  --output ${CPQ_TMP}/spanner-bundle \
  --numeric-mode REAL --dataset ldbc01 \
  --target-database cpq_ldbc01_real \
  --file-prefix file:///spanner/import/ldbc01_real
```

After copying the bundle into the Omni container at `/spanner/import/ldbc01_real`, create the database/schema and run native CSV import:

```bash
docker exec cpq-millennium-full-spanneromni /google/spanner/bin/spanner databases create cpq_ldbc01_real --deployment-endpoint=127.0.0.1:15000
.venv/bin/python src/apply_spanner_omni_schema.py --schema ${CPQ_TMP}/spanner-bundle/schema.sql --database cpq_ldbc01_real --endpoint 127.0.0.1:15000 --project default --instance default
docker exec cpq-millennium-full-spanneromni /google/spanner/bin/spanner databases import cpq_ldbc01_real --url=file:///spanner/import/ldbc01_real --format=csv --deployment-endpoint=127.0.0.1:15000
```

The full launcher performs these steps, validates native totals and label/kind group counts, and writes a reusable provenance marker only after validation succeeds.

Run a small LRA workload on the prepared graph:

```bash
.venv/bin/python src/benchmark_millennium_queries.py --engine neo4j \
  --datasets ldbc01 --arith lra --sample-size 1 \
  --data-metadata ${CPQ_TMP}/neo4j-metadata.json --results-dir ${CPQ_TMP}/results-neo4j

.venv/bin/python src/benchmark_millennium_queries.py --engine spanner \
  --datasets ldbc01 --arith lra --max-depth 3 --start-ids N0 \
  --spanner-database cpq_ldbc01_real \
  --spanner-container cpq-millennium-full-spanneromni \
  --spanner-metadata ${CPQ_TMP}/spanner-bundle/metadata.json \
  --results-dir ${CPQ_TMP}/results-spanner
```

The Spanner Omni command above is an explicitly finite smoke test, not an
unbounded comparison. For cross-engine comparisons, use identical path modes
and the same real start IDs via `--start-ids`
or `--start-ids-file` (a JSON list). `N0` above is illustrative and must exist
with the source starting label. Spanner Omni requires explicit starts; Neo4j
and DuckDB can sample, with replacement, from a sorted candidate pool.

`cypher` targets Neo4j, `spanner` targets Spanner Omni, `sql` targets normalized
DuckDB tables, and `sqlpgq` uses native `GRAPH_TABLE` syntax. DuckPGQ was
verified with **DuckDB 1.4.4**; the installed extension crashed on DuckDB
1.5.1. Use a separate compatible environment, as described in the
[DuckDB graph-query guide](https://duckdb.org/docs/current/guides/sql_features/graph_queries).
The historical test used a separate DuckPGQ interpreter and extension directory; set `DUCKPGQ_PYTHON` and `DUCKPGQ_EXTENSION_DIR` to your compatible local paths. These are local test artifacts, not bundled dependencies.

```bash
${DUCKPGQ_PYTHON} src/benchmark_millennium_queries.py \
  --engine duckpgq --datasets ldbc01 --arith lra --sample-size 1 \
  --duckdb-path ${CPQ_TMP}/ldbc01-lra.duckdb \
  --extension-directory ${DUCKPGQ_EXTENSION_DIR} --results-dir ${CPQ_TMP}/results-pgq
```

Integer telecom inputs must be prepared from the source `.qm` with scale
1000; legacy x10 `*-integer` bundles are not interchangeable.
`prepare_millennium_duckdb.py` performs no numeric conversion: supply the
exact REAL or already converted INT QM used by the source experiment.
The source integer converter scales decimal literals, not existing integer
literals. The runner checks dataset, numeric mode and scale metadata;
REAL and INT experiments therefore use separate prepared data. `--arith all`
is convenient for export; executing both numeric modes on one synthetic
fixture requires the explicit `--allow-unverified-data` flag.

The default path mode is unbounded (`max_depth: null`, `path_mode: unbounded`
in metadata). Neo4j uses segmented `MATCH` clauses with `*0..` /
`*1..` and preserves formula slots; SQL uses recursive fixed-point `UNION`
state. Native SQL/PGQ first materializes single-hop `GRAPH_TABLE` adjacency
into the session temporary table `temp.main.cpq_millennium_adjacency`, then
runs SQL recursion over that table (the materialization time is included in
the query). The tested DuckPGQ 1.4.4 build segfaults when `GRAPH_TABLE` is
nested inside recursive `WITH`, even with `AS MATERIALIZED`, so it is intentionally two
statements. These are not native unbounded path-arithmetic operators.
Spanner Omni cannot currently express the complete unbounded arithmetic workload:
its quantified path syntax and several horizontal array aggregations are limited.
The runner therefore uses an explicit finite approximation for Spanner only: when
`--max-depth` is omitted, `--spanner-max-hops` defaults to `100` and generated
quantifiers use `{1,100}`. Results are labeled
`requested_path_mode=unbounded`, `path_mode=bounded_approximation`, and
`max_depth=100`; they must not be interpreted as faithful unbounded results.
Set `--spanner-max-hops N` (where `1 <= N <= 100`) to another positive cap. Neo4j and DuckPGQ retain
their original unbounded semantics. Omni may still reject generated predicates
such as lambda-based horizontal aggregations; those are recorded as parser/runtime
errors rather than silently converted.

For finite tests, `--max-depth` is an explicit truncation boundary. Free source
parameters are eliminated by interval/intersection constraints over the
finite branch, not assigned arbitrary constants. `--register-semantics
source` reproduces the source executor's REAL register int64 truncation;
`intended` retains floating-point values. Both modes and all hits are reported
as existence tests with `LIMIT 1`.

Timing is end-to-end logical-query execution until the first witness, including
Spanner Omni CLI startup for each executed branch. JSON/CSV record `max_depth`,
`path_mode`, register semantics,
arithmetic, profile, start ID, hit, status, elapsed time and executed branch
count. They also record process RSS before/after/peak with an explicit scope:
`client_process` for Neo4j, `client_process_backend_unavailable` for Spanner Omni,
and `embedded_engine_process` for DuckDB/DuckPGQ. These are not Neo4j server or
Spanner Omni container memory measurements. A branch error/timeout remains an
error/timeout, never a negative hit.

Reproducible local checks:

```bash
.venv/bin/python -m pytest -q tests/test_millennium_pipeline.py tests/test_millennium_runner.py tests/test_millennium_semantics.py tests/test_millennium_unbounded.py
```

See [the migration review](docs/millennium-translation-review.md) for source
semantics, counterexamples and engine validation results.
