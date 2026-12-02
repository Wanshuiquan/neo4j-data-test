"""Live Spanner Omni (2026.r2.1-beta) GQL Executor speaking the `test/agree` protocol.

Reads a `test/agree` execution request JSON from stdin:
  {
    "case_id": "...",
    "target": "gql",
    "source_query": "...",
    "query_path": "/abs/path/case.mql",
    "graph_path": "/abs/path/graph.qm",
    "source_sha256": "...",
    "graph_sha256": "...",
    "query": "GRAPH remp_graph MATCH ...",
    "params": {}
  }

Loads `graph_path` into an isolated Spanner Omni database `agree_<sha256[:16]>`
(reusing the read-only DB if already atomically loaded for that exact `graph_sha256`),
executes `query` verbatim via `google-cloud-spanner`, and writes one JSON result to stdout:
  {
    "engine": "Spanner Omni 2026.r2.1-beta",
    "target": "gql",
    "columns": [...],
    "rows": [...]
  }
"""
from __future__ import annotations

from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Mapping

from ..qm_graph import QmGraph, parse_qm_file


ENGINE_NAME = "Spanner Omni 2026.r2.1-beta"
DEFAULT_ENDPOINT = "127.0.0.1:15000"
DEFAULT_CONTAINER = "agree-test-spanneromni"
DEFAULT_PROJECT = "default"
DEFAULT_INSTANCE = "default"


REMP_SPANNER_DDL: tuple[str, ...] = (
    """CREATE TABLE RempNode (
        node_id STRING(MAX) NOT NULL,
        labels_pipe STRING(MAX) NOT NULL,
        is_literal BOOL NOT NULL,
        props JSON NOT NULL
    ) PRIMARY KEY (node_id)""",
    """CREATE TABLE RempDirEdge (
        src_id STRING(MAX) NOT NULL,
        dst_id STRING(MAX) NOT NULL,
        edge_id INT64 NOT NULL,
        dir STRING(8) NOT NULL,
        edge_label STRING(MAX) NOT NULL,
        is_literal_attr_edge BOOL NOT NULL,
        props JSON NOT NULL
    ) PRIMARY KEY (src_id, dst_id, edge_id, dir)""",
    """CREATE TABLE RempMeta (
        meta_key STRING(MAX) NOT NULL,
        meta_val STRING(MAX) NOT NULL
    ) PRIMARY KEY (meta_key)""",
    """CREATE PROPERTY GRAPH remp_graph
    NODE TABLES (
        RempNode AS Node
        KEY (node_id)
        LABEL Node PROPERTIES ALL COLUMNS
    )
    EDGE TABLES (
        RempDirEdge AS DirEdge
        KEY (src_id, dst_id, edge_id, dir)
        SOURCE KEY (src_id) REFERENCES Node (node_id)
        DESTINATION KEY (dst_id) REFERENCES Node (node_id)
        LABEL DirEdge PROPERTIES ALL COLUMNS
    )""",
)


def _import_spanner():
    try:
        from google.cloud import spanner
        from google.cloud.spanner_v1 import param_types
        from google.cloud.spanner_v1.data_types import JsonObject
        return spanner, param_types, JsonObject
    except ImportError as exc:
        raise RuntimeError(
            "google-cloud-spanner is required to run gql_spanner_executor "
            "(use neo4j-evaluation/runs/.venv/bin/python)"
        ) from exc


def database_name_for_sha256(graph_sha256: str) -> str:
    """Deterministic isolated Spanner database name for a unique `.qm` graph hash."""
    clean = "".join(ch for ch in graph_sha256.lower() if ch in "0123456789abcdef")
    if len(clean) < 16:
        clean = hashlib.sha256(graph_sha256.encode("utf-8")).hexdigest()
    return f"agree_{clean[:16]}"


