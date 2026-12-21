from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import benchmark_core
import engine_adapters
import millennium_queries
import spanner_omni_adapter
from benchmark_core import (
    DatasetConfig,
    QueryCase,
    QueryResult,
    normalize_query_result,
    run_query_cases,
    summarize_query_means,
    write_mean_summary,
    write_results,
)
from engine_adapters import (
    DuckPgqAdapter,
    Neo4jAdapter,
    _DuckPgqPersistentWorker,
    _is_neo4j_server_timeout,
    split_sqlpgq_adjacency_statement,
)
from remp.benchmark import SQLPGQ_ADJACENCY_SETUP_SQL
from spanner_omni_adapter import SpannerOmniAdapter, _ContainerMemorySampler


def test_split_sqlpgq_adjacency_statement_all_legacy_and_remp_and_plain():
    spec = millennium_queries.source_specs()["pokec"]
    checked = 0
    for constraint in sum(millennium_queries.FAMILIES.values(), ()):
        for profile in ("simple", "complex"):
            for template in range(1, 13):
                queries = millennium_queries.branches(
                    spec, constraint, template, dialect="sqlpgq", profile=profile, start_id="N0"
                )
                for q in queries:
                    setup_sql, query_sql = split_sqlpgq_adjacency_statement(q)
                    assert setup_sql is not None, (constraint, profile, template)
                    assert not setup_sql.endswith(";")
                    assert "GRAPH_TABLE" in setup_sql.upper()
                    assert query_sql.startswith("WITH RECURSIVE")
                    checked += 1
    assert checked == 288

    remp_query = SQLPGQ_ADJACENCY_SETUP_SQL + "\nWITH RECURSIVE walk AS (SELECT 1 AS hit) SELECT hit FROM walk"
    remp_setup, remp_main = split_sqlpgq_adjacency_statement(remp_query)
    assert remp_setup is not None and not remp_setup.endswith(";")
    assert "GRAPH_TABLE" in remp_setup
    assert remp_main == "WITH RECURSIVE walk AS (SELECT 1 AS hit) SELECT hit FROM walk"

    plain_sql = "WITH RECURSIVE walk AS (SELECT 1 AS hit) SELECT hit FROM walk"
    assert split_sqlpgq_adjacency_statement(plain_sql) == (None, plain_sql)

    bounded_pgq = "SELECT 1 AS hit FROM GRAPH_TABLE (cpq_graph MATCH (n0:cpq_nodes) COLUMNS (n0.id AS id)) p WHERE p.id = 1"
    assert split_sqlpgq_adjacency_statement(bounded_pgq) == (None, bounded_pgq)


def test_persistent_duckpgq_worker_reuses_pid_splits_timings_and_recovers_on_interrupt(tmp_path):
    db_path = tmp_path / "worker.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute("CREATE TABLE t(id INT)")
        con.execute("INSERT INTO t VALUES (1), (2), (3)")

    worker = _DuckPgqPersistentWorker(
        str(db_path),
        extension_directory=None,
        memory_limit_bytes=0,
    )
    try:
        # Mock split SQL/PGQ-shaped setup/query using ordinary DuckDB SQL so it runs
        # across both DuckDB 1.4.4 and 1.5.1 environments.
        setup_sql = "CREATE OR REPLACE TEMP TABLE temp.main.cpq_millennium_adjacency AS SELECT id FROM t"
        query_sql = "SELECT count(*) FROM temp.main.cpq_millennium_adjacency"

        r1 = worker.execute_split(setup_sql, query_sql, timeout_seconds=5.0)
        assert r1.status == "ok"
        assert r1.record_count == 1
        assert r1.timing_scope == "client_end_to_end"
        assert r1.timeout_source == "none"
        assert r1.adjacency_build_ms is not None and r1.adjacency_build_ms >= 0.0
        assert r1.query_execution_ms is not None and r1.query_execution_ms >= 0.0
        assert r1.cleanup_duration_ms is not None and r1.cleanup_duration_ms >= 0.0
        assert r1.duration_ms == round(r1.adjacency_build_ms + r1.query_execution_ms, 3)
        pid1 = worker._process.pid

        r2 = worker.execute_split(None, "SELECT count(*) FROM t", timeout_seconds=5.0)
        assert r2.status == "ok"
        assert r2.adjacency_build_ms is None
        assert r2.cleanup_duration_ms is None
        assert r2.duration_ms == r2.query_execution_ms
        pid2 = worker._process.pid
        assert pid2 == pid1

        # Trigger real DuckDB InterruptException via short query timeout.
        slow_sql = "SELECT count(*) FROM range(100000000) a(i), range(1000) b(j)"
        r_to = worker.execute_split(setup_sql, slow_sql, timeout_seconds=0.05)
        assert r_to.status == "timeout"
        assert r_to.timeout_source == "engine_interrupt"
        assert r_to.adjacency_build_ms is not None
        assert r_to.query_execution_ms is not None
        # Worker is reset after interrupt so the next query starts cleanly.
        assert worker._process is None

        r3 = worker.execute_split(setup_sql, query_sql, timeout_seconds=5.0)
        assert r3.status == "ok"
        assert worker._process is not None and worker._process.pid != pid1
    finally:
        worker.close()


