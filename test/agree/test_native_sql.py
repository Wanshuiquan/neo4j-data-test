from pathlib import Path
import json
import os
import subprocess
import sys
import pytest
from native_sql import NativeSQL, load_graph
from source_parser import parse_qm

def test_execute_preserves_supplied_query_text():
    with NativeSQL() as db:
        assert db.execute("SELECT 1 AS answer") == {"columns": ["answer"], "rows": [[1]]}

def test_load_graph_keeps_literal_edges_and_attributes():
    g=parse_qm(Path(__file__).resolve().parents[3] / "MillenniumDB/tests/mql/test_suites/data_test_lia/data_test_lia.qm")
    with NativeSQL() as db:
        load_graph(db.connection,g)
        r=db.execute("SELECT kind FROM data_test_edges WHERE kind='savings' LIMIT 1")
        assert r["rows"] == [["savings"]]


def test_native_subprocess_files(tmp_path):
    from native_sql import run_files
    (tmp_path / "setup.sql").write_text("CREATE TABLE original(v INT); INSERT INTO original VALUES(3);")
    (tmp_path / "query.sql").write_text("SELECT v FROM original")
    result = run_files(tmp_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["rows"] == [[3]]


def test_protocol_preserves_parameters(tmp_path):
    script = Path(__file__).with_name("native_sql.py")
    request = {"target": "sql", "query": "SELECT $p AS p", "params": {"p": 37}}
    result = subprocess.run([sys.executable, str(script), "--protocol"],
                            input=json.dumps(request), capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["rows"] == [[37]]


def test_sqlpgq_missing_extension_cannot_fallback(tmp_path):
    script = Path(__file__).with_name("native_sql.py")
    env = dict(os.environ, AGREE_DUCKPGQ_EXTENSION=str(tmp_path / "missing.duckdb_extension"))
    result = subprocess.run([sys.executable, str(script), "--protocol"],
                            input=json.dumps({"target": "sqlpgq", "query": "SELECT 1"}),
                            env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert not result.stdout.strip()
