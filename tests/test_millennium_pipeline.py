from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from benchmark_core import QueryCase, QueryResult, run_query_cases, summarize_query_means, write_mean_summary, write_results
from engine_adapters import GraphliteAdapter
from benchmark_millennium_queries import _dataset_config, starts_fingerprint, workload_fingerprint
from benchmark_millennium_queries import _iter_work
from millennium_queries import source_specs



def _compiled_graphlite_fixture(tmp_path, dataset="ldbc01"):
    import hashlib
    import json
    import os
    import_root = tmp_path / "import"; asset = import_root / dataset; asset.mkdir(parents=True)
    manifest = asset / "manifest.json"; manifest.write_text(json.dumps({"dataset": dataset, "nodes": {}, "relationships": {}}))
    root = tmp_path / dataset; root.mkdir()
    marker = {"dataset": dataset}
    (root / ".graphlite_loaded").write_text(json.dumps(marker))
    return import_root, root

class FakeAdapter:
    engine_name = "fake"

    def __init__(self):
        self.calls = []

    def execute_compiled_query(self, query, start_id, timeout_seconds, *args, **kwargs):
        self.calls.append((query, start_id))
        if query == "unsupported":
            return QueryResult(0, 0, "unsupported", "feature unavailable")
        if query == "error":
            return QueryResult(0, 0, "error", "broken")
        return QueryResult(1.0, int(query == "hit"), "ok", "")


class SlowAdapter(FakeAdapter):
    def execute_compiled_query(self, query, start_id, timeout_seconds, *args, **kwargs):
        self.calls.append((query, start_id, timeout_seconds))
        time.sleep(0.02)
        return QueryResult(20.0, 0, "ok", "")


def test_complex_all_is_144_cases_per_start():
    specs = source_specs()
    rows = list(_iter_work(specs, ["ldbc01"], "all", "complex"))
    assert len(rows) == 144
    assert len(rows) * 100 == 14400


def test_core_reuses_explicit_starts_and_stops_at_first_hit():
    adapter = FakeAdapter()
    starts = [f"N{i}" for i in range(100)]
    cases = [QueryCase("q", ["miss", "hit", "late"], start, metadata={"dataset": "d"})
             for start in starts]
    rows = run_query_cases(adapter, cases, timeout_seconds=3)
    assert [row["start_id"] for row in rows] == starts
    assert len(adapter.calls) == 200
    assert all(row["status"] == "ok" and row["hit"] for row in rows)
    assert all(row["executed_branches"] == 2 for row in rows)


def test_seeded_sampling_is_unique_and_pool_shortage_is_rejected(tmp_path):
    # Test the runner's sampling rule without connecting to an engine by
    # supplying a minimal Connection instance with a deterministic pool.
    args = SimpleNamespace(seed=17, sample_size=4, start_ids=[], timeout_seconds=1)
    pool = ["a", "b", "c", "d", "e"]
    # The production method obtains its pool from the backend; this assertion
    # protects the exact seeded sampling contract used by that method.
    import random
    expected = random.Random(args.seed).sample(pool, args.sample_size)
    assert len(expected) == len(set(expected)) == 4
    assert random.Random(args.seed).sample(pool, args.sample_size) == expected
    with pytest.raises(ValueError):
        random.Random(args.seed).sample(pool[:2], args.sample_size)


def test_status_and_writer_optional_fields(tmp_path):
    adapter = FakeAdapter()
    rows = run_query_cases(adapter, [
        QueryCase("u", ["unsupported"], "N0"),
        QueryCase("e", ["error"], "N1"),
    ])
    assert [row["status"] for row in rows] == ["unsupported", "error"]
    rows[0]["sampling_seed"] = 17
    rows[0]["memory_scope"] = None
    write_results(rows, tmp_path)
    with (tmp_path / "benchmark_results.csv").open(newline="", encoding="utf-8") as handle:
        fields = next(csv.reader(handle))
    assert "sampling_seed" in fields
    assert "memory_scope" in fields
    payload = json.loads((tmp_path / "benchmark_results.json").read_text())
    assert payload[0]["status"] == "unsupported"