def test_direct_duckdb_path_splits_timings_and_handles_interrupt(tmp_path):
    db_path = tmp_path / "direct.duckdb"
    adapter = DuckPgqAdapter(duckdb_path=str(db_path))
    try:
        adapter._conn.execute("CREATE TABLE t(id INT)")
        adapter._conn.execute("INSERT INTO t VALUES (1), (2)")
        split_sql = (
            "CREATE OR REPLACE TEMP TABLE temp.main.cpq_millennium_adjacency AS\n"
            "SELECT id FROM t WHERE 'GRAPH_TABLE' <> '';\n"
            "SELECT count(*) FROM temp.main.cpq_millennium_adjacency"
        )
        r1 = adapter.execute_compiled_query(split_sql, "N0", 5.0)
        assert r1.status == "ok"
        assert r1.timing_scope == "client_end_to_end"
        assert r1.adjacency_build_ms is not None
        assert r1.query_execution_ms is not None
        assert r1.cleanup_duration_ms is not None
        assert r1.duration_ms == round(r1.adjacency_build_ms + r1.query_execution_ms, 3)
        assert r1.timeout_source == "none"

        # Verify temp table was dropped after query execution.
        tables = {row[0] for row in adapter._conn.execute("SHOW ALL TABLES").fetchall()}
        assert "cpq_millennium_adjacency" not in tables

        # Verify real DuckDB interrupt in direct mode.
        slow_sql = "SELECT count(*) FROM range(100000000) a(i), range(1000) b(j)"
        r_to = adapter.execute_compiled_query(slow_sql, "N0", 0.05)
        assert r_to.status == "timeout"
        assert r_to.timeout_source == "engine_interrupt"

        r2 = adapter.execute_compiled_query("SELECT count(*) FROM t", "N0", 5.0)
        assert r2.status == "ok"
    finally:
        adapter.close()


