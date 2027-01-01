# Constraint path queries on Neo4j, DuckPGQ and Spanner Omni

The paper evaluates D1–D9 on six graphs with Neo4j, DuckPGQ, Spanner Omni,
and MillenniumDB. Each graph uses 12 path templates, the simple and complex
profiles, and the same 100 ordered seed-0 starts. This gives 129,600 logical
instances and 388,800 external-engine executions. NIA (D10–D12) belongs to the
historical workload. The paper uses the revised NRA constraints selected by
`--nra-proposal`.

D7 asks for a common disk center at a fixed radius. D8 and D9 fit a line
within a fixed vertical tolerance, with a free intercept for D8 and a zero
intercept for D9. The [formulas and per-graph values](docs/reproducibility.md#revised-nra-workload)
apply to every visited vertex, including the start.

The complete commands and source/data provenance rules are in
[`docs/reproducibility.md`](docs/reproducibility.md). The historical batch audit is
documented in [`docs/result-audit.md`](docs/result-audit.md), the table/figure
provenance map in [`docs/paper-data-map.md`](docs/paper-data-map.md), and the
third-party dependency record in [`THIRD_PARTY.md`](THIRD_PARTY.md). Pre-built
database snapshots, shared start sets, and the DuckPGQ `v1.4.4` extension are
hosted publicly on Google Drive — see
[Pre-built Artifact Snapshots (Google Drive)](#pre-built-artifact-snapshots-google-drive).

> **Formal experiment policy (REMP benchmark only):** Formal evaluation and
> artifact-reproduction experiments **MUST ONLY** run the REMP benchmark via
> `src/benchmark_millennium_queries.py --translator remp --register-semantics intended`
> (compiling `MillenniumDB/evaluation/query_suite.py`, `WORKLOAD_VERSION = 2`,
> via `src/remp/benchmark.py`). Legacy runners and options (`--translator legacy`,
> `--max-depth`, `src/millennium_unbounded_{cypher,sql,spanner}.py`,
> `src/benchmark_template_queries.py`, `src/benchmark_duckpgq_queries.py`,
> `src/benchmark_graphlite_queries.py`, and `src/run_queries.py`) are **not**
> for formal experiments. The historical launcher
> [`scripts/run_millennium_full.sh`](scripts/run_millennium_full.sh) reproduces the older
> four-theory workload.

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

## Pre-built Artifact Snapshots (Google Drive)

Ready-to-run snapshots, CSV import bundles, frozen shared start files, and the
pinned DuckPGQ `v1.4.4` extension are hosted publicly on Google Drive
(**Anyone with the link — Reader**; the shared `vldb2027-cpqdata/` root hosts
**46 snapshot files totaling 115.27 GiB** — 37 baseline files for this
repository totaling 57.46 GiB plus 9 MillenniumDB files totaling 57.81 GiB —
along with 2 root documentation files = 48 files total):

- **Root folder (`vldb2027-cpqdata/`)**: https://drive.google.com/drive/folders/1Mxp0H9jc4K9AplBZsowEG08jXby5rTAJ
- **Restore guide (`README_RESTORE.md`)**: https://drive.google.com/file/d/1ejgpsB2OnLKiQL-Gr5oJpfGkrE6LScMp/view?usp=sharing
- **Full file manifest & SHA-256/MD5 checksums (`DRIVE_MANIFEST.json`)**: https://drive.google.com/file/d/1zsT4I0lN6tx9ekOtuaFf6z8luXs-1txw/view?usp=sharing

| Drive Folder | Contents | Files | Size | URL |
|---|---|---:|---:|---|
| `spanner/` | `spanner_omni_volume.tar.zst` (all 12 live databases), `spanner_import_markers.tar.zst`, `MANIFEST.json` | 3 | 30.03 GiB | https://drive.google.com/drive/folders/1xP7_85YUcoaWNjbkbvDrmvj2vzkhLTyL |
| `neo4j-import/` | All 12 Neo4j CSV import bundles (6 datasets x real/int) + `MANIFEST.json` | 13 | 24.48 GiB | https://drive.google.com/drive/folders/10jxrjOQI-7i3Gk-wE3GdvqEFUwV1BsVQ |
| `duckpgq/` | 6 per-dataset `.tar.zst` archives (real/int `.duckdb`, `.metadata.json`, `.ready`) + `MANIFEST.json` | 7 | 2.92 GiB | https://drive.google.com/drive/folders/1EewuOZhOK8iCkwU9KoGWWr4-VYCpaPw- |
| `extensions/` | `v1.4.4/linux_amd64/duckpgq.duckdb_extension` ([`linux_amd64/`](https://drive.google.com/drive/folders/1X0HjZ4Rj728wHo0y6I0MYuFcjufFHdWc)) | 1 | 31.83 MiB | https://drive.google.com/drive/folders/1lczyBj_gCn8A0KfUQX-hHWNfJrZySd9U |
| `starts/` | All 13 cross-engine shared start JSON files (`*.starts-{5,10,100}-seed-0.json`) | 13 | 8.35 KiB | https://drive.google.com/drive/folders/1AM4NUyrOG9H9CetEEU6CGw57P-89WM5e |
| `millenniumdb/` *(sibling repo)* | 8 MillenniumDB `.tar.zst` archives + `MANIFEST.json` (see `../MillenniumDB/AGENTS.md`) | 9 | 57.81 GiB | https://drive.google.com/drive/folders/1FRmjFQR54PF7pw04DwKDnU74cTa1BIPE |

Quick restore example (Pokec) using `gdown` and a workspace-local temp
directory (never `/tmp`; see `README_RESTORE.md` for all datasets and optional
`gdrive readonly download <FILE_ID> --out <PATH>` commands):

```bash
export WORK_TMP="$PWD/.tmp/cpq-restore"
mkdir -p "$WORK_TMP" runs/.millennium-full/data neo4j/import "$HOME/.duckdb/extensions/v1.4.4/linux_amd64"

# DuckPGQ snapshot + v1.4.4 extension + Pokec shared starts
gdown 1ga143kOF_lWlETpK4PFfIk-UmHf3cU7Q -O "$WORK_TMP/pokec-duckpgq.tar.zst"
gdown 1Xm-652q_y6jBZiaS_AhM-R-SqNo6df24 -O "$HOME/.duckdb/extensions/v1.4.4/linux_amd64/duckpgq.duckdb_extension"
gdown 1T71eb7X0pzjjqLLXQtPId1Y85BT0yOtz -O runs/.millennium-full/data/pokec.starts-10-seed-0.json
gdown 1EONVeCSI7Qz6qGMlN5GxZOLWoiU9EgP_ -O runs/.millennium-full/data/pokec.starts-100-seed-0.json
tar -I zstd -xf "$WORK_TMP/pokec-duckpgq.tar.zst" -C runs/.millennium-full/data

# Neo4j CSV import bundles (real + integer)
gdown 14SiKx7mrfW-xC77KcH_FAmsfqb15MzgJ -O "$WORK_TMP/soc-pokec.tar.zst"
gdown 1-r-ukcmeWt9dcAmpb27FoRSd0SwLvafL -O "$WORK_TMP/soc-pokec-integer.tar.zst"
tar -I zstd -xf "$WORK_TMP/soc-pokec.tar.zst" -C neo4j/import
tar -I zstd -xf "$WORK_TMP/soc-pokec-integer.tar.zst" -C neo4j/import

# Spanner Omni live volume (recreate empty /vol/import and /vol/logs) + import markers
docker volume create cpq-millennium-full_millennium_full_spanner
gdown 11s1Rn10T6om5H1BcetutTyj8cyCfcxib -O "$WORK_TMP/spanner_omni_volume.tar.zst"
gdown 1tKtPNpEt500tD36ZrWWqkjkkij0ls_Zi -O "$WORK_TMP/spanner_import_markers.tar.zst"
zstd -dc "$WORK_TMP/spanner_omni_volume.tar.zst" | docker run --rm -i \
  -v cpq-millennium-full_millennium_full_spanner:/vol alpine \
  sh -c 'mkdir -p /vol/import /vol/logs && tar -C /vol -xf -'
mkdir -p runs/.millennium-full/data/spanner
tar -I zstd -xf "$WORK_TMP/spanner_import_markers.tar.zst" -C runs/.millennium-full/data/spanner
```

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

## Benchmark queries (Legacy / Non-Formal)

> **Legacy / Non-Formal:** `src/run_queries.py` is an older generic Cypher
> directory runner and must **not** be used for formal VLDB 2027 CPQ
> experiments. Use the REMP benchmark section below instead.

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

## Benchmark template workload across engines (Legacy / Non-Formal)

> **Legacy / Non-Formal:** `src/benchmark_template_queries.py`,
> `src/benchmark_graphlite_queries.py`, and `src/benchmark_duckpgq_queries.py`
> belong to an older template-based workflow (GraphLite is retired) and must
> **not** be used for formal VLDB 2027 CPQ experiments. Use the
> [paper workload](#paper-workload-formal-remp-benchmark) with the REMP runner.

Use the legacy template benchmark runner to execute workload families over 12 path patterns.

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
and is not a release approval. The archived four-theory candidate can be audited separately:

```bash
python3 scripts/audit_paper_results.py \
  --batch .millennium-query-refresh-full-100-v3 \
  --json-out release/paper-results-audit.json \
  --markdown-out release/paper-results-audit.md
```

Check the audit counters and raw logs for query outcomes.

## Running against the MillenniumDB script directory (Legacy / Non-Formal)

> **Legacy / Non-Formal:** This section documents legacy `src/run_queries.py`
> behavior only and is not used for formal experiments.

You can point the runner at `${MILLENNIUM_ROOT}/evaluation/script`, but expect it to skip the existing workload because those files are not Cypher:

```bash
python3 src/run_queries.py --query-root ${MILLENNIUM_ROOT}/evaluation/script
```

To compare Neo4j with MillenniumDB on the same workload, you still need translated Cypher equivalents of the MillenniumDB queries.

## Paper workload (formal REMP benchmark)

`src/benchmark_millennium_queries.py` is a thin runner/exporter for the source
`regular01`--`regular12` workload. It reuses `benchmark_core.py` and the existing
Neo4j, Spanner Omni and DuckPGQ adapters. Queries are unbounded by default;
`--max-depth 0..8` explicitly selects finite branch expansion for tests only.
The runner preserves source/register semantics and
writes one manifest plus executable branch file per arithmetic, constraint,
path template, and profile combination.

| Arithmetic | Constraints | Queries per dataset/profile |
| --- | --- | ---: |
| LRA | D1–D3 | 36 |
| LIA | D4–D6 | 36 |
| NRA | D7–D9 | 36 |

Use `--arith lra` and `--arith lia` in separate runs. For D7–D9, use
`--arith nra --nra-proposal` with the graph's fixed radius and tolerance. The source runner still accepts `--arith nia` and `--arith all` for
historical experiments. The full launcher selects all four families and uses
the original NRA queries.

The sibling MillenniumDB repository's `evaluation/query_suite.py` supplies
the graph labels, edge types, attributes and register bounds. Pass the NRA
radius and tolerance separately for each graph. The default
`--query-profile both` selects `simple` and `complex`. Keep the profile in
the aggregation key.

`--export-dir` is export-only and never connects to an engine. Without
`--export-dir`, the runner executes the generated branches and records
status, duration and existence hits. Neo4j accepts `--uri`, `--user`,
`--password`, and `--database`; Spanner Omni accepts `--spanner-endpoint`, `--spanner-project`, `--spanner-instance`, `--spanner-database`, and `--spanner-container`; DuckDB/DuckPGQ accept `--duckdb-path` and
`--extension-directory`. `--timeout-seconds` sets the per-operation deadline. Use
`--start-ids-file` for the frozen ordered starts. `--allow-unverified-data` is required for a
test graph without matching metadata.

Export example:

```bash
python3 src/benchmark_millennium_queries.py --engine neo4j --arith nra \
  --nra-proposal --center-radius 25 --trend-epsilon 25 \
  --query-profile both --datasets pokec --export-dir millennium-export
python3 src/benchmark_millennium_queries.py --engine duckpgq --arith lia \
  --datasets telecom --export-dir millennium-export-pgq
```

Set workspace-local temporary and artifact paths before running these commands.

```bash
export CPQ_TMP="$(cd .. && pwd)/.tmp"
mkdir -p "$CPQ_TMP"
export TMPDIR="$CPQ_TMP" TMP="$CPQ_TMP" TEMP="$CPQ_TMP" GOTMPDIR="$CPQ_TMP" SQLITE_TMPDIR="$CPQ_TMP"
export DUCKPGQ_PYTHON="${DUCKPGQ_PYTHON:-python3}"
export DUCKPGQ_EXTENSION_DIR="${DUCKPGQ_EXTENSION_DIR:-}"
```

Prepare an isolated normalized database first (or download pre-built
real/integer `.duckdb` snapshots directly from Google Drive
[`duckpgq/`](https://drive.google.com/drive/folders/1EewuOZhOK8iCkwU9KoGWWr4-VYCpaPw-)
to skip rebuilding from `.qm`):

```bash
python3 src/prepare_millennium_duckdb.py --dataset ldbc01 --arith lra \
  --qm ../MillenniumDB/evaluation/data/ldbc01.qm \
  --database ${CPQ_TMP}/ldbc01-lra.duckdb
```

Prepare a Spanner Omni import bundle from the normalized database (or restore
the pre-loaded 12-database live volume and import markers from Google Drive
[`spanner/`](https://drive.google.com/drive/folders/1xP7_85YUcoaWNjbkbvDrmvj2vzkhLTyL);
Neo4j CSV import bundles are similarly available under
[`neo4j-import/`](https://drive.google.com/drive/folders/10jxrjOQI-7i3Gk-wE3GdvqEFUwV1BsVQ)):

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
  --datasets ldbc01 --arith lra --spanner-max-hops 3 --start-ids N0 \
  --spanner-database cpq_ldbc01_real \
  --spanner-container cpq-millennium-full-spanneromni \
  --spanner-metadata ${CPQ_TMP}/spanner-bundle/metadata.json \
  --results-dir ${CPQ_TMP}/results-spanner
```

The Spanner Omni command above caps repeated segments at three hops for a smoke
test. For cross-engine comparisons, supply the same real start IDs via
`--start-ids-file` (a JSON list). `N0` above is illustrative and must exist
with the source starting label.

`cypher` targets Neo4j, `spanner` targets Spanner Omni, `sql` targets normalized
DuckDB tables, and `sqlpgq` uses native `GRAPH_TABLE` syntax. DuckPGQ was
verified with **DuckDB 1.4.4**; the installed extension crashed on DuckDB
1.5.1. Use a separate compatible environment, as described in the
[DuckDB graph-query guide](https://duckdb.org/docs/current/guides/sql_features/graph_queries).
The exact pinned `v1.4.4/linux_amd64/duckpgq.duckdb_extension` binary used for
benchmarking is hosted publicly on Google Drive under
[`extensions/v1.4.4/linux_amd64/`](https://drive.google.com/drive/folders/1X0HjZ4Rj728wHo0y6I0MYuFcjufFHdWc)
([direct file link](https://drive.google.com/file/d/1Xm-652q_y6jBZiaS_AhM-R-SqNo6df24/view?usp=sharing),
SHA-256 in [`DRIVE_MANIFEST.json`](https://drive.google.com/file/d/1zsT4I0lN6tx9ekOtuaFf6z8luXs-1txw/view?usp=sharing)).
Download it into `$DUCKPGQ_EXTENSION_DIR/v1.4.4/linux_amd64/` and set
`DUCKPGQ_PYTHON` (with `duckdb==1.4.4`) and `DUCKPGQ_EXTENSION_DIR`.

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

The paper uses `--translator remp --register-semantics intended`.
The compiler derives guards, relationship directions and node labels from the
source query. Neo4j 5.26 uses a separate `MATCH` for each step of a branch
without closure. A variable-length segment uses TRAIL semantics and permits relationship
reuse across separate segments. DuckPGQ uses recursive fixed-point `UNION`
state with WALK semantics. Its SQL/PGQ setup materializes single-hop `GRAPH_TABLE` adjacency
into the session temporary table `temp.main.cpq_millennium_adjacency`, then
runs SQL recursion over that table (the materialization time is included in
the query). The tested DuckPGQ 1.4.4 build segfaults when `GRAPH_TABLE` is
nested inside recursive `WITH`, even with `AS MATERIALIZED`, so it is intentionally two
statements. Spanner uses bounded WALK with a default cap of 100 hops per repeated
segment. The result fields `equivalence_class`, `numeric_contract`, and
`bounded_max_hops_per_segment` describe each compiled query. For Spanner queries
without closure the last field is null. The legacy translator and its
`--max-depth` option require the archived source set through
`MILLENNIUM_QUERY_SUITE`.

The historical full launcher records a machine-independent content fingerprint for the
source, translator, and runtime. Set `EXPECTED_QUERY_WORKLOAD_HASH` to the
frozen hash and `FROZEN_STARTS_DIR` to the directory containing the six
`<dataset>.starts-100-seed-0.json` files (available on Google Drive under
[`starts/`](https://drive.google.com/drive/folders/1AM4NUyrOG9H9CetEEU6CGw57P-89WM5e))
to enforce those inputs. The launcher
records a per-dataset SHA-256 for each start file and checks the ordered start
list digest in every result row.

In the archived linear runs, some alternatives used separate requests, and
the runner summed their client times up to termination. Revised NRA translations
submit all alternatives in one request. DuckPGQ's adjacency build and recursive
evaluation each receive their own deadline. Cleanup is recorded separately.
For the paper, each timeout contributes 10 s, and all other executions,
including Neo4j heap failures, contribute measured client time. The slowdown
divides the external engine's geometric mean by MillenniumDB's geometric mean
over the entire group before rounding.

Reproducible local checks:

```bash
.venv/bin/python -m pytest -q tests/test_millennium_pipeline.py tests/test_millennium_runner.py tests/test_millennium_semantics.py tests/test_millennium_unbounded.py
```

The [historical migration review](docs/millennium-translation-review.md) records
validation of the older four-theory workload.
