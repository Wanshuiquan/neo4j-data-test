# Third-party dependencies and data

This file records what the repository consumes. It does not grant or infer
redistribution rights. Before release, confirm each upstream license and the
license of every dataset archive.

| Component | Version or source used | Evidence / reference | Release action |
| --- | --- | --- | --- |
| Neo4j | Docker image neo4j:5.26-community | docker-compose.yml; https://neo4j.com/docs/operations-manual/current/docker/ | Confirm the applicable Community Edition terms and include the image digest. |
| DuckDB | 1.4.4 | requirements.txt; https://duckdb.org/docs/ | Preserve the pinned version and record the DuckPGQ extension build. |
| DuckPGQ extension | Local extension matching DuckDB 1.4.4 | README.md and reproducibility.md | Record download/build source and checksum; no extension artifact is bundled. |
| Spanner Omni | Image us-docker.pkg.dev/spanner-omni/images/spanner-omni:2026.r2.1-beta | docker-compose.millennium-full.yml | Record the exact digest and verify Google Cloud terms before publication. |
| MillenniumDB | Observed local source commit b51c4b0d1ce60eb048b80f71d7f5597d3bc1bc8c | sibling checkout; https://github.com/MillenniumDB/MillenniumDB | Remote containment was not verified in the observed checkout; publish a source snapshot or git bundle for this exact commit. |
| Python packages | neo4j, matplotlib, networkit, google-cloud-spanner | requirements.txt and PyPI metadata | Preserve the lock/version information used for the result batch. |
| QM datasets | ICIJ Leaks, ICIJ Paradise, LDBC01, LDBC10, Pokec, Telecom | Dataset links in README.md; Zenodo records 19634094 and 17314547 | Confirm each record's data license and redistribution permission; publish SHA256 values for downloaded inputs. |

The repository currently does not add a project license or citation file because
author, DOI, and redistribution information has not been confirmed. That is a
release blocker, not permission to omit third-party notices.

For an audit archive, record:

- the exact source commit or source snapshot;
- Docker image digests and Python package versions;
- DuckPGQ extension origin and SHA256;
- QM download URLs, file sizes, and SHA256 values;
- the license or redistribution decision for each dataset.

Do not commit database directories, full CSV/QM inputs, local virtual
environments, Copilot history, or historical result trees merely to satisfy
this inventory.
