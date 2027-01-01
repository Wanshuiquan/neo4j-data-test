# neo4j-evaluation Agent & Artifact Guide

This repository contains the VLDB 2027 Constraint Path Query (CPQ) three-baseline evaluation framework comparing:

- **DuckPGQ (SQL/PGQ)** — DuckDB `1.4.4` with the `duckpgq` extension
- **Neo4j (Cypher)** — `neo4j:5.26-community`
- **Spanner Omni (GQL)** — `us-docker.pkg.dev/spanner-omni/images/spanner-omni:2026.r2.1-beta`

---

## 1. Project Structure

The layout below mirrors the tracked repository files (plus untracked local runtime artifacts where explicitly noted):

### Formal REMP Benchmark Stack
- `scripts/run_millennium_full.sh` — Historical restart-aware launcher for 3 engines x 6 datasets x 4 arithmetic families (12 constraints, D1--D12) x 2 profiles (`simple`, `complex`) x 12 templates (`regular01`--`regular12`) x 100 starts per group (`restart-per-template-v2`).
- `src/benchmark_millennium_queries.py` — Formal runner/exporter CLI (`--translator remp --register-semantics intended`), workload fingerprinting (`relative-content-v1`), and start-set digest enforcement.
- `src/benchmark_core.py` — Shared `DatasetConfig`, `QueryCase`, `QueryResult`, status normalization (`overflow` vs. `error`), execution loop, and CSV/JSON/summary writers.
- `src/engine_adapters.py` — Neo4j and DuckDB/DuckPGQ adapters, worker process management, split adjacency/query/cleanup timing, and memory/timeout reporting.
- `src/spanner_omni_adapter.py` — Spanner Omni gRPC client adapter, native count preflight validation, container cgroup memory sampling, and server `DEADLINE_EXCEEDED` timeout classification.
- `src/millennium_queries.py` — Source dataset specification loader, aliases (`pokec` -> `soc-pokec`, `paradise` -> `icij-paradise`), arithmetic families, and `PROPERTY_GRAPH_DDL`.
- `src/remp/` — Source-REMP parser, automaton compiler, quantifier elimination, and target-language code generators:
  - Fingerprinted in `workload_fingerprint("remp")`: `ast.py`, `parser.py`, `automaton.py`, `qe.py`, `gql_iso.py`, `benchmark.py`, `geometry.py`.
  - Supporting modules: `__init__.py`, `cli.py`, `coverage.py`, `cypher.py`, `gql.py`, `gql_spanner.py`, `oracle.py`, `qm_graph.py`, `sqlpgq.py`.
  - Native executors (`src/remp/executors/`): `__init__.py`, `cypher_executor.py`, `gql_spanner_executor.py`, `sqlpgq_executor.py`.

### Data Preparation & Import Tooling
- `src/prepare_millennium_duckdb.py` — Builds normalized REAL/INT `.duckdb` snapshots and `.metadata.json` from source `.qm` files (or CSV bundles for large datasets).
- `src/prepare_spanner_omni_import.py` — Exports normalized DuckDB tables into sharded CSV bundles plus `schema.sql` and `metadata.json` for Spanner Omni native CSV import.
- `src/apply_spanner_omni_schema.py` — Applies `schema.sql` (tables and `cpq_graph` property graph) to a Spanner Omni database.
- `src/import_with_neo4j_admin.py` — Offline `neo4j-admin database import full` wrapper with `qm_id` `N`-prefix normalization, `valid_until` numeric coercion, count validation, and shared-start verification.
- `src/import_to_neo4j.py` — Online `cypher-shell` loader for small Neo4j CSV bundles.
- `src/import_millennium_graph.py` — MillenniumDB graph import helper.
- `src/convert_qm_to_csv.py` — Converts `.qm` files into Neo4j CSV bundles (`load.cypher`, `manifest.json`, node/relationship CSVs).
- `src/convert_csv_to_integer.py` — Converts CSV bundles into scaled integer variants (`integer_conversion_stats.json`).
- `src/prepare_neo4j_export_bundle.py` — Export bundle helper for Neo4j CSV artifacts.
- `src/compute_graph_diameters.py` — Computes connected-component and diameter statistics from converted CSV bundles.

