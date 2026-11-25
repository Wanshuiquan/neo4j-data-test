# Paper results audit

Status: **candidate-not-confirmed-final**

Batch: `neo4j-evaluation/.millennium-query-refresh-full-100-v3`

This report is generated from per-template phase summaries and their benchmark_results.json payloads. Status counts come from the phase summaries and are cross-checked against raw result rows. A zero process exit code is not treated as query success.

## Coverage

- Expected phase logs: 5184
- Observed phase logs: 5184
- Missing: 0
- Unexpected: 0
- Duplicate: 0
- Malformed: 0
- Unknown phase files: 0
- Benchmark payload errors: 0
- Protocol errors: 0

## Aggregate status counts

| Engine | Dataset | Mode | Theory | Phase logs | Queries | OK | Timeout | Overflow | Error | Unsupported |
|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| duckpgq | icij-leak | int | lia | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | icij-leak | int | nia | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | icij-leak | real | lra | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | icij-leak | real | nra | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | ldbc01 | int | lia | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | ldbc01 | int | nia | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | ldbc01 | real | lra | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | ldbc01 | real | nra | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | ldbc10 | int | lia | 72 | 7200 | 7024 | 176 | 0 | 0 | 0 |
| duckpgq | ldbc10 | int | nia | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | ldbc10 | real | lra | 72 | 7200 | 7196 | 4 | 0 | 0 | 0 |
| duckpgq | ldbc10 | real | nra | 72 | 7200 | 6999 | 201 | 0 | 0 | 0 |
| duckpgq | paradise | int | lia | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | paradise | int | nia | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | paradise | real | lra | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | paradise | real | nra | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | pokec | int | lia | 72 | 7200 | 7188 | 12 | 0 | 0 | 0 |
| duckpgq | pokec | int | nia | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | pokec | real | lra | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | pokec | real | nra | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | telecom | int | lia | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | telecom | int | nia | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | telecom | real | lra | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| duckpgq | telecom | real | nra | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| neo4j | icij-leak | int | lia | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| neo4j | icij-leak | int | nia | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| neo4j | icij-leak | real | lra | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| neo4j | icij-leak | real | nra | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| neo4j | ldbc01 | int | lia | 72 | 7200 | 5016 | 2184 | 0 | 0 | 0 |
| neo4j | ldbc01 | int | nia | 72 | 7200 | 6837 | 363 | 0 | 0 | 0 |
| neo4j | ldbc01 | real | lra | 72 | 7200 | 6112 | 1088 | 0 | 0 | 0 |
| neo4j | ldbc01 | real | nra | 72 | 7200 | 6655 | 545 | 0 | 0 | 0 |
| neo4j | ldbc10 | int | lia | 72 | 7200 | 4518 | 2682 | 0 | 0 | 0 |
| neo4j | ldbc10 | int | nia | 72 | 7200 | 6619 | 581 | 0 | 0 | 0 |
| neo4j | ldbc10 | real | lra | 72 | 7200 | 5562 | 1638 | 0 | 0 | 0 |
| neo4j | ldbc10 | real | nra | 72 | 7200 | 6350 | 850 | 0 | 0 | 0 |
| neo4j | paradise | int | lia | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| neo4j | paradise | int | nia | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| neo4j | paradise | real | lra | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| neo4j | paradise | real | nra | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| neo4j | pokec | int | lia | 72 | 7200 | 4953 | 2247 | 0 | 0 | 0 |
| neo4j | pokec | int | nia | 72 | 7200 | 6814 | 386 | 0 | 0 | 0 |
| neo4j | pokec | real | lra | 72 | 7200 | 7056 | 144 | 0 | 0 | 0 |
| neo4j | pokec | real | nra | 72 | 7200 | 6493 | 707 | 0 | 0 | 0 |
| neo4j | telecom | int | lia | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| neo4j | telecom | int | nia | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| neo4j | telecom | real | lra | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| neo4j | telecom | real | nra | 72 | 7200 | 7200 | 0 | 0 | 0 | 0 |
| spanner | icij-leak | int | lia | 72 | 7200 | 6910 | 290 | 0 | 0 | 0 |
| spanner | icij-leak | int | nia | 72 | 7200 | 6892 | 308 | 0 | 0 | 0 |
| spanner | icij-leak | real | lra | 72 | 7200 | 6904 | 296 | 0 | 0 | 0 |
| spanner | icij-leak | real | nra | 72 | 7200 | 6907 | 293 | 0 | 0 | 0 |
| spanner | ldbc01 | int | lia | 72 | 7200 | 2573 | 4627 | 0 | 0 | 0 |
| spanner | ldbc01 | int | nia | 72 | 7200 | 5538 | 1662 | 0 | 0 | 0 |
| spanner | ldbc01 | real | lra | 72 | 7200 | 2815 | 4385 | 0 | 0 | 0 |
| spanner | ldbc01 | real | nra | 72 | 7200 | 4853 | 2347 | 0 | 0 | 0 |
| spanner | ldbc10 | int | lia | 72 | 7200 | 2294 | 4906 | 0 | 0 | 0 |
| spanner | ldbc10 | int | nia | 72 | 7200 | 5229 | 1971 | 0 | 0 | 0 |
| spanner | ldbc10 | real | lra | 72 | 7200 | 2301 | 4899 | 0 | 0 | 0 |
| spanner | ldbc10 | real | nra | 72 | 7200 | 4467 | 2733 | 0 | 0 | 0 |
| spanner | paradise | int | lia | 72 | 7200 | 6934 | 266 | 0 | 0 | 0 |
| spanner | paradise | int | nia | 72 | 7200 | 6887 | 313 | 0 | 0 | 0 |
| spanner | paradise | real | lra | 72 | 7200 | 6915 | 285 | 0 | 0 | 0 |
| spanner | paradise | real | nra | 72 | 7200 | 6888 | 312 | 0 | 0 | 0 |
| spanner | pokec | int | lia | 72 | 7200 | 5503 | 1697 | 0 | 0 | 0 |
| spanner | pokec | int | nia | 72 | 7200 | 6281 | 919 | 0 | 0 | 0 |
| spanner | pokec | real | lra | 72 | 7200 | 6520 | 680 | 0 | 0 | 0 |
| spanner | pokec | real | nra | 72 | 7200 | 6038 | 1162 | 0 | 0 | 0 |
| spanner | telecom | int | lia | 72 | 7200 | 2809 | 4391 | 0 | 0 | 0 |
| spanner | telecom | int | nia | 72 | 7200 | 5989 | 1211 | 0 | 0 | 0 |
| spanner | telecom | real | lra | 72 | 7200 | 4790 | 2410 | 0 | 0 | 0 |
| spanner | telecom | real | nra | 72 | 7200 | 4011 | 3189 | 0 | 0 | 0 |

## Reproduction

```text
python3 scripts/audit_paper_results.py --batch .millennium-query-refresh-full-100-v3
```
