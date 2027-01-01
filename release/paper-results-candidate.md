# Historical v3 comparison candidate

This release entry preserves the earlier v3 comparison batch. See the [paper data map](../docs/paper-data-map.md) for the current six-graph evaluation and its source runs.

| Item | Path |
|---|---|
| Candidate batch | `.millennium-query-refresh-full-100-v3/` |
| Protocol | `.millennium-query-refresh-full-100-v3/protocol.json` |
| Execution status | `.millennium-query-refresh-full-100-v3/status.tsv` |
| Candidate audit (JSON) | `release/paper-results-audit.json` |
| Candidate audit (Markdown) | `release/paper-results-audit.md` |
| Mapping and publication notes | `docs/paper-data-map.md` |
| Reproduction and limitations | `docs/result-audit.md` |

The audit confirms structural coverage and reports per-query status counters. It does not select this batch as the final publication source. Large raw logs, databases, imported CSVs, and historical batches remain outside this release entry; they are referenced by path and should be archived separately with checksums and licensing review.

## Small metadata checksums

- `protocol.json`: `d498773c56e16c17d8e18aba9b45925717a32245dd9ac286062558661aa98ebd`
- `status.tsv`: `e595c07f08b07c825165af51750b832affe22055259e4d0dfb5a18a06d46fa37`

## Scope boundary

The audit report's candidate label records its original structural-audit scope. On 2026-11-25, conversation-history tracing and raw-record recomputation selected this v3 batch for RQ1. The earlier calculation is recorded in `overleaf/data/rq1_raw_statistics.json`. The current paper uses the three run IDs in the [paper data map](../docs/paper-data-map.md).