def test_real_duckpgq_144_persistent_worker_end_to_end(tmp_path):
    ext_dir = Path.home() / ".duckdb" / "extensions"
    ext_file = ext_dir / "v1.4.4" / "linux_amd64" / "duckpgq.duckdb_extension"
    if duckdb.__version__ != "1.4.4" or not ext_file.is_file():
        pytest.skip("Requires DuckDB 1.4.4 and installed duckpgq extension")

    db_path = tmp_path / "pgq.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute("CREATE TABLE cpq_nodes(id BIGINT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
        con.execute("CREATE TABLE cpq_edges(id BIGINT, src BIGINT, dst BIGINT, kind VARCHAR)")
        con.execute("INSERT INTO cpq_nodes VALUES (1, 'N1', '|person|', 1, 1), (2, 'N2', '|person|', 2, 2)")
        con.execute("INSERT INTO cpq_edges VALUES (1, 1, 2, 'knows')")
        con.execute("CREATE TABLE cpq_metadata(key VARCHAR, value VARCHAR)")
        con.execute("INSERT INTO cpq_metadata VALUES ('dataset', 'smoke')")

    adapter = DuckPgqAdapter(duckdb_path=str(db_path))
    try:
        adapter.configure_compiled_workload(
            DatasetConfig("smoke", "person", "person", "knows", "knows", "knows", "x"),
            extension_directory=str(ext_dir),
            property_graph_ddl=millennium_queries.PROPERTY_GRAPH_DDL,
        )
        pgq_sql = (
            "CREATE OR REPLACE TEMP TABLE temp.main.cpq_millennium_adjacency AS\n"
            "SELECT src, dst, kind FROM GRAPH_TABLE (\n"
            "    cpq_graph MATCH (s:cpq_nodes)-[e:cpq_edges]->(t:cpq_nodes)\n"
            "    COLUMNS (s.id AS src, t.id AS dst, e.kind AS kind)\n"
            ");\n"
            "WITH RECURSIVE w AS (SELECT src, dst FROM temp.main.cpq_millennium_adjacency) "
            "SELECT count(*) FROM w"
        )
        r1 = adapter.execute_compiled_query(pgq_sql, "N1", 10.0)
        assert r1.status == "ok" and r1.record_count == 1
        assert r1.adjacency_build_ms is not None and r1.query_execution_ms is not None
        assert r1.cleanup_duration_ms is not None
        assert r1.duration_ms == round(r1.adjacency_build_ms + r1.query_execution_ms, 3)
        pid1 = adapter._worker._process.pid

        r2 = adapter.execute_compiled_query(pgq_sql, "N1", 10.0)
        assert r2.status == "ok" and r2.record_count == 1
        assert adapter._worker._process.pid == pid1
    finally:
        adapter.close()


def test_run_query_cases_preserves_client_e2e_and_never_overrides_server_ok(tmp_path):
    class OverheadAdapter:
        engine_name = "fake"

        def execute_compiled_query(self, query, start_id, timeout_seconds, *args, **kwargs):
            # Simulate harness/cleanup overhead outside QueryResult.duration_ms
            time.sleep(0.03)
            return QueryResult(
                duration_ms=12.5,
                record_count=1 if query == "hit" else 0,
                status="ok",
                error="",
                timing_scope="client_end_to_end",
                adjacency_build_ms=5.0,
                query_execution_ms=7.5,
                cleanup_duration_ms=20.0,
                timeout_source="none",
            )

    rows = run_query_cases(
        OverheadAdapter(),
        [QueryCase("q1", ["hit"], "N0", metadata={"engine": "fake", "dataset": "d", "template": "t", "pattern": "p"})],
        timeout_seconds=0.005,  # smaller than both sleep and duration_ms, yet server returned "ok"!
    )
    row = rows[0]
    assert row["status"] == "ok"
    assert row["timeout_source"] == "none"
    assert row["timeout_scope"] == "adjacency_build_and_query_independently"
    assert row["operation_durations_ms"] == [12.5]
    assert row["duration_ms"] == 12.5
    assert row["adjacency_build_ms"] == 5.0
    assert row["query_execution_ms"] == 7.5
    assert row["cleanup_duration_ms"] == 20.0
    assert row["timing_scope"] == "client_end_to_end"
    assert row["harness_wall_ms"] >= 30.0

    # normalize_query_result preserves new fields
    overflow = normalize_query_result(
        QueryResult(
            5.0, 0, "error", "integer overflow",
            timing_scope="client_end_to_end",
            adjacency_build_ms=1.0,
            query_execution_ms=4.0,
            cleanup_duration_ms=0.5,
            timeout_source="none",
        )
    )
    assert overflow.status == "overflow"
    assert overflow.adjacency_build_ms == 1.0 and overflow.query_execution_ms == 4.0

    # write_results and summarize_query_means / write_mean_summary include new fields
    write_results(rows, tmp_path)
    summary = summarize_query_means(rows)
    assert summary[0]["mean_adjacency_build_ms"] == 5.0
    assert summary[0]["median_adjacency_build_ms"] == 5.0
    assert summary[0]["mean_query_execution_ms"] == 7.5
    assert summary[0]["median_query_execution_ms"] == 7.5
    write_mean_summary(summary, tmp_path)
    header = (tmp_path / "mean_duration_by_query.csv").read_text().splitlines()[0]
    assert "mean_adjacency_build_ms" in header
    assert "mean_query_execution_ms" in header


def test_spanner_adapter_excludes_docker_inspect_caches_pid_and_classifies_timeouts(monkeypatch):
    class FakeClient:
        def instance(self, _):
            class Inst:
                def database(self, _):
                    return None
            return Inst()

    inspect_calls = 0

    def fake_run(cmd, **kwargs):
        nonlocal inspect_calls
        inspect_calls += 1
        time.sleep(0.04)
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{os.getpid()}\n", stderr="")

    monkeypatch.setattr(spanner_omni_adapter.subprocess, "run", fake_run)

    adapter = SpannerOmniAdapter(client=FakeClient(), container="fake-spanner")
    monkeypatch.setattr(adapter, "_query", lambda *a, **kw: [(1,)])

    r1 = adapter.execute_compiled_query("RETURN 1", "N0", 5.0)
    r2 = adapter.execute_compiled_query("RETURN 1", "N0", 5.0)
    assert inspect_calls == 1
    assert r1.status == "ok" and r1.timeout_source == "none"
    assert r1.timing_scope == "client_end_to_end"
    assert r1.duration_ms == r1.query_execution_ms
    assert r1.duration_ms < 20.0
    assert r2.duration_ms < 20.0

    # If cached PID is dead, _resolve_container_pid re-resolves.
    adapter._container_pid = 999999999
    r3 = adapter.execute_compiled_query("RETURN 1", "N0", 5.0)
    assert inspect_calls == 2 and r3.status == "ok"

    # A gRPC deadline has its own source label.
    class DeadlineExceeded(Exception):
        def code(self):
            return "StatusCode.DEADLINE_EXCEEDED"

    def raise_deadline(*a, **kw):
        raise DeadlineExceeded("504 Deadline Exceeded")

    monkeypatch.setattr(adapter, "_query", raise_deadline)
    r_to = adapter.execute_compiled_query("RETURN 1", "N0", 1.0)
    assert r_to.status == "timeout"
    assert r_to.timeout_source == "rpc_deadline"

    def raise_other(*a, **kw):
        raise RuntimeError("syntax error in GQL")

    monkeypatch.setattr(adapter, "_query", raise_other)
    r_err = adapter.execute_compiled_query("RETURN 1", "N0", 1.0)
    assert r_err.status == "error"
    assert r_err.timeout_source == "none"


def test_neo4j_adapter_timeout_classification(monkeypatch):
    class FakeNeo4jError(Exception):
        def __init__(self, message: str, code: str = ""):
            super().__init__(message)
            self.code = code

    class FakeServiceUnavailable(Exception):
        pass

    class FakeSession:
        def __init__(self, exc):
            self._exc = exc
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False
        def run(self, *args, **kwargs):
            if self._exc is not None:
                raise self._exc
            return [(1,)]

    class FakeDriver:
        def __init__(self, exc=None):
            self.exc = exc
        def session(self, database=None):
            return FakeSession(self.exc)
        def close(self):
            pass

    monkeypatch.setattr(engine_adapters, "Neo4jError", FakeNeo4jError)
    monkeypatch.setattr(engine_adapters, "ServiceUnavailable", FakeServiceUnavailable)
    monkeypatch.setattr(engine_adapters, "Query", lambda text, timeout=None: text)

    adapter = object.__new__(Neo4jAdapter)
    adapter._database = "neo4j"

    # Server timeout code even without "timeout" in message
    adapter._driver = FakeDriver(FakeNeo4jError("query killed", code="Neo.ClientError.Transaction.TransactionTimedOut"))
    res_code = adapter.execute_compiled_query("MATCH (n) RETURN 1", "N0", 1.0)
    assert res_code.status == "timeout"
    assert res_code.timeout_source == "server_error"
    assert res_code.timing_scope == "client_end_to_end"
    assert res_code.query_execution_ms == res_code.duration_ms

    # Lock acquisition timeout
    assert _is_neo4j_server_timeout(FakeNeo4jError("busy", code="Neo.TransientError.Transaction.LockAcquisitionTimeout"))
    assert not _is_neo4j_server_timeout(FakeNeo4jError("killed", code="Neo.ClientError.Transaction.Terminated"))

    # ServiceUnavailable without timeout indicators stays "error"
    adapter._driver = FakeDriver(FakeServiceUnavailable("Connection refused"))
    res_unavail = adapter.execute_compiled_query("MATCH (n) RETURN 1", "N0", 1.0)
    assert res_unavail.status == "error"
    assert res_unavail.timeout_source == "none"

    # Also check execute_query path with TransactionTimedOut
    monkeypatch.setattr(engine_adapters.time, "sleep", lambda _: None)
    adapter._driver = FakeDriver(FakeNeo4jError("aborted", code="Neo.ClientError.Transaction.TransactionTimedOut"))
    res_legacy = adapter.execute_query(
        "MATCH (n) RETURN 1", "N0", 1.0,
        DatasetConfig("d", "p", "p", "a", "b", "c", "x"),
        "regular1", "pattern1",
    )
    assert res_legacy.status == "timeout"
    assert res_legacy.timeout_source == "server_error"


def test_duckpgq_execute_split_setup_completed_with_interrupted_race_stays_ok_and_resets_worker(tmp_path, monkeypatch):
    db_path = tmp_path / "race.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute("CREATE TABLE t(id INT)")

    worker = _DuckPgqPersistentWorker(
        str(db_path),
        extension_directory=None,
        memory_limit_bytes=0,
    )
    try:
        worker._ensure_started()
        assert worker._process is not None

        responses = [
            {"status": "ok", "timeout_source": "none", "error": "", "record_count": 0, "interrupted": True},
            {"status": "ok", "timeout_source": "none", "error": "", "record_count": 1, "interrupted": False},
            {"status": "ok", "timeout_source": "none", "error": "", "record_count": 0, "interrupted": False},
        ]
        seen_ops = []

        def fake_run_op(sql, timeout_seconds, *, fetch):
            seen_ops.append((sql, timeout_seconds, fetch))
            return responses.pop(0), 1024

        monkeypatch.setattr(worker, "_run_op", fake_run_op)
        res = worker.execute_split(
            "CREATE OR REPLACE TEMP TABLE temp.main.cpq_millennium_adjacency AS SELECT 1 AS id",
            "SELECT count(*) FROM temp.main.cpq_millennium_adjacency",
            timeout_seconds=10.0,
        )
        assert res.status == "ok"
        assert res.timeout_source == "none"
        assert res.record_count == 1
        assert res.adjacency_build_ms is not None
        assert res.query_execution_ms is not None
        assert res.cleanup_duration_ms is not None
        assert len(seen_ops) == 3
        # Worker must be reset cleanly because setup_sql raced with interrupt.
        assert worker._process is None
    finally:
        worker.close()


def test_duckpgq_memory_limit_kill_classifies_as_error_not_timeout(tmp_path):
    db_path = tmp_path / "oom.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute("CREATE TABLE t(id INT)")
        con.execute("INSERT INTO t VALUES (1)")

    # 1024 bytes is guaranteed below the worker process RSS.
    worker = _DuckPgqPersistentWorker(
        str(db_path),
        extension_directory=None,
        memory_limit_bytes=1024,
    )
    try:
        res = worker.execute_split(None, "SELECT count(*) FROM range(1000000)", timeout_seconds=5.0)
        assert res.status == "error"
        assert "memory_limit_exceeded" in res.error
        assert res.timeout_source is None
        assert worker._process is None

        class MemoryLimitAdapter:
            engine_name = "duckpgq"

            def execute_compiled_query(self, *args, **kwargs):
                return res

        rows = run_query_cases(
            MemoryLimitAdapter(),
            [QueryCase("q1", ["SELECT 1"], "N0", metadata={"engine": "duckpgq", "dataset": "d", "template": "t", "pattern": "p"})],
            timeout_seconds=5.0,
        )
        assert rows[0]["status"] == "error"
        assert rows[0]["timeout_source"] == "none"
        summary = summarize_query_means(rows)
        assert summary[0]["timeout_runs"] == 0
        assert summary[0]["error_runs"] == 1
    finally:
        worker.close()


def test_spanner_timeout_exception_classification_is_strict(monkeypatch):
    class FakeStatusCode:
        def __init__(self, name: str):
            self.name = name

        def __str__(self) -> str:
            return f"StatusCode.{self.name}"

    class FakeRpcError(Exception):
        def __init__(self, msg: str, status_code):
            super().__init__(msg)
            self._status_code = status_code

        def code(self):
            return self._status_code

    class DeadlineExceeded(Exception):
        pass

    assert spanner_omni_adapter._is_spanner_timeout_exception(DeadlineExceeded("deadline"))
    assert spanner_omni_adapter._is_spanner_timeout_exception(
        FakeRpcError("rpc failed", FakeStatusCode("DEADLINE_EXCEEDED"))
    )
    assert spanner_omni_adapter._is_spanner_timeout_exception(
        RuntimeError("StatusCode.DEADLINE_EXCEEDED from server")
    )

    # Loose substrings like "504" or generic "timeout" must NOT classify as Spanner deadline timeout.
    assert not spanner_omni_adapter._is_spanner_timeout_exception(RuntimeError("HTTP 504 gateway error"))
    assert not spanner_omni_adapter._is_spanner_timeout_exception(RuntimeError("node id 504 missing"))
    assert not spanner_omni_adapter._is_spanner_timeout_exception(RuntimeError("connection timeout"))
    assert not spanner_omni_adapter._is_spanner_timeout_exception(
        FakeRpcError("504", FakeStatusCode("UNAVAILABLE"))
    )

    class FakeClient:
        def instance(self, _):
            class Inst:
                def database(self, _):
                    return None
            return Inst()

    adapter = SpannerOmniAdapter(client=FakeClient(), container=None)
    monkeypatch.setattr(adapter, "_query", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("node 504 failed")))
    res = adapter.execute_compiled_query("RETURN 1", "N0", 1.0)
    assert res.status == "error"
    assert res.timeout_source == "none"


