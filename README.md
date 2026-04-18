# Benchmarking List Processing with MillenniumDB datasets and queries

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

The workload files in `/home/heyang-li/research/MillenniumDB/evaluation/script` are MillenniumDB-specific Python modules and query strings, not Cypher. They cannot be sent directly to Neo4j without translation. The benchmark runner will detect those files and record them as skipped rather than pretending to execute them.

## Setup

1. Install Python dependencies.

```bash
python3 -m pip install -r requirements.txt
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

Use the template benchmark runner to execute the fixed 5 templates x 12 patterns workload.

Neo4j:

```bash
python3 src/benchmark_template_queries.py --engine neo4j --datasets ldbc01 --sample-size 100
```

Graphlite (separate entrypoint):

```bash
python3 src/benchmark_graphlite_queries.py --datasets ldbc01 --sample-size 100 --skip-import
```

Optional scaffold mode (synthetic timings):

```bash
python3 src/benchmark_graphlite_queries.py --datasets ldbc01 --sample-size 100 --skip-import --allow-scaffold
```

DuckPGQ (separate entrypoint):

```bash
python3 src/benchmark_duckpgq_queries.py --datasets ldbc01 --sample-size 100 --skip-import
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

## Running against the MillenniumDB script directory

You can point the runner at `/home/heyang-li/research/MillenniumDB/evaluation/script`, but expect it to skip the existing workload because those files are not Cypher:

```bash
python3 src/run_queries.py --query-root /home/heyang-li/research/MillenniumDB/evaluation/script
```

To compare Neo4j with MillenniumDB on the same workload, you still need translated Cypher equivalents of the MillenniumDB queries.
