"""Control-flow tests use simulated executors, never native agreement evidence."""
from argparse import Namespace
import hashlib
import json
from pathlib import Path
import sys

import run as runner


class SourceStub:
    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def query(self, text):
        return {"columns": ["n"], "rows": [["V2"]], "raw": "n\nV2\n"}


def fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "Millennium", SourceStub)
    suite = tmp_path / "mdb/tests/mql/test_suites/data_test_one"
    (suite / "queries").mkdir(parents=True)
    (suite / "data_test_one.qm").write_text('P1 :person\nV2 :vehicle\nP1->V2 :owns\n')
    source = 'MATCH (P1) =[DATA_TEST INT MID (person {true})/(:owns {true})+]=> (?n) RETURN ?n\n'
    (suite / "queries/q.mql").write_text(source)
    # Deliberately stale fixture: proving it is not the comparison oracle.
    (suite / "queries/q.csv").write_text('n\nWRONG\n')
    args = Namespace(mode="check", millennium=tmp_path / "mdb", mdb=Path(sys.executable),
                     output=tmp_path / "out", queries=None, config=tmp_path / "config.json",
                     ordered=False, timeout=1)
    query = "MATCH (s)-[:owns]->+(t) RETURN t.qm_id AS n\n"
    gen_code = ("import json,sys; p=json.load(sys.stdin); "
                "assert 'expected_csv' not in p and 'mdb_result' not in p; "
                "print(json.dumps({'query':" + repr(query) + "}))")
    exec_code = ("import json,sys; p=json.load(sys.stdin); "
                 "assert p['query']==" + repr(query) + "; "
                 "print(json.dumps({'columns':['n'],'rows':[['V2']]}))")
    config = {"generator": [sys.executable, "-c", gen_code],
              "targets": {t: {"executor": [sys.executable, "-c", exec_code]} for t in runner.TARGETS}}
    args.config.write_text(json.dumps(config))
    return args, config, query


def test_generated_input_executes_unchanged_and_uses_live_baseline(tmp_path, monkeypatch):
    args, _, query = fixture(tmp_path, monkeypatch)
    assert runner.run(args) == 0
    report = json.loads((args.output / "report.json").read_text())
    assert report["summary"]["all_targets_agree"]
    assert report["summary"]["comparison_count"] == 3
    assert report["summary"]["fixture_disagreements"] == 1
    assert {r["query_sha256"] for r in report["comparisons"]} == {hashlib.sha256(query.encode()).hexdigest()}
    for path in args.output.rglob("generate.request.json"):
        payload = json.loads(path.read_text())
        assert "WRONG" not in path.read_text()
        assert set(payload) == {"case_id", "source_query", "query_path", "graph_path", "source_sha256", "graph_sha256", "target"}


def test_wrong_results_and_missing_engines_are_not_passes(tmp_path, monkeypatch):
    args, config, _ = fixture(tmp_path, monkeypatch)
    config["targets"]["cypher"]["executor"] = [sys.executable, "-c", "print('{\"columns\":[\"n\"],\"rows\":[]}')"]
    config["targets"]["gql"] = {}
    args.config.write_text(json.dumps(config))
    assert runner.run(args) == 1
    report = json.loads((args.output / "report.json").read_text())
    assert report["summary"]["comparison_status"] == {"engine_unavailable": 1, "mismatch": 1, "pass": 1}
    assert not report["summary"]["all_targets_agree"]


def test_missing_translations_fail_without_fallback(tmp_path, monkeypatch):
    args, _, _ = fixture(tmp_path, monkeypatch)
    args.config = None
    assert runner.run(args) == 1
    report = json.loads((args.output / "report.json").read_text())
    assert report["summary"]["comparison_status"] == {"missing_translation": 3}


def test_file_queries_are_accepted_without_generator(tmp_path, monkeypatch):
    args, config, query = fixture(tmp_path, monkeypatch)
    del config["generator"]
    args.config.write_text(json.dumps(config))
    args.queries = tmp_path / "queries"
    path = args.queries / "data_test_one/data_test_one/queries/q"
    path.mkdir(parents=True)
    for target in runner.TARGETS:
        (path / f"{target}.query").write_text(query)
    assert runner.run(args) == 0
