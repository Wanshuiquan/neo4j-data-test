from pathlib import Path
import hashlib
import sys
import json
import pytest
from adapters import AdapterError, execute, generate, request, validate_generated, AdapterCommand


def cmd(code):
    return [sys.executable, "-c", code]


def payload(tmp_path):
    g = tmp_path / "g.qm"; g.write_text("P1 :person\n")
    q = tmp_path / "q.mql"; q.write_text("MATCH ...")
    return request("case1", q.read_text(), q, g, hashlib.sha256(q.read_bytes()).hexdigest(), "cypher", hashlib.sha256(g.read_bytes()).hexdigest())


def test_generator_and_executor_protocol(tmp_path):
    p = payload(tmp_path)
    g = cmd("import json,sys; json.load(sys.stdin); print(json.dumps({'query':'MATCH (n) RETURN n'}))")
    translated = generate(g, p, tmp_path / "a")
    e = cmd("import json,sys; json.load(sys.stdin); print(json.dumps({'columns':['n'],'rows':[[1]]}))")
    assert execute(e, p, translated, tmp_path / "a") == {'columns':['n'], 'rows':[[1]], 'target':'cypher'}


def test_missing_query_and_oracle_are_rejected(tmp_path):
    p = payload(tmp_path)
    try:
        generate(cmd("print('{}')"), p, tmp_path / "b")
    except AdapterError:
        pass
    else:
        raise AssertionError("missing generator query was accepted")
    p["expected_csv"] = "forbidden"
    try:
        generate(cmd("print('{}')"), p, tmp_path / "c")
    except AdapterError:
        pass
    else:
        raise AssertionError("oracle input was accepted")


@pytest.mark.parametrize("value", [{}, {"query": ""}, {"query": "a", "query_file": "/tmp/a"},
                                 {"query": "a", "setup_sql": 42}, {"query_file": "relative.gql"}])
def test_invalid_generated_envelopes(value):
    with pytest.raises(AdapterError):
        validate_generated(value)


def test_absolute_query_file_survives_execute_validation(tmp_path):
    path = tmp_path / "input.gql"
    query = "MATCH (s)-[:friend]->+(t) RETURN t\n"
    path.write_text(query)
    generated = validate_generated({"query_file": str(path)})
    code = ("import json,sys; p=json.load(sys.stdin); assert p['query']==" + repr(query) +
            "; print(json.dumps({'columns': ['t'], 'rows': []}))")
    assert execute(cmd(code), payload(tmp_path), generated, tmp_path / "log")["rows"] == []


@pytest.mark.parametrize("code", ["print('not JSON')", "raise SystemExit(4)",
                                  "print('[]')"])
def test_generator_process_failures(code, tmp_path):
    with pytest.raises(AdapterError):
        generate(cmd(code), payload(tmp_path), tmp_path / "log")


def test_timeout_and_missing_executable(tmp_path):
    with pytest.raises(AdapterError, match="timed out"):
        generate({"argv": cmd("import time; time.sleep(10)"), "timeout": .05}, payload(tmp_path), tmp_path / "timeout")
    with pytest.raises(AdapterError, match="process failed"):
        generate([str(tmp_path / "nonexistent")], payload(tmp_path), tmp_path / "missing")


@pytest.mark.parametrize("out", [
    {"columns": ["a"], "rows": [[1, 2]]},
    {"columns": ["a"], "rows": [[1]], "target": "sql"},
    {"columns": ["a"], "rows": [[1]], "dialect": "sql"},
    {"columns": "a", "rows": [[1]]},
])
def test_invalid_executor_result_is_not_success(out, tmp_path):
    with pytest.raises(AdapterError):
        execute(cmd("print(" + repr(json.dumps(out)) + ")"), payload(tmp_path),
                {"query": "RETURN 1"}, tmp_path / "bad")


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_invalid_timeout(timeout):
    with pytest.raises(AdapterError):
        AdapterCommand.from_json({"argv": [sys.executable], "timeout": timeout})
