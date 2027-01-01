# Paper data map

The current paper reports 129,600 instances across six graphs, LRA, LIA and
the revised NRA templates, with both profiles and the same 100 ordered
seed-0 starts per graph. NIA and the original D7–D9 are excluded. The three
external engines contribute 388,800 executions. Native MillenniumDB
alternatives bring the constrained total to 734,400, with 7,200 additional
edge-only RPQ controls.

| Archived run | Records used |
| --- | --- |
| `cpq-v2-20261212-01` | LRA and LIA external-engine runs and MillenniumDB explicit sets (LIGHT), plus the edge-only RPQs |
| `cpq-nra-20261230-01` | Revised D7–D9 for all three baseline engines, with MillenniumDB explicit sets (LIGHT) and semantic entailment (MID) |
| `cpq-linear-20261231-01` | MillenniumDB Bounds (MID) and semantic entailment (HEAVY) for LRA and LIA |

In the experiment workspace, the verified raw records live under
`runs/four-vm/<run-id>/verified/`. The source and runtime manifests identify
the tested builds. The final linear run used a separate Release
build. MillenniumDB now includes the same independent-interval optimization
for Bounds. The archived build hashes and original patch are recorded in
`review/linear-cloud/README.md` and `review/bounds-experiment/fast-intervals.patch`.

| Paper section | Summary and inputs in the experiment workspace |
| --- | --- |
| RQ1 cross-engine latency and completion | `overleaf/data/results-merged/paired.csv`. Uses Bounds for LRA and LIA and semantic entailment for NRA. Q3, Q7, Q8 and Q9 are reported separately because they have no closure. |
| RQ2 native preorders | `overleaf/data/results-merged/native.csv`. Includes the recorded native alternatives for each theory. |
| RQ3 performance factors and RPQ controls | `overleaf/data/results-merged/rpq.csv` and `overleaf/figures/run-time/v2-nonia/boxplots.csv`. |
| Appendix timing and workload tables | `overleaf/data/results-merged/{timers,coverage,empty-configurations}.csv`. |
| Recompute and verify | `review/linear-cloud/{merged,verify_merge,paper_tables,plot_optimized}.py` and `runs/optimized-merged/`. |

Each timeout contributes 10,000 ms. Every other execution contributes its
recorded client time, including the 50 Neo4j heap failures. Count those heap
failures separately from timeouts. For each group, compute the geometric
mean across all instances for each engine. Divide the external geometric
mean by MillenniumDB's before rounding.

For the NRA run, the Spanner translator was updated after the first six
groups to share repeated expressions in D7. Preserve each group's recorded
workload fingerprint. To check a regenerated query, compare its source and
query digests at the same start. Spanner binds the start via a parameter
during execution, whereas a single-start export uses the literal start ID.

## Historical records

The [earlier v3 candidate](../release/paper-results-candidate.md) contains
518,400 external executions, including NIA and the original D7–D9. Its
[structural audit](result-audit.md) covers 5,184 groups. The December 12 run
listed above supplies the external linear results and native explicit sets. Reproduction
commands and threshold values for the current workload are in the
[reproducibility guide](reproducibility.md).