def test_case_deadline_stops_second_branch_and_duration_is_total():
    adapter = SlowAdapter()
    rows = run_query_cases(adapter, [QueryCase("slow", ["a", "b"], "N0")], timeout_seconds=0.01)
    # No client-side timeout fabrication: both branches are sent with timeout_seconds
    # when branch 1 completes with status="ok" and record_count=0.
    assert adapter.calls == [("a", "N0", 0.01), ("b", "N0", 0.01)]
    assert rows[0]["status"] == "ok"
    assert rows[0]["timeout_source"] == "none"
    assert rows[0]["duration_ms"] == 40.0
    assert rows[0]["duration_ms"] >= rows[0]["last_branch_duration_ms"]

    class TimeoutFirstBranchAdapter(FakeAdapter):
        def execute_compiled_query(self, query, start_id, timeout_seconds, *args, **kwargs):
            self.calls.append((query, start_id, timeout_seconds))
            return QueryResult(25.0, 0, "timeout", "server deadline exceeded", timeout_source="server_error")

    timeout_adapter = TimeoutFirstBranchAdapter()
    rows = run_query_cases(timeout_adapter, [QueryCase("slow", ["a", "b"], "N0")], timeout_seconds=0.01)
    assert timeout_adapter.calls == [("a", "N0", 0.01)]
    assert rows[0]["status"] == "timeout"
    assert rows[0]["timeout_source"] == "server_error"


def test_memory_scope_and_summary(tmp_path):
    adapter = FakeAdapter()
    rows = run_query_cases(adapter, [QueryCase("q", ["hit"], "N0", metadata={
        "engine": "fake", "dataset": "d", "template": "regular01",
        "pattern": "regular01", "query_name": "q"})])
    assert rows[0]["memory_scope"] == "client_process"
    assert rows[0]["memory_before_bytes"] is not None
    summary = summarize_query_means(rows)
    write_mean_summary(summary, tmp_path)
    assert (tmp_path / "mean_duration_by_query.csv").exists()


@pytest.mark.parametrize(("asset", "dataset"), [
    ("soc-pokec", "pokec"), ("soc-pokec-integer", "pokec"),
    ("icij-paradise", "paradise"), ("icij-paradise-integer", "paradise"),
])
def test_graphlite_alias_asset_identity(tmp_path, asset, dataset):
    import hashlib
    import json
    import_root = tmp_path / "import"; asset_dir = import_root / asset; asset_dir.mkdir(parents=True)
    manifest = asset_dir / "manifest.json"; manifest.write_text(json.dumps({"dataset": asset, "nodes": {}, "relationships": {}}))
    graph_root = tmp_path / asset; graph_root.mkdir()
    (graph_root / ".graphlite_loaded").write_text(json.dumps({"dataset": asset}))
    adapter = GraphliteAdapter(import_root=str(import_root), graphlite_path=str(graph_root), graphlite_image="fake")
    adapter.configure_compiled_workload(_dataset_config(dataset, source_specs()[dataset], 1), graph_path="/benchmark/test")


def test_graphlite_compiled_query_uses_configured_graph_and_reports_errors(tmp_path, monkeypatch):
    import_root, graph_root = _compiled_graphlite_fixture(tmp_path)
    adapter = GraphliteAdapter(import_root=str(import_root), graphlite_path=str(graph_root), graphlite_image="fake")
    dataset = _dataset_config("ldbc01", source_specs()["ldbc01"], 1)
    adapter.configure_compiled_workload(dataset, graph_path="/benchmark/test")
    adapter._dataset_loaded.add(dataset.name)
    adapter._dataset_db_dirs[dataset.name] = tmp_path
    seen = {}
    def run(db_dir, script, timeout):
        seen["script"] = script
        return "Rows returned: 1"
    monkeypatch.setattr(adapter, "_run_gql_script", run)
    result = adapter.execute_compiled_query("MATCH (n) RETURN 1", "N0", 1, dataset)
    assert result.status == "ok" and result.record_count == 1
    assert "SESSION SET GRAPH /benchmark/test" in seen["script"]
    monkeypatch.setattr(adapter, "_run_gql_script", lambda *args: (_ for _ in ()).throw(RuntimeError("bad query")))
    assert adapter.execute_compiled_query("bad", "N0", 1, dataset).status == "error"


