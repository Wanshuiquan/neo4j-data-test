"""Optional DuckDB executor for supplied SQL/PGQ; never translates queries."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys


class NativeSQLError(RuntimeError):
    pass


class NativeSQL:
    def __init__(self, *, database=None, dialect="sql", workdir=None):
        if dialect not in ("sql", "sqlpgq"):
            raise NativeSQLError("target must be sql or sqlpgq")
        self.database, self.dialect, self.workdir = database, dialect, workdir
        self.connection = None

    def __enter__(self):
        try:
            import duckdb
        except ImportError as exc:
            raise NativeSQLError("DuckDB driver unavailable") from exc
        self.connection = duckdb.connect() if self.database is None else self.database
        try:
            if self.dialect == "sqlpgq":
                extension = os.environ.get("AGREE_DUCKPGQ_EXTENSION", "duckpgq")
                self.connection.execute("LOAD '" + extension.replace("'", "''") + "'")
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_):
        if self.database is None and self.connection is not None:
            self.connection.close()
        self.connection = None

    def execute(self, query: str, params=None):
        if not isinstance(query, str) or not query.strip():
            raise NativeSQLError("empty query")
        if self.connection is None:
            raise NativeSQLError("use NativeSQL as context manager")
        result = self.connection.execute(query, params) if params else self.connection.execute(query)
        return {"columns": [x[0] for x in (result.description or ())],
                "rows": [list(x) for x in result.fetchall()]}

    def run_setup(self, setup_sql):
        if setup_sql:
            self.connection.execute(setup_sql)


def load_graph(connection, graph, *, nodes_table="data_test_nodes", edges_table="data_test_edges"):
    """Explicit optional fixture schema, not automatically selected by runner.

    Identity retains the original QM lexical identifier, including literal
    value vertices; attribute edges remain edges instead of being discarded.
    """
    for name in (nodes_table, edges_table):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
            raise NativeSQLError("table name must be a simple SQL identifier")
    connection.execute(f"CREATE TABLE {nodes_table}(id VARCHAR, labels VARCHAR[], attrs JSON)")
    connection.execute(f"CREATE TABLE {edges_table}(id VARCHAR, src VARCHAR, dst VARCHAR, kind VARCHAR, attrs JSON)")
    for node in graph.vertices.values():
        connection.execute(f"INSERT INTO {nodes_table} VALUES (?, ?, ?)",
                           [node.ident, list(node.labels), json.dumps(node.attrs)])
    for index, edge in enumerate(graph.edges):
        connection.execute(f"INSERT INTO {edges_table} VALUES (?, ?, ?, ?, ?)",
                           [f"e{index}", edge.src, edge.dst, edge.label, json.dumps(edge.attrs)])


def run_files(workdir, *, setup="setup.sql", query="query.sql", driver="sql", timeout=60):
    script = Path(__file__).with_name("_run_native_sql.py").resolve()
    directory = Path(workdir).resolve()
    return subprocess.run(
        [sys.executable, str(script), "--setup", str((directory / setup).resolve()),
         "--query", str((directory / query).resolve()), "--target", driver],
        cwd=directory, capture_output=True, text=True, timeout=timeout, check=False,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup")
    parser.add_argument("--query")
    parser.add_argument("--target", choices=("sql", "sqlpgq"), default="sql")
    parser.add_argument("--protocol", action="store_true")
    args = parser.parse_args(argv)
    if args.protocol:
        req = json.load(sys.stdin)
        if not isinstance(req, dict):
            raise NativeSQLError("request must be an object")
        target = req.get("target")
        if target not in ("sql", "sqlpgq"):
            raise NativeSQLError("unsupported target")
        if req.get("setup_files"):
            raise NativeSQLError("setup_files is not supported by this executor; supply setup_sql or setup_file")
        if "setup_sql" in req and "setup_file" in req:
            raise NativeSQLError("setup_sql and setup_file are mutually exclusive")
        setup = Path(req["setup_file"]).read_text() if "setup_file" in req else req.get("setup_sql", "")
        query = req.get("query")
        params = req.get("params", {})
        if not isinstance(params, dict):
            raise NativeSQLError("params must be an object")
    else:
        if not args.query:
            parser.error("--query is required without --protocol")
        target = args.target
        setup = Path(args.setup).read_text() if args.setup else ""
        query = Path(args.query).read_text()
        params = {}
    if not isinstance(setup, str):
        raise NativeSQLError("setup must be SQL text")
    with NativeSQL(dialect=target) as database:
        database.run_setup(setup)
        result = database.execute(query, params)
    import duckdb
    result.update(engine=f"DuckDB {duckdb.__version__}", dialect=target)
    print(json.dumps(result, default=str, allow_nan=False))


if __name__ == "__main__":
    main()
