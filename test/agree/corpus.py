"""Complete graph/query pairing manifest for MillenniumDB data_test suites."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import hashlib

from source_parser import RawQuery


@dataclass(frozen=True)
class RawGraph:
    """Graph source metadata; parsing is intentionally outside discovery."""
    name: str
    path: Path
    source_sha256: str


@dataclass(frozen=True)
class CorpusPair:
    suite: str
    graph: RawGraph
    query: RawQuery
    graph_role: str  # primary or extra_graph

    @property
    def graph_id(self) -> str:
        return f"{self.suite}/{self._relative_to_suite(self.graph.path)}"

    @property
    def query_id(self) -> str:
        return f"{self.suite}/{self._relative_to_suite(self.query.path)}"

    def _relative_to_suite(self, path: Path) -> str:
        parts = path.parts
        indexes = [i for i, part in enumerate(parts) if part == self.suite]
        if indexes:
            return str(Path(*parts[indexes[-1] + 1:]))
        return path.name

    def manifest_row(self) -> dict[str, str]:
        return {
            "suite": self.suite,
            "graph_id": self.graph_id,
            "query_id": self.query_id,
            "graph_role": self.graph_role,
            "graph_sha256": self.graph.source_sha256,
            "query_sha256": self.query.source_sha256,
        }


def discover_pairs(root: Path) -> list[CorpusPair]:
    """Pair every QM in each data_test suite with every query in that suite.

    The two same-directory fixtures (``data_test_int.qm`` and ``data_test.qm``)
    are deliberately included.  Their query results must be checked by the
    translated runners; an expected CSV is never used to define a pair.
    """
    pairs: list[CorpusPair] = []
    for suite_dir in sorted(root.glob("**/test_suites/data_test*")):
        queries = sorted(suite_dir.rglob("*.mql"))
        graphs = sorted(suite_dir.rglob("*.qm"))
        if not graphs or not queries:
            raise ValueError(f"data_test suite has no graph or query: {suite_dir}")
        for graph_path in graphs:
            raw = graph_path.read_bytes()
            graph = RawGraph(graph_path.stem, graph_path,
                             hashlib.sha256(raw).hexdigest())
            role = "primary" if graph_path.stem == suite_dir.name else "extra_graph"
            for query_path in queries:
                raw = query_path.read_bytes()
                query = RawQuery(query_path, hashlib.sha256(raw).hexdigest(),
                                 raw.decode("utf-8"))
                pairs.append(CorpusPair(suite_dir.name, graph, query, role))
    return pairs


def write_manifest(root: Path, destination: Path) -> list[dict[str, str]]:
    import json
    rows = [p.manifest_row() for p in discover_pairs(root)]
    destination.write_text(json.dumps(rows, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return rows


__all__ = ["RawGraph", "CorpusPair", "discover_pairs", "write_manifest"]