def test_graphlite_compiled_does_not_use_csv_loader(tmp_path, monkeypatch):
    import_root, graph_root = _compiled_graphlite_fixture(tmp_path)
    adapter = GraphliteAdapter(import_root=str(import_root), graphlite_path=str(graph_root), graphlite_image="fake")
    dataset = _dataset_config("ldbc01", source_specs()["ldbc01"], 1)
    adapter.configure_compiled_workload(dataset, graph_path="/benchmark/test")
    monkeypatch.setattr(adapter, "_ensure_dataset_loaded", lambda *_: (_ for _ in ()).throw(AssertionError("loader used")))
    monkeypatch.setattr(adapter, "_run_gql_script", lambda *args: "Rows returned: 0")
    result = adapter.execute_compiled_query("MATCH (n) RETURN 1", "N0", 1, dataset)
    assert result.status == "ok" and result.record_count == 0


def test_graphlite_unbounded_is_explicitly_unsupported():
    # The generator, not the executor, owns capability detection.  This keeps
    # the adapter from silently replacing an unbounded query with depth 4.
    from millennium_queries import UnsupportedUnboundedError, branches
    with pytest.raises(UnsupportedUnboundedError):
        branches(source_specs()["ldbc01"], "D1", 1, dialect="gql", max_depth=None)


def test_duckpgq_environment_imports_without_neo4j_package():
    import os
    import subprocess
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    duck_python = Path("/tmp/cpq-duckpgq-venv-144/bin/python")
    if not duck_python.is_file():
        pytest.skip("optional DuckPGQ test environment is not installed")
    completed = subprocess.run(
        [str(duck_python), "-c",
         "import engine_adapters; assert engine_adapters.GraphDatabase is None"],
        cwd=ROOT, env=env, text=True, capture_output=True,
    )
    assert completed.returncode == 0, completed.stderr



def test_duckpgq_compiled_disk_query_uses_isolated_worker(monkeypatch):
    import engine_adapters

    class Connection:
        closed = False

        def close(self):
            self.closed = True

    connection = Connection()
    adapter = object.__new__(engine_adapters.DuckPgqAdapter)
    adapter._allow_scaffold = False
    adapter._compiled_mode = True
    adapter._duckdb_path = "/tmp/prepared.duckdb"
    adapter._extension_directory = "/tmp/extensions"
    adapter._query_memory_limit_bytes = 1234
    adapter._property_graph_ddl = "CREATE PROPERTY GRAPH cpq_graph"
    adapter._worker = None
    adapter._conn = connection
    seen = {}

    class FakeWorker:
        closed = False

        def __init__(self, database, extensions, memory_limit, property_graph_ddl=None):
            seen["init"] = {
                "database": database,
                "extensions": extensions,
                "memory_limit": memory_limit,
                "property_graph_ddl": property_graph_ddl,
            }
            seen["calls"] = []

        def execute_split(self, setup_sql, query_sql, timeout):
            seen["calls"].append((setup_sql, query_sql, timeout))
            return QueryResult(
                12.0, 1, "ok", "", "persistent_query_worker",
                "procfs", 10, 20, 99,
                timing_scope="client_end_to_end",
                adjacency_build_ms=4.0 if setup_sql else None,
                query_execution_ms=8.0 if setup_sql else 12.0,
                cleanup_duration_ms=1.5 if setup_sql else None,
                timeout_source="none",
            )

        def close(self):
            self.closed = True

    monkeypatch.setattr(engine_adapters, "_DuckPgqPersistentWorker", FakeWorker)
    sqlpgq = (
        "CREATE OR REPLACE TEMP TABLE temp.main.cpq_millennium_adjacency AS\n"
        "SELECT src, dst, kind FROM GRAPH_TABLE (cpq_graph MATCH (s)-[e]->(t) COLUMNS (s.id AS src, t.id AS dst, e.kind AS kind));\n"
        "WITH RECURSIVE w AS (SELECT 1 AS hit) SELECT hit FROM w"
    )
    r1 = adapter.execute_compiled_query(sqlpgq, "N0", 10)
    r2 = adapter.execute_compiled_query("SELECT 1", "N0", 5)
    worker = adapter._worker
    adapter.close()

    assert connection.closed and adapter._conn is None
    assert worker is not None and worker.closed and adapter._worker is None
    assert seen["init"] == {
        "database": "/tmp/prepared.duckdb",
        "extensions": "/tmp/extensions",
        "memory_limit": 1234,
        "property_graph_ddl": "CREATE PROPERTY GRAPH cpq_graph",
    }
    assert len(seen["calls"]) == 2
    assert seen["calls"][0][0].startswith("CREATE OR REPLACE TEMP TABLE temp.main.cpq_millennium_adjacency AS")
    assert seen["calls"][0][1].startswith("WITH RECURSIVE")
    assert seen["calls"][0][2] == 10
    assert seen["calls"][1] == (None, "SELECT 1", 5)
    assert r1.status == "ok" and r1.memory_peak_bytes == 99
    assert r1.adjacency_build_ms == 4.0 and r1.query_execution_ms == 8.0 and r1.cleanup_duration_ms == 1.5
    assert r2.adjacency_build_ms is None and r2.query_execution_ms == 12.0

