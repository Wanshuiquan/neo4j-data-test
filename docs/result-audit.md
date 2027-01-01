# Result audit and reproduction

> This audit checks the historical 5,184-group v3 batch, including NIA and the original D7–D9. See the [paper data map](paper-data-map.md) for the current evaluation and its three source runs.

Use the audit tool from `neo4j-evaluation`:

```text
python3 scripts/audit_paper_results.py \
  --batch .millennium-query-refresh-full-100-v3 \
  --json-out release/paper-results-audit.json \
  --markdown-out release/paper-results-audit.md
```

The tool reads the batch protocol, status file, per-template phase summaries, and the corresponding raw benchmark result JSON payloads. It does not modify the batch, database files, imported CSVs, or paper sources. Phase logs may contain progress text before their final JSON object; the parser accepts that runner format.

The audit checks the expected key set and reports missing, unexpected, duplicate, and malformed phase logs. The twelve expected Neo4j import logs are listed separately; any other unrecognised phase file is an error. It sums `ok`, `timeout`, `overflow`, `error`, and `unsupported` from each phase JSON. Every phase is expected to report exactly 100 logical queries. It also validates each `benchmark_results.json` for 100 distinct start IDs, engine/dataset/theory/template identity, seed 0, workload hash, timeout, path-mode semantics, Spanner bound, and agreement with the phase status counters. A process exit code of zero is never converted into an `ok` count.

The archived v3 candidate has complete structural coverage: 5,184 phase logs, 72 engine/dataset/mode/theory groups, and 518,400 logical queries. It contains timeouts, including substantial timeout rates for some Neo4j and Spanner groups. No conclusion that the batch is the final paper batch is encoded by the tool; its report status is `candidate-not-confirmed-final`.

The protocol schema is checked for restart-per-template-v2, sample size 100, seed 0, a 10-second timeout, Spanner bound 100, both query profiles, and a 64-hex-digit workload hash. The command returns non-zero for protocol, missing, unexpected, duplicate, malformed, unknown, non-100, or payload-validation failures. A synthetic malformed phase test was run and correctly returned non-zero. The audit is a coverage and status audit, not a semantic-result oracle. It does not compare result cardinalities across engines, re-run queries, or prove that a timeout is caused by the database rather than the runner. Overflow is retained as its own counter so that the paper can state how it was handled. The candidate release records SHA256 values for the small protocol and status metadata; large database and CSV trees are intentionally not hashed by default.