def _infer_param_types(params: Mapping[str, Any], param_types_mod: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in params.items():
        if isinstance(v, bool):
            out[k] = param_types_mod.BOOL
        elif isinstance(v, int):
            out[k] = param_types_mod.INT64
        elif isinstance(v, float):
            out[k] = param_types_mod.FLOAT64
        elif isinstance(v, str):
            out[k] = param_types_mod.STRING
        elif v is None:
            out[k] = param_types_mod.STRING
        else:
            out[k] = param_types_mod.STRING
    return out


def _normalize_cell(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    return str(value)


def _json_clean_props(props: Mapping[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for k, v in props.items():
        if isinstance(v, (bool, int, float, str)) or v is None:
            clean[str(k)] = v
        elif isinstance(v, Decimal):
            clean[str(k)] = float(v)
        else:
            clean[str(k)] = str(v)
    return clean


class SpannerGqlExecutor:
    """Live Spanner Omni GQL executor with per-`graph_sha256` isolated database management."""

    def __init__(
        self,
        *,
        endpoint: str | None = None,
        container: str | None = None,
        project: str = DEFAULT_PROJECT,
        instance_id: str = DEFAULT_INSTANCE,
        query_timeout: float = 30.0,
    ) -> None:
        self.endpoint = endpoint or os.environ.get("AGREE_SPANNER_ENDPOINT", DEFAULT_ENDPOINT)
        self.container = container or os.environ.get("AGREE_SPANNER_CONTAINER", DEFAULT_CONTAINER)
        self.project = project
        self.instance_id = instance_id
        self.query_timeout = query_timeout

        spanner, param_types, JsonObject = _import_spanner()
        self._spanner = spanner
        self._param_types = param_types
        self._JsonObject = JsonObject
        self._client = spanner.Client(
            project=self.project,
            client_options={"api_endpoint": self.endpoint},
            use_plain_text=True,
            instance_type="omni",
        )
        self._instance = self._client.instance(self.instance_id)
        self._verified_dbs: set[str] = set()

    def _create_database_cli(self, db_name: str) -> None:
        cmd = [
            "docker",
            "exec",
            self.container,
            "/google/spanner/bin/spanner",
            "databases",
            "create",
            db_name,
            f"--deployment-endpoint={self.endpoint}",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            combined = (proc.stdout + "\n" + proc.stderr).lower()
            if "already exists" not in combined:
                raise RuntimeError(
                    f"Failed to create Spanner Omni database {db_name!r}: "
                    f"rc={proc.returncode} stdout={proc.stdout!r} stderr={proc.stderr!r}"
                )

    def _is_db_loaded(self, db: Any, expected_sha256: str) -> bool:
        try:
            with db.snapshot() as snap:
                rows = list(
                    snap.execute_sql(
                        "SELECT meta_key, meta_val FROM RempMeta WHERE meta_key IN ('loaded', 'graph_sha256')",
                        timeout=10.0,
                    )
                )
            meta = {str(r[0]): str(r[1]) for r in rows}
            return meta.get("loaded") == "true" and meta.get("graph_sha256") == expected_sha256
        except Exception:
            return False

    def _existing_tables(self, db: Any) -> set[str]:
        with db.snapshot() as snap:
            rows = list(
                snap.execute_sql(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema = ''",
                    timeout=10.0,
                )
            )
        return {str(r[0]) for r in rows}

    def _existing_graphs(self, db: Any) -> set[str]:
        try:
            with db.snapshot() as snap:
                rows = list(
                    snap.execute_sql(
                        "SELECT property_graph_name FROM information_schema.property_graphs WHERE property_graph_schema = ''",
                        timeout=10.0,
                    )
                )
            return {str(r[0]) for r in rows}
        except Exception:
            return set()

    def ensure_graph_loaded(
        self,
        graph: QmGraph,
        graph_sha256: str | None = None,
    ) -> Any:
        """Ensure isolated database `agree_<sha256[:16]>` exists and holds `graph`."""
        sha = graph_sha256 or graph.source_sha256
        db_name = database_name_for_sha256(sha)
        db = self._instance.database(db_name)

        if db_name in self._verified_dbs:
            return db
        if self._is_db_loaded(db, sha):
            self._verified_dbs.add(db_name)
            return db

        # Create DB if needed
        self._create_database_cli(db_name)

        # Ensure schema + property graph
        tables = self._existing_tables(db)
        graphs = self._existing_graphs(db)
        pending_ddl: list[str] = []
        if "RempNode" not in tables:
            pending_ddl.append(REMP_SPANNER_DDL[0])
        if "RempDirEdge" not in tables:
            pending_ddl.append(REMP_SPANNER_DDL[1])
        if "RempMeta" not in tables:
            pending_ddl.append(REMP_SPANNER_DDL[2])
        if "remp_graph" not in graphs:
            pending_ddl.append(REMP_SPANNER_DDL[3])
        if pending_ddl:
            op = db.update_ddl(pending_ddl)
            op.result(timeout=60)

        # Load nodes (resolved inline + `type:"value"` literal attribute edges)
        node_rows: list[tuple[Any, ...]] = []
        for node in graph.nodes.values():
            labels_pipe = "|" + "|".join(node.labels) + "|" if node.labels else "|"
            resolved = _json_clean_props(graph.resolved_node_props(node.id))
            node_rows.append((node.id, labels_pipe, bool(node.is_literal), self._JsonObject(resolved)))

        # Load directed edges (both `'out'` and `'in'` rows so any forward/inverse pattern is native)
        edge_rows: list[tuple[Any, ...]] = []
        for edge in graph.edges:
            eprops = self._JsonObject(_json_clean_props(edge.props))
            edge_rows.append((edge.src, edge.dst, int(edge.edge_id), "out", edge.label, bool(edge.is_literal_attr_edge), eprops))
            edge_rows.append((edge.dst, edge.src, int(edge.edge_id), "in", edge.label, bool(edge.is_literal_attr_edge), eprops))

        chunk_size = 500
        for start in range(0, len(node_rows), chunk_size):
            with db.batch() as batch:
                batch.insert_or_update(
                    table="RempNode",
                    columns=("node_id", "labels_pipe", "is_literal", "props"),
                    values=node_rows[start : start + chunk_size],
                )
        for start in range(0, len(edge_rows), chunk_size):
            with db.batch() as batch:
                batch.insert_or_update(
                    table="RempDirEdge",
                    columns=("src_id", "dst_id", "edge_id", "dir", "edge_label", "is_literal_attr_edge", "props"),
                    values=edge_rows[start : start + chunk_size],
                )

        with db.batch() as batch:
            batch.insert_or_update(
                table="RempMeta",
                columns=("meta_key", "meta_val"),
                values=[
                    ("graph_sha256", sha),
                    ("graph_name", graph.name),
                    ("loaded", "true"),
                ],
            )
        self._verified_dbs.add(db_name)
        return db

    def execute_query(
        self,
        graph: QmGraph | str | Path,
        query: str,
        *,
        graph_sha256: str | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Load `graph` into its isolated DB (if needed) and execute `query` verbatim."""
        qm = graph if isinstance(graph, QmGraph) else parse_qm_file(graph)
        db = self.ensure_graph_loaded(qm, graph_sha256=graph_sha256)

        query_params = dict(params or {})
        ptypes = _infer_param_types(query_params, self._param_types) if query_params else None

        with db.snapshot() as snap:
            result_set = snap.execute_sql(
                query,
                params=query_params or None,
                param_types=ptypes,
                timeout=self.query_timeout,
            )
            rows = [[_normalize_cell(cell) for cell in row] for row in result_set]
            columns = [field.name for field in result_set.fields]

        return {
            "engine": ENGINE_NAME,
            "target": "gql",
            "columns": columns,
            "rows": rows,
        }


_FORBIDDEN_ORACLE_FIELDS = frozenset({
    "expected",
    "expected_csv",
    "mdb_result",
    "millennium_result",
    "oracle",
})


def run_protocol_payload(
    payload: Mapping[str, Any],
    *,
    executor: SpannerGqlExecutor | None = None,
) -> dict[str, Any]:
    """Execute one `test/agree` executor protocol JSON payload."""
    bad_fields = sorted(_FORBIDDEN_ORACLE_FIELDS.intersection(payload.keys()))
    if bad_fields:
        raise ValueError("Forbidden oracle fields in executor payload: " + ", ".join(bad_fields))
    target = payload.get("target")
    if target != "gql":
        raise ValueError(f"gql_spanner_executor only accepts target='gql', got {target!r}")
    query = payload.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("Missing non-empty 'query' in executor payload")
    graph_path = payload.get("graph_path")
    if not isinstance(graph_path, str) or not graph_path:
        raise ValueError("Missing 'graph_path' in executor payload")
    graph_sha256 = payload.get("graph_sha256")
    params = payload.get("params") or {}
    if not isinstance(params, Mapping):
        raise ValueError("Executor 'params' must be an object")

    ex = executor or SpannerGqlExecutor()
    return ex.execute_query(
        Path(graph_path),
        query,
        graph_sha256=str(graph_sha256) if graph_sha256 else None,
        params=params,
    )


def main() -> int:
    raw = sys.stdin.read()
    payload = json.loads(raw)
    result = run_protocol_payload(payload)
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    return 0


__all__ = [
    "ENGINE_NAME",
    "REMP_SPANNER_DDL",
    "SpannerGqlExecutor",
    "database_name_for_sha256",
    "run_protocol_payload",
]


if __name__ == "__main__":
    raise SystemExit(main())
