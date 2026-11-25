import csv
import json
import os
import subprocess
import sys
import pytest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from convert_qm_to_csv import DEFAULT_INPUT_DIR, DEFAULT_OUTPUT_DIR, MemoryMonitor, convert_qm_file, parse_qm_line


def test_default_paths_are_workspace_relative(monkeypatch):
    monkeypatch.delenv("MILLENNIUM_ROOT", raising=False)
    monkeypatch.delenv("MILLENNIUM_DATA_ROOT", raising=False)
    import importlib
    import convert_qm_to_csv
    module = importlib.reload(convert_qm_to_csv)
    assert module.DEFAULT_INPUT_DIR.parts[-3:] == ("MillenniumDB", "evaluation", "data")
    assert module.DEFAULT_OUTPUT_DIR.parts[-2:] == ("neo4j", "import")


def test_millennium_root_and_specific_overrides_are_honored(tmp_path):
    base = tmp_path / "base"
    query_root = tmp_path / "query-root"
    data_root = tmp_path / "data-root"
    suite = tmp_path / "suite.py"
    suite.write_text("QUERY_SPECS = {}\n", encoding="utf-8")
    env = os.environ.copy()
    env.update(
        MILLENNIUM_ROOT=str(base),
        MILLENNIUM_QUERY_ROOT=str(query_root),
        MILLENNIUM_DATA_ROOT=str(data_root),
        MILLENNIUM_QUERY_SUITE=str(suite),
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
    )
    code = "import convert_qm_to_csv as c, run_queries as r, millennium_queries as m; print(c.DEFAULT_INPUT_DIR); print(r.DEFAULT_QUERY_ROOT); print(m.SOURCE)"
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    assert result.stdout.splitlines() == [str(data_root), str(query_root), str(suite)]
    env.pop("MILLENNIUM_QUERY_ROOT")
    env.pop("MILLENNIUM_DATA_ROOT")
    env.pop("MILLENNIUM_QUERY_SUITE")
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    assert result.stdout.splitlines() == [str(base / "evaluation" / "data"), str(base / "evaluation" / "script"), str(base / "evaluation" / "query_suite.py")]


def test_edge_whitespace_properties_and_csv_output(tmp_path):
    lines = [
        "N0:person name:\"Alice\"",
        "N1:person name:\"Bob\"",
        "N0->N1:KNOWS weight:7 note:\"plain string\"",
        "N0 -> N1 :KNOWS weight:8 note:\"space\"",
        "N0\t->\tN1\t:\tKNOWS weight:9 note:\"tab\"",
    ]
    qm = tmp_path / "paradise-smoke.qm"
    qm.write_text("\n".join(lines) + "\n", encoding="utf-8")

    for line in lines[2:]:
        kind, label, props, types, _, source, target = parse_qm_line(line, qm, 1)
        assert (kind, label, source, target) == ("edge", "KNOWS", "N0", "N1")
        assert types == {"weight": "integer", "note": "string"}
        assert props["weight"].isdigit()

    dataset = convert_qm_file(qm, tmp_path / "out", MemoryMonitor(), 200)
    with (dataset / "relationships_KNOWS.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 3
    assert [row["weight"] for row in rows] == ["7", "8", "9"]
    assert [row["note"] for row in rows] == ["plain string", "space", "tab"]
    manifest = json.loads((dataset / "manifest.json").read_text())
    props = {item["name"]: item["type"] for item in manifest["relationships"]["KNOWS"]["properties"]}
    assert props == {"weight": "integer", "note": "string"}


def test_multiline_reader_handles_nodes_edges_n_text_blanks_and_errors(tmp_path):
    from convert_qm_to_csv import iter_qm_records, parse_qm_line
    qm = tmp_path / "multiline.qm"
    qm.write_text(
        'N0:person name:"Alice\n'
        'N123 says \\"hello\\"\n'
        '\n'
        'world" oid:10 iid:20\n'
        'N1:person name:"Bob" oid:11 iid:21\n'
        'N0 -> N1 :knows note:"edge\n'
        'N777 continuation"\n',
        encoding="utf-8",
    )
    records = list(iter_qm_records(qm))
    assert len(records) == 3
    assert (records[0][1], records[0][2]) == (1, 4)
    parsed = parse_qm_line(records[0][0], qm, "1-4")
    assert "N123 says" in parsed[2]["name"]
    assert '\\"hello\\"' in parsed[2]["name"]
    assert records[2][1:] == (6, 7)

    bad = tmp_path / "bad.qm"
    bad.write_text('N0:person name:"unterminated\nN123 continuation\n', encoding="utf-8")
    with pytest.raises(ValueError, match="physical lines 1-2"):
        list(iter_qm_records(bad))

    illegal = tmp_path / "illegal.qm"
    illegal.write_text('N0:person name:"ok"\nnot a QM record\n', encoding="utf-8")
    with pytest.raises(ValueError, match="physical lines 2-2"):
        list(iter_qm_records(illegal))
