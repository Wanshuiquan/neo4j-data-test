# Paper data map

This map records the provenance currently available for paper tables and figures. It distinguishes a reproducible source from a confirmed final publication source.

| Paper artifact | Current source | Query/version notes | Filtering/statistics | Status |
|---|---|---|---|---|
| Table 4 / RQ1 (`tab:timeout_analysis`) | MillenniumDB `evaluation/logs/{dataset}/{theory}/{simple,complex}/mid/db.log` (48 logs), and baseline v3 `results/*/*/*/*/*/D*/regular*/benchmark_results.json` (5,184 leaves) | Six datasets; D1–D12; simple + complex; 100 starts; selected mid = QE for LIA/LRA and pure Models for NIA/NRA; Spanner 100-hop | Direct geometric mean of every raw query time, no group median; explicit timeouts = 10,000 ms; script `overleaf/figures/scripts/recompute_rq1.py`; outputs `overleaf/data/rq1_raw_statistics.{csv,json}` | **sources traced; raw-record computation reproduced and table updated** |
| Table 5 / RQ2 (`tab:rq2-preorder-performance`) | Raw MillenniumDB `db.log` files listed by `overleaf/data/latest_raw_manifest.json`; `overleaf/data/table5_regular_templates.csv` is the derived export from `overleaf/figures/scripts/plot_section75.py` | Six datasets × two complexities × 100 starts per regular template; Table 5 uses SUB, QE, and pure Models (LIA/LRA: QE=mid and Models=heavy; NIA/NRA: QE blank and Models=mid) | Explicit timeout without `Execution` is 10,000 ms; a record with `Execution` is retained as successful, including execution over 10 s; each theory/method cell aggregates 43,200 records | raw source and parser are present; paper-to-source confirmation still required |
| RQ3 figures and supporting exports | `overleaf/figures/scripts/plot_section75.py` and files under `overleaf/figures/` | Uses the raw manifest and selected RPQ result root recorded in `overleaf/data/latest_raw_manifest.json` | The script checks expected row counts and records skipped exceptions/timeouts | source present; external absolute paths in manifest require relocation for independent replay |
| Neo4j/DuckPGQ/Spanner comparison batch | `neo4j-evaluation/.millennium-query-refresh-full-100-v3/` | 6 datasets × real/int modes × 2 applicable theories × 3 D constraints × 12 regular templates × 2 complexities × 100 logical queries | Per-template JSON status counters; timeout, overflow, error and unsupported are separate counters | selected baseline source for the current RQ1 raw-record calculation |
| MillenniumDB engine results | `MillenniumDB/evaluation/logs/`, `MillenniumDB/evaluation/results/`, and `MillenniumDB/evaluation/rpq_runs/` | Multiple historical runs and resumed runs exist; the latest manifest points to one selected log tree | Recompute from raw logs with the parser used by the target table; do not combine historical runs without a source map | source families located; final run not selected here |

## Comparison-batch coverage

The candidate comparison batch has 5,184 phase logs and 518,400 logical-query records. This candidate is not the Table 5 source. Real mode contains LRA (D1–D3) and NRA (D7–D9); integer mode contains LIA (D4–D6) and NIA (D10–D12). Each phase log is expected to contain 100 logical queries. This is the concrete interpretation of “six datasets and four theories”; it avoids silently treating real and integer variants as additional graph datasets.

The batch protocol records a 10-second timeout, per-template restarts, seed 0, and the workload hash. Its process status is useful for execution bookkeeping, but exit code zero does not establish that all logical queries succeeded. The machine-readable audit reports status counters from every phase log.

## Historical runs

The conversation history records the approved continuation: 577 batches before interruption and 4,607 after resumption, totalling 5,184 unique leaves in the same v3 result tree. The restart boundary is recorded in v3 full.log at the 2026-10-22 interruption and 2026-10-23 restart. Only D*/regular* leaves are included; 144 old parent-level summary files are excluded.

The 2026-11-04 calculation used group medians and is preserved in Overleaf checkpoint 0b2c16d. On 2026-11-25 the user explicitly replaced that aggregation with direct raw-record geometric means. This calculation supersedes the group-median values; no experiments were rerun.

## Recompute Table 4

From the workspace root:

```bash
neo4j-evaluation/.venv/bin/python overleaf/figures/scripts/recompute_rq1.py
```

The output CSV contains every table cell before rounding. The JSON records source log SHA256 values, a content digest of all baseline leaves, protocol, record counts, timeout policy, and timing fields. Each system contributes 43,200 observations per theory and 172,800 overall. No per-template median or mean is substituted for an individual observation. Alpha is computed from unrounded geometric means.

MillenniumDB raw times are the server's Execution field; baseline times are client duration_ms. Their ratio compares these recorded timing scopes, not matched end-to-end timings. A successful observation above ten seconds is retained. For MDB, Execution takes precedence over a timeout marker; without Execution an explicit timeout contributes 10,000 ms. Baseline timeout status contributes 10,000 ms. Overflow and other errors are not silently discarded: the recomputation rejects such input, and the selected baseline batch has zero such rows.

The Table 5 raw-log policy and its existing data remain unchanged.