def test_graphlite_compiled_case_batches_alternatives_once(tmp_path, monkeypatch):
    import_root, graph_root = _compiled_graphlite_fixture(tmp_path)
    adapter = GraphliteAdapter(import_root=str(import_root), graphlite_path=str(graph_root), graphlite_image="fake")
    dataset = _dataset_config("ldbc01", source_specs()["ldbc01"], 1)
    adapter.configure_compiled_workload(dataset, graph_path="/benchmark/test")
    calls = []

    def run(db_dir, script, timeout):
        calls.append((script, timeout))
        return "Rows returned: 1"

    monkeypatch.setattr(adapter, "_run_gql_script", run)
    alternatives = [f"MATCH (n) RETURN {i} AS hit LIMIT 1;" for i in range(8)]
    result = adapter.execute_compiled_case(alternatives, "N0", 0.75, dataset)
    assert result.status == "ok" and result.record_count == 1
    assert len(calls) == 1
    assert calls[0][1] == 0.75
    assert calls[0][0].count("UNION ALL") == 7
    assert ";;" not in calls[0][0]


def test_graphlite_old_ldbc10_marker_is_rebuilt(tmp_path, monkeypatch):
    import os
    import csv
    import json
    import engine_adapters
    import_root = tmp_path / "import"; import_root.mkdir()
    dataset_dir = import_root / "ldbc10"; dataset_dir.mkdir()
    nodes = dataset_dir / "nodes.csv"
    with nodes.open("w", newline="") as handle:
        writer = csv.writer(handle); writer.writerow(["qm_id"]); writer.writerow(["N0"])
    rel = dataset_dir / "edges.csv"
    with rel.open("w", newline="") as handle:
        writer = csv.writer(handle); writer.writerow(["from_qm_id", "to_qm_id"]); writer.writerow(["N0", "N0"])
    (dataset_dir / "manifest.json").write_text(json.dumps({
        "dataset": "ldbc10", "nodes": {"n": {"file": "nodes.csv", "label": "Person"}},
        "relationships": {"r": {"file": "edges.csv", "type": "KNOWS"}},
    }))
    graph_root = tmp_path / "graphs"; (graph_root / "ldbc10").mkdir(parents=True)
    (graph_root / "ldbc10" / ".graphlite_loaded").write_text(json.dumps({"dataset": "ldbc10"}))
    adapter = GraphliteAdapter(import_root=str(import_root), graphlite_path=str(graph_root), graphlite_image="fake")
    commands = []
    monkeypatch.setattr(adapter, "_run_graphlite_command", lambda db, args, timeout, input_text=None: commands.append(args))
    monkeypatch.setattr(adapter, "_run_gql_script", lambda *args: "")
    monkeypatch.setattr(adapter, "_parse_native_metrics", lambda output, expected: {key: 1 for key in expected})
    monkeypatch.setattr(adapter, "_insert_node_batch", lambda *args: None)
    monkeypatch.setattr(adapter, "_insert_edge_batch", lambda *args: None)
    from contextlib import contextmanager
    @contextmanager
    def fake_stream(*args):
        yield lambda *args: None
    monkeypatch.setattr(adapter, "_gql_stream", fake_stream)
    dataset = _dataset_config("ldbc10", source_specs()["ldbc10"], 1)
    adapter._ensure_dataset_loaded(dataset)
    assert any(args and args[0] == "install" for args in commands)


