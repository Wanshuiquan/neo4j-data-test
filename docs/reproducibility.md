# Reproducibility guide

This guide describes the three supported entry points for the MillenniumDB workload migration: a small smoke run, the restart-aware full run, and statistics from an existing result batch.

## Source and data provenance

The runner reads the sibling checkout's `MillenniumDB/evaluation/query_suite.py`
or a frozen copy specified by `MILLENNIUM_QUERY_SUITE`. Use the source and
starts listed in the batch manifest. The full launcher uses remp with intended
register semantics. Record the workspace-relative file list and content hashes
with the batch, including any modified source files. The repository does not
bundle the MillenniumDB source or the large graph inputs.

For the MillenniumDB executable used by the source experiment, the local
CMake configuration requires CMake 3.12 or newer and C++17. It declares ICU,
OpenSSL (ssl and crypto), Z3, and ncursesw; the repository also contains
bundled antlr4-runtime 4.13.1 and Boost 1.82 sources. The source runner expects
the resulting binary at `build/Release/bin/mdb`. From the project root, the
observed build shape is:

```bash
cmake -S "$MILLENNIUM_ROOT" -B "$MILLENNIUM_ROOT/build/Release" \
  -DCMAKE_BUILD_TYPE=Release
cmake --build "$MILLENNIUM_ROOT/build/Release" --target mdb --parallel 2
```

These commands are derived from the local CMake configuration and were not a
fresh-build verification in this checkout. The baseline comparison only needs
`evaluation/query_suite.py`; compiling MillenniumDB is required for reproducing
the source engine's own measurements.

The six logical datasets are ldbc01, ldbc10, pokec, paradise, icij-leak, and telecom. pokec and paradise are aliases for soc-pokec and icij-paradise in converted bundles. Source QM files are expected under ../MillenniumDB/evaluation/data/. The full launcher also references ../MillenniumDB/integer-benchmark-d1d5-lia-lra/data/ for integer inputs; inspect SOURCE_INT_ROOT before starting.

The source workload has twelve constraints and twelve regular templates:

| Arithmetic family | Constraints |
| --- | --- |
| LRA | D1--D3 |
| LIA | D4--D6 |
| NRA | D7--D9 |
| NIA | D10--D12 |

With simple and complex profiles, this is 24 constraint/profile groups and 288 logical query groups per dataset. The formal full protocol samples 100 starts for each group. Telecom integer attributes use scale 1000; other integer datasets use the source integer representation. The checked-in integer conversion metadata records scale 1000 for telecom and scale 1 for the other historical integer bundles. These scale-1 bundles are historical artifacts; use the source runner and its recorded scale for a fresh reproduction and do not silently substitute an old bundle.

## Environment and baselines

Use Python 3.10 or newer and Docker. Create the project environment before running the launcher:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip install pytest
```

The default Neo4j compose file uses Neo4j 5.26-community; the full launcher uses a separate compose project and ports.

GraphLite is a legacy historical baseline and is not an active full-run baseline. The current three-engine comparison uses Neo4j, DuckPGQ, and Spanner Omni. DuckPGQ was verified with DuckDB 1.4.4 and a matching local extension. requirements.txt pins DuckDB 1.4.4; record the interpreter and extension paths used for each run. The matching DuckPGQ extension source/download was not independently verified; treat its origin and SHA256 as a release blocker and record them in the result archive. Historical examples /tmp/cpq-duckpgq-venv-144 and /tmp/cpq-duckpgq-ext-144 are machine-local artifacts.

Spanner Omni is optional. The compose file pins image
`us-docker.pkg.dev/spanner-omni/images/spanner-omni:2026.r2.1-beta`. Record the
image digest with results. For repeated segments, the Spanner translation
caps WALK at 100 hops per segment by default. Neo4j 5.26 uses TRAIL within
each variable-length segment. The star-free translations preserve WALK
in both engines. Inspect the per-query equivalence and arithmetic fields.

Leaks includes nodes with both Intermediary and Officer labels. The Neo4j
admin import adds both labels to the node. DuckPGQ and Spanner preserve
the packed label field from their prepared snapshots and use exact label
tokens in the generated predicates.

## Entry point 1: smoke validation

The formal smoke gate uses ten starts per query on Pokec and exercises the
three active engines. It uses a new result root and only the Pokec dataset:

```bash
cd neo4j-evaluation
RUN_ROOT="$PWD/.millennium-publish-smoke-pokec-10"
mkdir -p "$RUN_ROOT"
nohup env RUN_ROOT="$RUN_ROOT" DATASET_ORDER=pokec ENGINE_FILTER=all \
  SAMPLE_SIZE=10 QUERY_TIMEOUT_SECONDS=10 \
  bash scripts/run_millennium_full.sh \
  > "$RUN_ROOT/full.log" 2>&1 &