### Audit, Verification & Release Scripts
- `scripts/audit_paper_results.py` — Audits a candidate benchmark batch's status counters, protocol metadata, and raw logs.
- `scripts/check_duckpgq_workload.py` — Checks compiled DuckPGQ workload queries.
- `scripts/publication_inventory.py` — Read-only allowlist inventory and `--check-staged` verification before committing.
- `scripts/verify_duckpgq_drop_protocol.py` — Verifies DuckPGQ adjacency-table `DROP TABLE` cleanup timing separation.
- `scripts/summarize_duckpgq_drop_protocol.py` — Summarizes DuckPGQ cleanup verification results.

### Documentation, Configuration & Artifacts
- `README.md` — Top-level workflow guide, raw Zenodo `.qm` provenance, Google Drive artifact links, and release checks.
- `THIRD_PARTY.md` — Third-party dependency records.
- `docs/` — `millennium-natural-language-spec.md`, `millennium-translation-review.md`, `paper-data-map.md`, `reproducibility.md`, `result-audit.md`.
- `docker-compose.yml` — Default Neo4j `5.26-community` compose setup (ports `7474`/`7687`).
- `docker-compose.millennium-full.yml` — Full benchmark compose setup (`cpq-millennium-full-neo4j` on ports `17474`/`17687`, `cpq-millennium-full-spanneromni` with `network_mode: host` on ports `15000..15025`).
- `requirements.txt` — Python dependencies (`neo4j>=5.20,<6`, `matplotlib>=3.8,<4`, `networkit>=11.2,<12`, `duckdb==1.4.4`, `google-cloud-spanner>=3.65`).
- `neo4j/import/` — Tracked bundle metadata (`manifest.json`, `load.cypher`, `integer_conversion_stats.json`) for 6 datasets x `{real, -integer}` (12 bundles). Large CSV payloads are untracked and restored from Google Drive.
- `release/` — `paper-results-audit.json`, `paper-results-audit.md`, `paper-results-candidate.md`.
- `runs/` *(untracked local directory)* — Local benchmark run roots and restored prepared databases/markers (for example `runs/.millennium-full/data/`).

### Testing & Semantic Agreement
- `test/agree/` — Standalone REMP translation agreement harness comparing generated GQL, Cypher, and SQL/PGQ queries against live MillenniumDB outputs across `test_suites/data_test*` (`run.py`, `adapters.py`, `compare.py`, `corpus.py`, `native.py`, `native_sql.py`, `_run_native_sql.py`, `source_parser.py`, `config.example.json`, `config.remp.json`, `requirements-test.txt`, `evidence/mdb-baseline-20261202.json`, and `test_*.py`).
- `tests/` — Unit and integration test suite (`test_converter.py`, `test_duckpgq_drop_protocol.py`, `test_graphlite_integration.py`, `test_import_with_neo4j_admin.py`, `test_millennium_pipeline.py`, `test_millennium_runner.py`, `test_millennium_semantics.py`, `test_millennium_unbounded.py`, `test_millennium_unbounded_duckpgq.py`, `test_prepare_csv.py`, `test_remp_benchmark_agree.py`, `test_remp_core.py`, `test_remp_cypher.py`, `test_remp_gql.py`, `test_remp_sqlpgq.py`, `test_spanner_omni.py`, `test_timing_alignment.py`).

### Legacy / Non-Formal Runners & Modules (DO NOT USE for Formal Experiments)
- `src/millennium_unbounded_cypher.py`, `src/millennium_unbounded_sql.py`, `src/millennium_unbounded_spanner.py` — Legacy unbounded translators.
- `src/benchmark_template_queries.py`, `src/benchmark_duckpgq_queries.py`, `src/benchmark_graphlite_queries.py` — Older template-based benchmark runners (GraphLite is retired).
- `src/run_queries.py` — Generic Cypher directory runner (not used for D1--D12).
- `src/query_template.py`, `src/query_template_conditions.py`, `src/query_template_conditions_lia.py`, `src/query_template_lia.py` — Legacy template definitions.
- `src/test_combinations.py` — Ad-hoc combination script.

---

## 2. Formal Experiment Policy — REMP Benchmark Only

All formal evaluation and artifact-reproduction experiments **MUST ONLY** execute the **REMP benchmark**:

- For the paper, select LRA (D1–D3), LIA (D4–D6), and NRA (D7–D9) separately with `src/benchmark_millennium_queries.py --translator remp --register-semantics intended`. Pass `--nra-proposal` and the fixed thresholds for the revised NRA queries. The paper tables exclude NIA (D10–D12). Both profiles use the same 100 frozen starts on each graph.
- `scripts/run_millennium_full.sh` runs the historical four-theory workload with the original NRA constraints. Use the [reproducibility guide](docs/reproducibility.md) for the paper's settings.

Both compile the authoritative `MillenniumDB/evaluation/query_suite.py` (`WORKLOAD_VERSION = 2`) through `src/remp/benchmark.py`, and compute the path-independent `relative-content-v1` fingerprint (`workload_fingerprint("remp")`) over `MillenniumDB/evaluation/query_suite.py`, `src/millennium_queries.py`, `src/benchmark_millennium_queries.py`, `src/benchmark_core.py`, `src/engine_adapters.py`, `src/spanner_omni_adapter.py`, `scripts/run_millennium_full.sh`, and `src/remp/{ast,parser,automaton,qe,gql_iso,benchmark,geometry}.py`. The revised NRA fingerprint also includes the supplied threshold arguments.

**Explicitly prohibited for formal experiments:**
- `--translator legacy` (rejected on `WORKLOAD_VERSION >= 2`)
- `--max-depth` finite expansion (test-only bounded mode)
- `src/millennium_unbounded_cypher.py`, `src/millennium_unbounded_sql.py`, `src/millennium_unbounded_spanner.py`
- `src/benchmark_template_queries.py`
- `src/benchmark_duckpgq_queries.py`
- `src/benchmark_graphlite_queries.py`
- `src/run_queries.py`

---

## 3. Google Drive Cloud Database Snapshots

All pre-built benchmark snapshots are hosted publicly on Google Drive with sharing set to **Anyone with the link — Reader**. The shared `vldb2027-cpqdata/` root hosts **46 snapshot files totaling 123,768,706,325 B / 115.27 GiB** (37 baseline files for this repository totaling 61,700,651,425 B / 57.46 GiB + 9 MillenniumDB files totaling 62,068,054,900 B / 57.81 GiB), plus 2 root documentation files = **48 files total**:

- **Root folder (`vldb2027-cpqdata/`)**: https://drive.google.com/drive/folders/1Mxp0H9jc4K9AplBZsowEG08jXby5rTAJ (`1Mxp0H9jc4K9AplBZsowEG08jXby5rTAJ`)
- **Restore overview (`README_RESTORE.md`)**: https://drive.google.com/file/d/1ejgpsB2OnLKiQL-Gr5oJpfGkrE6LScMp/view?usp=sharing (`1ejgpsB2OnLKiQL-Gr5oJpfGkrE6LScMp`, 15,633 B)
- **Full inventory & checksums (`DRIVE_MANIFEST.json`)**: https://drive.google.com/file/d/1zsT4I0lN6tx9ekOtuaFf6z8luXs-1txw/view?usp=sharing (`1zsT4I0lN6tx9ekOtuaFf6z8luXs-1txw`, 21,583 B)

> Always use the Google Drive links and `DRIVE_MANIFEST.json` for artifact restoration and SHA-256/MD5 verification.

### Subfolders

The 5 baseline subfolders belonging to this repository total 37 files (57.46 GiB / 61,700,651,425 B); `millenniumdb/` belongs to the sibling `MillenniumDB/` repository (9 files, 57.81 GiB / 62,068,054,900 B):