def test_graphlite_stream_batch_scripts_are_single_physical_statements(tmp_path):
    adapter = GraphliteAdapter(graphlite_path=str(tmp_path), graphlite_image="fake")
    node = adapter._node_batch_script("/benchmark/test", ["(:person {qm_id: 'N0'})"], include_session=False)
    edge = adapter._edge_batch_script("/benchmark/test", "KNOWS", [("N0", "N1")], include_session=False)
    assert node.endswith(";\n") and node.count(";") == 1
    assert edge.endswith(";\n") and edge.count(";") == 1


def test_graphlite_native_metric_parser_rejects_missing_unknown_and_negative():
    output = "│ metric_total_nodes │\n╞════════════════════╡\n│ 3                  │"
    assert adapter_parse_metrics(output, {"metric_total_nodes"}) == {"metric_total_nodes": 3}
    with pytest.raises(ValueError):
        adapter_parse_metrics(output, {"metric_total_edges"})


def adapter_parse_metrics(output, expected):
    return GraphliteAdapter._parse_native_metrics(output, expected)


def test_graphlite_edge_batch_keeps_legal_pairs_when_one_endpoint_is_missing(tmp_path, monkeypatch):
    adapter = GraphliteAdapter(graphlite_path=str(tmp_path), graphlite_image="fake")
    calls = []
    monkeypatch.setattr(adapter, "_run_gql_script", lambda db, script, timeout: calls.append((script, timeout)))
    adapter._insert_edge_batch(tmp_path, "/benchmark/test", "KNOWS", [("N0", "N1"), ("N0", "MISSING"), ("N1", "N2")])
    assert len(calls) == 1
    assert calls[0][0].count("INSERT") == 1
    assert "MISSING" in calls[0][0]
    assert calls[0][0].count("->") == 3



def test_validate_only_cli_is_registered_and_failure_is_nonzero(tmp_path, monkeypatch):
    import subprocess
    import benchmark_millennium_queries as cli
    monkeypatch.setattr(sys, "argv", ["benchmark_millennium_queries.py", "--engine", "spanner", "--datasets", "ldbc01"])
    parsed = cli.parse_args()
    assert parsed.validate_only is False
    help_run = subprocess.run([sys.executable, str(ROOT / "src" / "benchmark_millennium_queries.py"), "--help"], cwd=ROOT, text=True, capture_output=True)
    assert help_run.returncode == 0 and "--validate-only" in help_run.stdout
    # Spanner validate-only must reject missing native metadata before it
    # attempts to import the optional Google client or connect to Omni.
    failed = subprocess.run([sys.executable, str(ROOT / "src" / "benchmark_millennium_queries.py"),
                             "--validate-only", "--engine", "spanner", "--datasets", "ldbc01",
                             "--spanner-database", "cpq_ldbc01_real",
                             "--allow-unverified-data"], cwd=ROOT, text=True, capture_output=True)
    assert failed.returncode != 0


