"""Live DuckDB 1.4.4 + DuckPGQ SQL/PGQ executor for the `test/agree` protocol.

Never translates or rewrites queries: loads the `.qm` graph into a fresh in-memory
DuckDB instance with the DuckPGQ extension, creates `PROPERTY GRAPH remp_graph`,
executes supplied `setup_sql` and `query` verbatim, and emits the exact `test/agree`
JSON response on stdout.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import sys
from typing import Any, Mapping

# Allow standalone argv execution (e.g. from `test/agree/adapters.py`) without PYTHONPATH.
_SRC_ROOT = Path(__file__).resolve().parents[2]
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from remp.qm_graph import QmGraph, parse_qm_file
from remp.sqlpgq import make_property_graph_ddl


DEFAULT_DUCKPGQ_EXTENSION = (
    "/home/heyang-li/.duckdb/extensions/v1.4.4/linux_amd64/duckpgq.duckdb_extension"
)
_FORBIDDEN_ORACLE_FIELDS = frozenset(
    {"expected", "expected_csv", "mdb_result", "millennium_result", "oracle"}
)


class SqlPgqExecutorError(RuntimeError):
    """Raised when DuckPGQ fails to load or the executor protocol is violated."""


def resolve_duckpgq_extension(extension_path: str | Path | None = None) -> Path:
    """Resolve the local DuckPGQ extension binary path and verify it exists."""
    raw = (
        str(extension_path)
        if extension_path is not None
        else os.environ.get("AGREE_DUCKPGQ_EXTENSION", DEFAULT_DUCKPGQ_EXTENSION)
    )
    path = Path(raw)
    if not path.is_file():
        raise SqlPgqExecutorError(
            f"DuckPGQ extension binary not found at {path}; refusing to fall back to plain SQL"
        )
    return path


def _encode_labels(labels: tuple[str, ...]) -> str:
    if not labels:
        return ""
    return "|" + "|".join(labels) + "|"


def load_qm_into_duckdb(
    connection: Any,
    graph: QmGraph,
    *,
    graph_name: str = "remp_graph",
    nodes_table: str = "remp_nodes",
    edges_table: str = "remp_edges",
) -> None:
    """Load a `QmGraph` losslessly into generic DuckDB tables and create `PROPERTY GRAPH`."""
    connection.execute(
        f"CREATE TABLE {nodes_table}("
        f"id BIGINT, qm_id VARCHAR, labels VARCHAR, props JSON, is_literal BOOLEAN)"
    )
    connection.execute(
        f"CREATE TABLE {edges_table}("
        f"id BIGINT, src BIGINT, dst BIGINT, label VARCHAR, props JSON, is_literal_attr BOOLEAN)"
    )

    node_id_map: dict[str, int] = {}
    node_rows: list[tuple[int, str, str, str, bool]] = []
    for idx, (nid, node) in enumerate(graph.nodes.items()):
        node_id_map[nid] = idx
        resolved_props = graph.resolved_node_props(nid)
        node_rows.append(
            (
                idx,
                node.id,
                _encode_labels(node.labels),
                json.dumps(resolved_props, ensure_ascii=False, allow_nan=False),
                bool(node.is_literal),
            )
        )
    if node_rows:
        connection.executemany(
            f"INSERT INTO {nodes_table} VALUES (?, ?, ?, ?, ?)",
            node_rows,
        )

    edge_rows: list[tuple[int, int, int, str, str, bool]] = []
    for edge in graph.edges:
        edge_rows.append(
            (
                int(edge.edge_id),
                node_id_map[edge.src],
                node_id_map[edge.dst],
                edge.label,
                json.dumps(edge.props, ensure_ascii=False, allow_nan=False),
                bool(edge.is_literal_attr_edge),
            )
        )
    if edge_rows:
        connection.executemany(
            f"INSERT INTO {edges_table} VALUES (?, ?, ?, ?, ?, ?)",
            edge_rows,
        )

    ddl = make_property_graph_ddl(
        graph_name=graph_name,
        nodes_table=nodes_table,
        edges_table=edges_table,
    )
    connection.execute(ddl)


def _normalize_cell(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SqlPgqExecutorError(f"Non-finite floating result value: {value!r}")
        return value
    return str(value)


def execute_sqlpgq(
    graph: QmGraph | str | Path,
    query: str,
    *,
    setup_sql: str = "",
    params: Mapping[str, Any] | None = None,
    extension_path: str | Path | None = None,
    graph_name: str = "remp_graph",
    nodes_table: str = "remp_nodes",
    edges_table: str = "remp_edges",
) -> dict[str, Any]:
    """Execute a SQL/PGQ query verbatim in a fresh DuckDB + DuckPGQ connection."""
    if not isinstance(query, str) or not query.strip():
        raise SqlPgqExecutorError("query must be a non-empty SQL string")

    try:
        import duckdb
    except ImportError as exc:
        raise SqlPgqExecutorError("duckdb Python package is unavailable") from exc

    ext_path = resolve_duckpgq_extension(extension_path)
    qm_graph = graph if isinstance(graph, QmGraph) else parse_qm_file(graph)

    con = duckdb.connect()
    try:
        escaped_ext = str(ext_path).replace("'", "''")
        try:
            con.execute(f"LOAD '{escaped_ext}'")
        except Exception as exc:
            raise SqlPgqExecutorError(
                f"Failed to load DuckPGQ extension from {ext_path}: {exc}"
            ) from exc

        load_qm_into_duckdb(
            con,
            qm_graph,
            graph_name=graph_name,
            nodes_table=nodes_table,
            edges_table=edges_table,
        )

        if setup_sql and setup_sql.strip():
            con.execute(setup_sql)

        if params:
            cursor = con.execute(query, dict(params))
        else:
            cursor = con.execute(query)

        columns = [desc[0] for desc in (cursor.description or ())]
        rows = [[_normalize_cell(cell) for cell in row] for row in cursor.fetchall()]
    finally:
        con.close()

    return {
        "engine": f"DuckDB {duckdb.__version__} + DuckPGQ",
        "target": "sqlpgq",
        "columns": columns,
        "rows": rows,
    }


def _load_setup_sql_from_request(req: Mapping[str, Any]) -> str:
    if "setup_sql" in req and "setup_file" in req:
        raise SqlPgqExecutorError("setup_sql and setup_file are mutually exclusive")
    parts: list[str] = []
    if "setup_files" in req:
        setup_files = req["setup_files"]
        if not isinstance(setup_files, list) or not all(isinstance(p, str) for p in setup_files):
            raise SqlPgqExecutorError("setup_files must be a list of file path strings")
        for p in setup_files:
            parts.append(Path(p).read_text(encoding="utf-8"))
    if "setup_file" in req:
        sf = req["setup_file"]
        if not isinstance(sf, str):
            raise SqlPgqExecutorError("setup_file must be a path string")
        parts.append(Path(sf).read_text(encoding="utf-8"))
    elif "setup_sql" in req:
        ss = req["setup_sql"]
        if not isinstance(ss, str):
            raise SqlPgqExecutorError("setup_sql must be a string")
        parts.append(ss)
    return "\n".join(p for p in parts if p and p.strip())


def run_protocol_request(req: Mapping[str, Any]) -> dict[str, Any]:
    """Handle one parsed `test/agree` executor JSON request object."""
    if not isinstance(req, Mapping):
        raise SqlPgqExecutorError("executor request must be a JSON object")
    bad = sorted(_FORBIDDEN_ORACLE_FIELDS.intersection(req.keys()))
    if bad:
        raise SqlPgqExecutorError("forbidden oracle fields: " + ", ".join(bad))
    target = req.get("target")
    if target != "sqlpgq":
        raise SqlPgqExecutorError(f"unsupported target {target!r}; expected 'sqlpgq'")
    graph_path = req.get("graph_path")
    if not isinstance(graph_path, str) or not graph_path:
        raise SqlPgqExecutorError("graph_path must be a non-empty path string")
    query = req.get("query")
    if not isinstance(query, str) or not query.strip():
        raise SqlPgqExecutorError("query must be a non-empty SQL string")
    params = req.get("params", {})
    if not isinstance(params, Mapping):
        raise SqlPgqExecutorError("params must be a JSON object")
    setup_sql = _load_setup_sql_from_request(req)
    return execute_sqlpgq(
        graph_path,
        query,
        setup_sql=setup_sql,
        params=params,
    )


def main() -> None:
    """Read one `test/agree` executor JSON payload from stdin and emit JSON on stdout."""
    req = json.load(sys.stdin)
    result = run_protocol_request(req)
    sys.stdout.write(json.dumps(result, ensure_ascii=False, allow_nan=False))
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()


__all__ = [
    "DEFAULT_DUCKPGQ_EXTENSION",
    "SqlPgqExecutorError",
    "resolve_duckpgq_extension",
    "load_qm_into_duckdb",
    "execute_sqlpgq",
    "run_protocol_request",
    "main",
]
