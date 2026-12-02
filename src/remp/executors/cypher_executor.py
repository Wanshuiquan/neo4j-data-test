"""Live Neo4j 5.26 executor speaking the exact `test/agree` stdin/stdout JSON protocol.

Features:
  - Connects via `AGREE_NEO4J_URI` (default `bolt://127.0.0.1:17687`),
    `AGREE_NEO4J_USER` (default `neo4j`), `AGREE_NEO4J_PASSWORD` (default `agree_test_pass`).
  - Safety guard: refuses to wipe any database unless targeting the dedicated localhost
    test endpoint (`127.0.0.1:17687` / `localhost:17687`) or `AGREE_NEO4J_ALLOW_WIPE=1`.
  - Lossless `.qm` loading via `remp.qm_graph.parse_qm_file(graph_path)`:
      * Every vertex gets label `:__Node` plus all `.qm` labels and property `_id`.
      * Stores all inline properties AND resolved `type:"value"` literal attribute edges
        (e.g. `stars: 1.88`) as node properties.
      * Stores all directed edges (using `CREATE` so parallel edges & self-loops are
        preserved losslessly) with their exact labels and properties.
      * Caches the loaded graph by `graph_sha256` on a dedicated `:__AgreeMeta` node
        (without `:__Node` label) so identical graphs avoid redundant reloads while any
        changed graph triggers a clean isolated wipe & reload.
  - Executes the supplied Cypher `query` verbatim in read-only mode (`execute_read`).
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import sys
from typing import Any
from urllib.parse import urlparse

logging.getLogger("neo4j").setLevel(logging.ERROR)

# Ensure `neo4j-evaluation/src` is importable when invoked directly as a script
_SRC_DIR = str(Path(__file__).resolve().parents[2])
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from neo4j import GraphDatabase
from neo4j.graph import Node as Neo4jNode, Path as Neo4jPath, Relationship as Neo4jRel

from remp.qm_graph import QmGraph, parse_qm_file


DEFAULT_URI = "bolt://127.0.0.1:17687"
DEFAULT_USER = "neo4j"
DEFAULT_PASSWORD = "agree_test_pass"
SAFE_WIPE_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
SAFE_WIPE_PORTS = frozenset({17687})
FORBIDDEN_ORACLE_FIELDS = frozenset({
    "expected",
    "expected_csv",
    "mdb_result",
    "millennium_result",
    "oracle",
})


def _ident(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _is_wipe_allowed(uri: str, allow_wipe_env: str | None = None) -> bool:
    flag = allow_wipe_env if allow_wipe_env is not None else os.environ.get("AGREE_NEO4J_ALLOW_WIPE", "")
    if flag.strip().lower() in ("1", "true", "yes"):
        return True
    parsed = urlparse(uri)
    host = (parsed.hostname or "").lower()
    port = parsed.port
    return host in SAFE_WIPE_HOSTS and port in SAFE_WIPE_PORTS


def _serialize_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Neo4jNode):
        nid = value.get("_id")
        if isinstance(nid, str):
            return {"type": "node", "id": nid}
        return str(value.element_id)
    if isinstance(value, Neo4jPath):
        nodes = [str(n.get("_id", n.element_id)) for n in value.nodes]
        edges: list[dict[str, str]] = []
        for idx, rel in enumerate(value.relationships):
            start_id = str(rel.start_node.get("_id", rel.start_node.element_id))
            direction = "out" if start_id == nodes[idx] else "in"
            edges.append({"label": rel.type, "direction": direction})
        return {"type": "path", "nodes": nodes, "edges": edges}
    if isinstance(value, Neo4jRel):
        return value.type
    if isinstance(value, (list, tuple)):
        return [_serialize_value(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _serialize_value(v) for k, v in value.items()}
    return str(value)


def _fetch_engine_version(session: Any) -> str:
    def _q(tx: Any) -> str:
        rec = tx.run(
            "CALL dbms.components() YIELD name, versions "
            "WHERE name = 'Neo4j Kernel' RETURN versions[0] AS ver LIMIT 1"
        ).single()
        if rec and rec["ver"]:
            return f"Neo4j {rec['ver']}"
        return "Neo4j 5.26"

    return session.execute_read(_q)


def load_qm_graph_to_neo4j(
    session: Any,
    graph: QmGraph,
    *,
    uri: str,
    graph_sha256: str | None = None,
    force_reload: bool = False,
) -> bool:
    """Ensure `graph` is loaded into Neo4j, caching by `graph_sha256` on `:__AgreeMeta`.

    Returns `True` if a wipe+reload occurred, `False` if the cached graph matched.
    """
    target_sha = graph_sha256 or graph.source_sha256

    if not force_reload and target_sha:
        def _check_sha(tx: Any) -> str | None:
            rec = tx.run("MATCH (m:__AgreeMeta) RETURN m.sha256 AS sha LIMIT 1").single()
            return rec["sha"] if rec else None

        current_sha = session.execute_read(_check_sha)
        if current_sha == target_sha:
            return False

    if not _is_wipe_allowed(uri):
        raise RuntimeError(
            f"Refusing to wipe Neo4j database at {uri!r}: not a dedicated localhost test port "
            f"and AGREE_NEO4J_ALLOW_WIPE=1 is not set."
        )

    # Group nodes by exact label signature for fast batched UNWIND creation
    nodes_by_labels: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for nid, node in graph.nodes.items():
        props = graph.resolved_node_props(nid)
        props["_id"] = nid
        label_sig = tuple(sorted(set(node.labels)))
        nodes_by_labels.setdefault(label_sig, []).append(props)

    # Group directed edges by edge label for fast batched UNWIND creation (preserves parallel edges!)
    edges_by_label: dict[str, list[dict[str, Any]]] = {}
    for edge in graph.edges:
        edges_by_label.setdefault(edge.label, []).append(
            {
                "src": edge.src,
                "dst": edge.dst,
                "props": dict(edge.props),
            }
        )

    def _reload_tx(tx: Any) -> None:
        tx.run("MATCH (n) DETACH DELETE n").consume()
        for label_sig, rows in nodes_by_labels.items():
            labels_cypher = ":__Node" + "".join(f":{_ident(lbl)}" for lbl in label_sig)
            tx.run(
                f"UNWIND $rows AS row CREATE (n{labels_cypher}) SET n = row",
                rows=rows,
            ).consume()
        for edge_label, rows in edges_by_label.items():
            rel_type = _ident(edge_label)
            tx.run(
                f"UNWIND $rows AS row "
                f"MATCH (u:__Node {{_id: row.src}}) "
                f"MATCH (v:__Node {{_id: row.dst}}) "
                f"CREATE (u)-[r:{rel_type}]->(v) "
                f"SET r = row.props",
                rows=rows,
            ).consume()
        tx.run("CREATE (:__AgreeMeta {sha256: $sha})", sha=target_sha).consume()

    session.execute_write(_reload_tx)
    return True


class CypherExecutor:
    """Reusable Neo4j 5.26 executor for `test/agree` and integration testing."""

    def __init__(
        self,
        *,
        uri: str | None = None,
        user: str | None = None,
        password: str | None = None,
        database: str | None = None,
    ) -> None:
        self.uri = uri or os.environ.get("AGREE_NEO4J_URI", DEFAULT_URI)
        self.user = user or os.environ.get("AGREE_NEO4J_USER", DEFAULT_USER)
        self.password = password or os.environ.get("AGREE_NEO4J_PASSWORD", DEFAULT_PASSWORD)
        self.database = database or os.environ.get("AGREE_NEO4J_DATABASE") or None
        self._driver = GraphDatabase.driver(self.uri, auth=(self.user, self.password))
        self._engine_version: str | None = None

    def close(self) -> None:
        self._driver.close()

    def __enter__(self) -> "CypherExecutor":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _session(self) -> Any:
        if self.database:
            return self._driver.session(database=self.database)
        return self._driver.session()

    def ensure_graph(
        self,
        graph: QmGraph,
        *,
        graph_sha256: str | None = None,
        force_reload: bool = False,
    ) -> bool:
        with self._session() as session:
            return load_qm_graph_to_neo4j(
                session,
                graph,
                uri=self.uri,
                graph_sha256=graph_sha256,
                force_reload=force_reload,
            )

    def execute_query(
        self,
        query: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute `query` verbatim in read-only mode and return the `test/agree` dict."""
        bind_params = dict(params or {})
        with self._session() as session:
            if self._engine_version is None:
                self._engine_version = _fetch_engine_version(session)

            def _run_ro(tx: Any) -> tuple[list[str], list[list[Any]]]:
                result = tx.run(query, bind_params)
                cols = list(result.keys())
                rows = [
                    [_serialize_value(record[col]) for col in cols]
                    for record in result
                ]
                return cols, rows

            columns, rows = session.execute_read(_run_ro)
        return {
            "engine": self._engine_version,
            "target": "cypher",
            "columns": columns,
            "rows": rows,
        }

    def execute_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Handle one `test/agree` executor request payload."""
        bad_fields = sorted(FORBIDDEN_ORACLE_FIELDS.intersection(payload))
        if bad_fields:
            raise ValueError("Forbidden oracle fields in executor request: " + ", ".join(bad_fields))
        target = payload.get("target", "cypher")
        if target != "cypher":
            raise ValueError(f"cypher_executor only supports target='cypher', got {target!r}")
        query = payload.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("Executor request missing non-empty 'query'")
        graph_path = payload.get("graph_path")
        if not isinstance(graph_path, str) or not graph_path:
            raise ValueError("Executor request missing 'graph_path'")
        params = payload.get("params") or {}
        if not isinstance(params, dict):
            raise ValueError("Executor request 'params' must be an object")

        graph = parse_qm_file(graph_path)
        self.ensure_graph(graph, graph_sha256=payload.get("graph_sha256") or graph.source_sha256)
        return self.execute_query(query, params=params)


def execute_cypher_request(payload: dict[str, Any]) -> dict[str, Any]:
    with CypherExecutor() as executor:
        return executor.execute_request(payload)


def main() -> int:
    raw = sys.stdin.read()
    if not raw.strip():
        print("cypher_executor: expected JSON payload on stdin", file=sys.stderr)
        return 2
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("stdin payload must be a JSON object")
        response = execute_cypher_request(payload)
    except Exception as exc:
        print(f"cypher_executor error: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