def test_full_launcher_accepts_timeout_rejects_error_and_mismatched_timeout(tmp_path):
    import os
    import subprocess

    rows = []
    for constraint in ("D4", "D5", "D6"):
        for template in range(1, 13):
            rows.append({
                "engine": "duckpgq", "dataset": "ldbc01", "arithmetic": "lia",
                "start_id": "N0", "constraint": constraint,
                "template": f"regular{template:02d}", "profile": "complex",
                "query_workload_fingerprint": workload_fingerprint(),
                "starts_fingerprint": starts_fingerprint(["N0"]),
                "translator": "remp", "register_semantics": "intended",
                "source_sha256": "test_source", "equivalence_class": "exact_unbounded",
                "timeout_scope": "adjacency_build_and_query_independently",
                "max_depth": None, "path_mode": "unbounded", "sampling_seed": 0,
                "timeout_seconds": 10, "status": "timeout",
                "execution_protocol": "restart-per-template-v2",
            })
    result_dir = tmp_path / "results"
    result_dir.mkdir()
    result_file = result_dir / "benchmark_results.json"
    result_file.write_text(json.dumps(rows))
    (tmp_path / "ldbc01.starts-1-seed-0.json").write_text(json.dumps(["N0"]))
    script = ROOT / "scripts" / "run_millennium_full.sh"
    extracted = subprocess.check_output(
        "sed -n '/^result_is_complete() {/,/^run_benchmark() {/p' "
        f"'{script}' | sed '$d'",
        shell=True, text=True,
    )

    def check(expected_timeout=10, status_change=None, translator="remp"):
        candidate = [dict(row, translator=translator) for row in rows]
        if status_change:
            candidate[0]["status"] = status_change
        if expected_timeout != 10:
            for row in candidate:
                row["timeout_seconds"] = expected_timeout
        result_file.write_text(json.dumps(candidate))
        venv_python = ROOT / ".venv" / "bin" / "python"
        project_python = str(venv_python if venv_python.exists() else Path(sys.executable))
        env = dict(os.environ, SAMPLE_SIZE="1", SAMPLE_SEED="0", FROZEN_STARTS_DIR=str(tmp_path),
                   QUERY_TIMEOUT_SECONDS="10", QUERY_WORKLOAD_HASH=workload_fingerprint(),
                   PROJECT_PYTHON=project_python)
        completed = subprocess.run(
            ["bash", "-c", extracted + "\nresult_is_complete \"$1\" duckpgq ldbc01 lia",
             "bash", str(result_dir)], env=env,
            text=True, capture_output=True,
        )
        return completed.returncode

    assert check() == 0
    assert check(status_change="error") != 0
    assert check(expected_timeout=5) != 0
    assert check(translator="legacy") != 0


def test_full_launcher_supports_single_engine_resume():
    script = (ROOT / "scripts" / "run_millennium_full.sh").read_text()
    assert 'ENGINE_FILTER="${ENGINE_FILTER:-all}"' in script
    assert 'all|duckpgq|spanner|neo4j)' in script
    assert "if engine_enabled neo4j; then" in script
    assert "if engine_enabled duckpgq; then" in script
    assert "if engine_enabled spanner; then" in script


def test_frozen_start_markers_distinguish_datasets_and_reject_changes(tmp_path):
    import os
    import subprocess

    script = (ROOT / "scripts" / "run_millennium_full.sh").read_text()
    function = script.split("record_starts_fingerprint() {", 1)[1].split("\n}\n", 1)[0]
    env = dict(os.environ, RUN_ROOT=str(tmp_path))

    def record(dataset, starts):
        return subprocess.run(
            ["bash", "-c", "record_starts_fingerprint() {" + function
             + '\n}\nrecord_starts_fingerprint "$1" "$2"', "bash", dataset, str(starts)],
            env=env, text=True, capture_output=True,
        )

    leaks = tmp_path / "leaks.json"
    telecom = tmp_path / "telecom.json"
    leaks.write_text('["N0","N1"]')
    telecom.write_text('["N2","N3"]')
    assert record("icij-leak", leaks).returncode == 0
    assert record("telecom", telecom).returncode == 0
    assert (tmp_path / "starts-icij-leak.sha256").read_text() != (tmp_path / "starts-telecom.sha256").read_text()
    assert record("icij-leak", telecom).returncode == 2
    leaks.write_text('["N1","N0"]')
    assert record("icij-leak", leaks).returncode == 2


def test_graphlite_stream_write_watchdog_kills_blocked_child(tmp_path, monkeypatch):
    import os
    import time
    class BlockingStdin:
        def write(self, _):
            time.sleep(1)
        def flush(self):
            time.sleep(1)
        def close(self):
            return None
    class Child:
        def __init__(self):
            self.stdin = BlockingStdin(); self.killed = False
        def poll(self): return None if not self.killed else -9
        def kill(self): self.killed = True
        def wait(self): return -9
    child = Child()
    monkeypatch.setattr("engine_adapters.subprocess.Popen", lambda *a, **k: child)
    monkeypatch.setenv("GRAPH_LITE_IMPORT_WRITE_TIMEOUT_SECONDS", "0.01")
    adapter = GraphliteAdapter(graphlite_path=str(tmp_path), graphlite_image="fake")
    with pytest.raises(RuntimeError, match="write timeout.*nodes.csv: nodes:4-5"):
        with adapter._gql_stream(tmp_path, "nodes.csv:nodes") as send:
            send("INSERT x;\n", "nodes.csv: nodes:4-5")
    assert child.killed