| Drive Path | Contents | Files | Size | Drive Folder URL |
|---|---|---:|---:|---|
| `spanner/` | `spanner_omni_volume.tar.zst` (all 12 live databases, excluding `import/*` and `logs/*`), `spanner_import_markers.tar.zst`, `MANIFEST.json` | 3 | 30.03 GiB (32,245,953,295 B) | https://drive.google.com/drive/folders/1xP7_85YUcoaWNjbkbvDrmvj2vzkhLTyL |
| `neo4j-import/` | All 12 Neo4j CSV import bundles (6 datasets x real/int, each with `manifest.json`/`load.cypher`) + `MANIFEST.json` | 13 | 24.48 GiB (26,285,589,506 B) | https://drive.google.com/drive/folders/10jxrjOQI-7i3Gk-wE3GdvqEFUwV1BsVQ |
| `duckpgq/` | 6 per-dataset `.tar.zst` archives (each containing real/int `.duckdb`, `.metadata.json`, `.ready`) + `MANIFEST.json` | 7 | 2.92 GiB (3,135,724,216 B) | https://drive.google.com/drive/folders/1EewuOZhOK8iCkwU9KoGWWr4-VYCpaPw- |
| `extensions/` | `v1.4.4/linux_amd64/duckpgq.duckdb_extension` (`v1.4.4/`: `1wg_7-6ufkyKau0WmckyHdTgim46CF6uu`, `linux_amd64/`: `1X0HjZ4Rj728wHo0y6I0MYuFcjufFHdWc`) | 1 | 31.83 MiB (33,375,854 B) | https://drive.google.com/drive/folders/1lczyBj_gCn8A0KfUQX-hHWNfJrZySd9U |
| `starts/` | All 13 cross-engine shared start JSON files (`*.starts-{5,10,100}-seed-0.json`) | 13 | 8.35 KiB (8,554 B) | https://drive.google.com/drive/folders/1AM4NUyrOG9H9CetEEU6CGw57P-89WM5e |
| `millenniumdb/` *(sibling repo)* | 8 MillenniumDB `.tar.zst` archives + `MANIFEST.json` (see `../MillenniumDB/AGENTS.md`) | 9 | 57.81 GiB (62,068,054,900 B) | https://drive.google.com/drive/folders/1FRmjFQR54PF7pw04DwKDnU74cTa1BIPE |