```

Wait for the launcher to finish, then inspect `status.tsv`, per-query result
rows, and phase logs before promoting the run. A one-start direct runner
command is useful only for setup debugging. Use the same start IDs and path
mode for a cross-engine comparison. `--export-dir` checks generated Cypher,
GQL, SQL, and SQL/PGQ without connecting to an engine.

## Entry point 2: full experiment

The restart-aware entry point is:

```bash
cd neo4j-evaluation
export TMPDIR="$(cd .. && pwd)/.tmp"
mkdir -p "$TMPDIR"
export TMP="$TMPDIR" TEMP="$TMPDIR" GOTMPDIR="$TMPDIR" SQLITE_TMPDIR="$TMPDIR" PYTHONDONTWRITEBYTECODE=1
RUN_ROOT="$PWD/.millennium-publish-full-100"
mkdir -p "$RUN_ROOT"
nohup env RUN_ROOT="$RUN_ROOT" ENGINE_FILTER=all \
  EXPECTED_QUERY_WORKLOAD_HASH="$EXPECTED_QUERY_WORKLOAD_HASH" FROZEN_STARTS_DIR="$FROZEN_STARTS_DIR" \
  DATASET_ORDER="ldbc01 paradise icij-leak pokec ldbc10 telecom" \
  SAMPLE_SIZE=100 QUERY_TIMEOUT_SECONDS=10 \
  bash scripts/run_millennium_full.sh \
  > "$RUN_ROOT/full.log" 2>&1 &
```

Set `EXPECTED_QUERY_WORKLOAD_HASH` and `FROZEN_STARTS_DIR` from the frozen
manifest. The launcher covers six datasets, three engines, both profiles,
twelve constraints, twelve templates, and 100 starts per group. It writes the
protocol marker, per-dataset starts hashes, phase logs, status table, per-query
results, and aggregate CSV/JSON under `RUN_ROOT`. Resume with the same source,
translator, protocol, and start files. Archived legacy batches have a separate
fingerprint scheme and result root.

Timeouts are expected and remain in raw results. Integer overflow errors are retained as a separate `overflow` status and counted separately from ordinary `error` rows; they are not silently removed. For the MillenniumDB raw db.log rule, a record containing Execution is a successful measurement even if its duration exceeds ten seconds; only an explicit timeout without Execution receives the timeout value. This rule applies to source db.log parsing and must not be applied to baseline CSV without inspecting status fields.

## Entry point 3: statistics from an existing batch

Do not mix batches. Select one result root, read protocol.json and status.tsv, and aggregate only rows whose metadata matches the protocol: workload fingerprint, arithmetic, profile, constraint, template, dataset, engine, and sample size. Each completed group already contains benchmark_results.csv, mean_duration_by_query.csv, and JSON equivalents. Raw phase logs remain authoritative for diagnosing errors and timeouts.

Run the batch audit before aggregating it:

```bash
python3 scripts/audit_paper_results.py \
  --batch .millennium-query-refresh-full-100-v3 \
  --json-out release/paper-results-audit.json \
  --markdown-out release/paper-results-audit.md
```

Then inspect the publication allowlist and, after deliberate staging, its blobs:

```bash
python3 scripts/publication_inventory.py
python3 scripts/publication_inventory.py --check-staged
```

A process exit code of zero does not prove every query succeeded. Inspect per-query status, error, and timeout fields. The .millennium-query-refresh-full-100-v3 batch is a candidate for audit, not a final paper batch solely because its status rows have exit code zero. Keep the paper table mapping, source commit, data manifest checksums, timeout rule, statistics script/version, and excluded groups with the selected result archive.

## Release checklist

- Record the MillenniumDB commit and dirty-source status.
- Record QM locations, integer scaling, converted-bundle manifests, and checksums.
- Record engine image/library versions and local extension provenance.
- Keep smoke, full, and paper-statistics outputs in separate roots.
- Publish selected result artifacts and provenance; retain full raw logs in a separately documented archive.
- Check staged files and large-file exclusions before committing.
- Add license and citation metadata only after authorship, DOI, and redistribution permissions are confirmed.
