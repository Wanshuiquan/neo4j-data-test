# Candidate paper results

This release entry identifies the current comparison batch for review. It is a candidate and is not labelled as the final paper dataset.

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

The audit report's candidate label records its original structural-audit scope. On 2026-11-25, conversation-history tracing and raw-record recomputation selected this v3 batch for RQ1. The source map and calculation are now recorded in `docs/paper-data-map.md` and `overleaf/data/rq1_raw_statistics.json`. This batch is not the raw `db.log` source for Table 5; MillenniumDB logs remain separate.