Consult [`DRIVE_MANIFEST.json`](https://drive.google.com/file/d/1zsT4I0lN6tx9ekOtuaFf6z8luXs-1txw/view?usp=sharing) for every per-file Drive ID, URL, exact byte size, SHA-256, and MD5 checksum.

---

## 4. VM Restore Commands & Engine-Specific Notes

Before downloading any archive, create a workspace-local temporary directory (`WORK_TMP`) and point all temp environment variables at it (never write scratch archives to `/tmp` or `/var/tmp`):

```bash
export WORK_TMP="$PWD/.tmp/cpq-restore"
mkdir -p "$WORK_TMP"
export TMPDIR="$WORK_TMP" TMP="$WORK_TMP" TEMP="$WORK_TMP" GOTMPDIR="$WORK_TMP" SQLITE_TMPDIR="$WORK_TMP"
```

Every download below shows **`gdown`** (unauthenticated public download). If you prefer the authenticated CLI, substitute `gdrive readonly download <FILE_ID> --out <DEST_PATH>`. Always verify downloaded archives against the SHA-256 values in `DRIVE_MANIFEST.json`, and remove `$WORK_TMP` after extraction.

### DuckPGQ (`duckdb==1.4.4`)
- **Version pin**: You **MUST** use **`duckdb==1.4.4`** with the matching `duckpgq.duckdb_extension`. Never use DuckDB `1.5.x` (loading the extension crashes).
- **Restore example (`pokec`)**:
  ```bash
  mkdir -p runs/.millennium-full/data "$HOME/.duckdb/extensions/v1.4.4/linux_amd64"

  # Public unauthenticated download via gdown:
  gdown 1ga143kOF_lWlETpK4PFfIk-UmHf3cU7Q -O "$WORK_TMP/pokec-duckpgq.tar.zst"
  gdown 1Xm-652q_y6jBZiaS_AhM-R-SqNo6df24 -O "$HOME/.duckdb/extensions/v1.4.4/linux_amd64/duckpgq.duckdb_extension"
  gdown 1FxPjzHALzQDnRP4DuWE-ThZYs-oASCGL -O "runs/.millennium-full/data/pokec.starts-5-seed-0.json"
  gdown 1T71eb7X0pzjjqLLXQtPId1Y85BT0yOtz -O "runs/.millennium-full/data/pokec.starts-10-seed-0.json"
  gdown 1EONVeCSI7Qz6qGMlN5GxZOLWoiU9EgP_ -O "runs/.millennium-full/data/pokec.starts-100-seed-0.json"

  # Alternative authenticated CLI:
  # gdrive readonly download 1ga143kOF_lWlETpK4PFfIk-UmHf3cU7Q --out "$WORK_TMP/pokec-duckpgq.tar.zst"
  # gdrive readonly download 1Xm-652q_y6jBZiaS_AhM-R-SqNo6df24 --out "$HOME/.duckdb/extensions/v1.4.4/linux_amd64/duckpgq.duckdb_extension"

  tar -I zstd -xf "$WORK_TMP/pokec-duckpgq.tar.zst" -C runs/.millennium-full/data
  ```
- Pass `--extension-directory "$HOME/.duckdb/extensions"` (or set `DUCKPGQ_EXTENSION_DIR`) when running benchmarks. Note that `scripts/run_millennium_full.sh` defaults `DATA_ROOT` to `.millennium-full/data`, so pass `DATA_ROOT="$PWD/runs/.millennium-full/data"` (and `FROZEN_STARTS_DIR="$PWD/runs/.millennium-full/data"` when enforcing frozen starts) if you extract into `runs/.millennium-full/data`.
- **Two-statement execution & timing**: DuckPGQ `1.4.4` segfaults if `GRAPH_TABLE` is nested inside recursive `WITH` (even with `AS MATERIALIZED`). Each compiled query therefore materializes single-hop adjacency into `temp.main.cpq_millennium_adjacency` first, then executes recursive SQL over it. `adjacency_build_ms` and `query_execution_ms` are timed separately with `duration_ms = adjacency_build_ms + query_execution_ms`, **excluding** the separate `DROP TABLE IF EXISTS temp.main.cpq_millennium_adjacency` cleanup (`cleanup_duration_ms`). Each statement receives its own timeout.

### Neo4j (`neo4j:5.26-community`)
- **Container image**: Pull directly from Docker Hub: `docker pull neo4j:5.26-community`.
- **Restore & import example (`soc-pokec`)**:
  ```bash
  mkdir -p neo4j/import

  # Public unauthenticated download via gdown:
  gdown 14SiKx7mrfW-xC77KcH_FAmsfqb15MzgJ -O "$WORK_TMP/soc-pokec.tar.zst"
  gdown 1-r-ukcmeWt9dcAmpb27FoRSd0SwLvafL -O "$WORK_TMP/soc-pokec-integer.tar.zst"

  # Alternative authenticated CLI:
  # gdrive readonly download 14SiKx7mrfW-xC77KcH_FAmsfqb15MzgJ --out "$WORK_TMP/soc-pokec.tar.zst"
  # gdrive readonly download 1-r-ukcmeWt9dcAmpb27FoRSd0SwLvafL --out "$WORK_TMP/soc-pokec-integer.tar.zst"

  tar -I zstd -xf "$WORK_TMP/soc-pokec.tar.zst" -C neo4j/import
  tar -I zstd -xf "$WORK_TMP/soc-pokec-integer.tar.zst" -C neo4j/import
  ```
- Import bundles using `src/import_with_neo4j_admin.py` (which only resets the `neo4j` service container, avoiding deletion of the Spanner Omni volume).
- **ICIJ & dataset-specific flags (mandatory)**: When importing `icij-leak*` and `icij-paradise*`, you **MUST** pass `--expected-metadata` (matching `scripts/run_millennium_full.sh`) so `valid_until` descriptive text is coerced to its trailing year and numeric-only `qm_id` node IDs/endpoints receive the `N` prefix, keeping values and IDs aligned with MillenniumDB, DuckPGQ, and Spanner Omni. Follow `scripts/run_millennium_full.sh` for extra `neo4j-admin` flags:
  - `paradise`: `--skip-bad-relationships`
  - `icij-leak`: `--skip-bad-relationships --multiline-fields`
  - `ldbc10`: `--skip-duplicate-nodes --skip-bad-relationships --bad-tolerance 5000000`

### Spanner Omni (`us-docker.pkg.dev/spanner-omni/images/spanner-omni:2026.r2.1-beta`)
- **Container image**: Pull directly from Google Artifact Registry: `docker pull us-docker.pkg.dev/spanner-omni/images/spanner-omni:2026.r2.1-beta`.
- **Restore volume (must recreate empty `/vol/import` and `/vol/logs`)**:
  ```bash
  # The archived snapshot uses volume name neo4j-evaluation_millennium_full_spanner.
  # If launching via scripts/run_millennium_full.sh (COMPOSE_PROJECT_NAME=cpq-millennium-full),
  # restore into cpq-millennium-full_millennium_full_spanner instead.
  SPANNER_VOLUME="${SPANNER_VOLUME:-neo4j-evaluation_millennium_full_spanner}"
  docker volume create "$SPANNER_VOLUME"

  # Public unauthenticated download via gdown:
  gdown 11s1Rn10T6om5H1BcetutTyj8cyCfcxib -O "$WORK_TMP/spanner_omni_volume.tar.zst"
  gdown 1tKtPNpEt500tD36ZrWWqkjkkij0ls_Zi -O "$WORK_TMP/spanner_import_markers.tar.zst"

  # Alternative authenticated CLI:
  # gdrive readonly download 11s1Rn10T6om5H1BcetutTyj8cyCfcxib --out "$WORK_TMP/spanner_omni_volume.tar.zst"
  # gdrive readonly download 1tKtPNpEt500tD36ZrWWqkjkkij0ls_Zi --out "$WORK_TMP/spanner_import_markers.tar.zst"

  zstd -dc "$WORK_TMP/spanner_omni_volume.tar.zst" | docker run --rm -i \
    -v "${SPANNER_VOLUME}:/vol" alpine \
    sh -c 'mkdir -p /vol/import /vol/logs && tar -C /vol -xf -'
  mkdir -p runs/.millennium-full/data/spanner
  tar -I zstd -xf "$WORK_TMP/spanner_import_markers.tar.zst" -C runs/.millennium-full/data/spanner
  ```
- **Networking**: Spanner Omni runs with `network_mode: host` and occupies ports **`15000..15025`**. Do not run another Spanner instance on the same VM simultaneously.
- **Bounded repeated-segment semantics**: By default, `--spanner-max-hops 100` caps repeated segments at 100 hops (`path_mode="bounded_approximation"`, `requested_path_mode="unbounded"`). Queries without star or positive closure preserve WALK edge reuse. Numeric precision can still affect results.

---

## 5. General Evaluation Protocol

1. **Timing & timeout semantics**:
   - All baseline runners record `timing_scope="client_end_to_end"`.
   - Timeouts follow engine/server timeout errors (`timeout_source="server_error"` on Neo4j and Spanner Omni; DuckPGQ additionally supports `watchdog_kill_after_interrupt_grace` only if the interrupt grace window expires). Do **not** override a completed engine response to `timeout` using a client wall-clock duration heuristic.
   - DuckPGQ out-of-memory failures are recorded as `status="error"`.
   - Integer overflow errors are classified separately as `status="overflow"` (tolerated alongside `ok` and `timeout`, distinct from `error`).
   - Revised NRA sends all alternatives in one request. Separate linear requests contribute the sum of their measured client durations up to termination. DuckPGQ includes adjacency construction and recursive evaluation and records cleanup separately.
   - Score timeouts at 10 s in the paper. Keep measured time for all other executions, including Neo4j heap failures. Compute the ratio from whole-group geometric means before rounding.
2. **Register / numeric semantics**: Always use the default `--register-semantics intended`, which preserves floating-point register values aligned with the fixed MillenniumDB `double` registers (do not use legacy integer truncation `source` semantics for formal runs). Telecom INT datasets use scale `1000` (with banker's rounding `int(round(v * 1000))`); legacy `x10` bundles are invalid.
3. **Restart protocol**: Formal runs use `execution_protocol="restart-per-template-v2"`. Restart the server or worker between 100-start groups through the orchestration layer. The direct runner records the chosen protocol.
4. **Frozen starts & workload fingerprints**: Use `--start-ids-file` with the ordered `<dataset>.starts-100-seed-0.json` from Drive `starts/` and verify the start and workload fingerprints in the result rows. The historical launcher supports `FROZEN_STARTS_DIR` and `EXPECTED_QUERY_WORKLOAD_HASH` and records per-dataset start-file digests.
5. **Storage & scheduling**: Bind-mount databases and CSV import directories from host local SSD storage (avoid container `overlayfs`), and execute engines strictly **serially** on any single VM to avoid CPU, memory, and disk-I/O contention.
6. **Inventory & checksums**: Refer to [`DRIVE_MANIFEST.json`](https://drive.google.com/file/d/1zsT4I0lN6tx9ekOtuaFf6z8luXs-1txw/view?usp=sharing) and [`README_RESTORE.md`](https://drive.google.com/file/d/1ejgpsB2OnLKiQL-Gr5oJpfGkrE6LScMp/view?usp=sharing) in the Google Drive root folder for the complete cross-engine snapshot inventory and integrity hashes.