def test_multibranch_never_fabricates_case_budget_exhausted_and_separates_duckpgq_stats(tmp_path):
    class MultiBranchAdapter:
        engine_name = "duckpgq"

        def __init__(self):
            self.calls = []

        def execute_compiled_query(self, query, start_id, timeout_seconds, *args, **kwargs):
            self.calls.append((query, timeout_seconds))
            if query == "b1":
                return QueryResult(
                    duration_ms=25.0,
                    record_count=0,
                    status="ok",
                    error="",
                    timing_scope="client_end_to_end",
                    adjacency_build_ms=10.0,
                    query_execution_ms=15.0,
                    cleanup_duration_ms=2.0,
                    timeout_source="none",
                )
            return QueryResult(
                duration_ms=12.0,
                record_count=1,
                status="ok",
                error="",
                timing_scope="client_end_to_end",
                adjacency_build_ms=4.0,
                query_execution_ms=8.0,
                cleanup_duration_ms=1.0,
                timeout_source="none",
            )

    adapter = MultiBranchAdapter()
    rows = run_query_cases(
        adapter,
        [
            QueryCase(
                "q_multi",
                ["b1", "b2"],
                "N0",
                metadata={"engine": "duckpgq", "dataset": "d", "template": "t", "pattern": "p"},
            )
        ],
        timeout_seconds=0.01,  # smaller than branch 1 duration (25ms), must still send branch 2!
    )
    assert adapter.calls == [("b1", 0.01), ("b2", 0.01)]
    row = rows[0]
    assert row["status"] == "ok"
    assert row["timeout_source"] == "none"
    assert row["hit"] is True
    assert row["executed_branches"] == 2
    assert row["duration_ms"] == 37.0
    assert row["adjacency_build_ms"] == 14.0
    assert row["query_execution_ms"] == 23.0
    assert row["cleanup_duration_ms"] == 3.0

    summary = summarize_query_means(rows)
    assert summary[0]["mean_adjacency_build_ms"] == 14.0
    assert summary[0]["median_adjacency_build_ms"] == 14.0
    assert summary[0]["mean_query_execution_ms"] == 23.0
    assert summary[0]["median_query_execution_ms"] == 23.0
    write_mean_summary(summary, tmp_path)
    header = (tmp_path / "mean_duration_by_query.csv").read_text().splitlines()[0]
    for col in (
        "mean_adjacency_build_ms",
        "median_adjacency_build_ms",
        "mean_query_execution_ms",
        "median_query_execution_ms",
    ):
        assert col in header
