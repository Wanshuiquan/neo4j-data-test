import csv
import hashlib
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from prepare_millennium_duckdb import prepare

def _bundle(tmp_path, dataset="soc-pokec", integer=False, duplicate=False, dangling=False, expected_hash=None, expected_rows=None):
    bundle = tmp_path / (dataset + ("-integer" if integer else ""))
    bundle.mkdir(parents=True)
    nodes = bundle / "nodes_people.csv"
    rows = [("N0", "10", "20"), ("N0" if duplicate else "N1", "11", "21")]
    with nodes.open("w", newline="") as h:
        w = csv.writer(h); w.writerow(["qm_id", "AGE", "completion_percentage"]); w.writerows(rows)
    rel = bundle / "relationships_knows.csv"
    with rel.open("w", newline="") as h:
        w = csv.writer(h); w.writerow(["from_qm_id", "to_qm_id"]); w.writerow(["N0", "N9" if dangling else "N1"])
    node_info = {"label": "people", "file": nodes.name, "properties": [{"name":"AGE", "type":"integer"}, {"name":"completion_percentage", "type":"integer"}]}
    if expected_hash is not None: node_info["sha256"] = expected_hash
    if expected_rows is not None: node_info["row_count"] = expected_rows
    manifest = {"dataset": dataset + ("-integer" if integer and not dataset.endswith("-integer") else ""), "nodes": {"p": node_info}, "relationships": {"r": {"type":"knows", "file": rel.name, "properties": []}}}
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    qm = tmp_path / "source.qm"
    qm.write_text("N0:people AGE:10 completion_percentage:20\nN1:people AGE:11 completion_percentage:21\nN0->N1:knows\n")
    return bundle, qm

def test_csv_fast_path_preserves_schema_direction_types_and_metadata(tmp_path):
    bundle, qm = _bundle(tmp_path, integer=True)
    meta = prepare(qm, tmp_path / "out.duckdb", "pokec", "lia", csv_bundle=bundle)
    assert (meta["nodes"], meta["edges"], meta["numeric_mode"]) == (2, 1, "INT")
    import duckdb
    with duckdb.connect(str(tmp_path / "out.duckdb"), read_only=True) as con:
        assert con.execute("select labels,x,y from cpq_nodes where qm_id='N0'").fetchone() == ("|people|", 10, 20)
        assert con.execute("select src,dst,kind from cpq_edges").fetchone() == (0, 1, "knows")
        assert {r[0] for r in con.execute("show tables").fetchall()} == {"cpq_edges", "cpq_metadata", "cpq_nodes"}
    assert meta["source_qm_sha256"] == hashlib.sha256(qm.read_bytes()).hexdigest()

def test_csv_fast_path_rejects_hash_row_truncation_duplicate_and_dangling(tmp_path):
    bundle, qm = _bundle(tmp_path / "hash", expected_hash="bad")
    with pytest.raises(ValueError, match="SHA-256"):
        prepare(qm, tmp_path / "hash.db", "pokec", "lra", csv_bundle=bundle)
    bundle, qm = _bundle(tmp_path / "rows", expected_rows=99)
    with pytest.raises(ValueError, match="row count"):
        prepare(qm, tmp_path / "rows.db", "pokec", "lra", csv_bundle=bundle)
    bundle, qm = _bundle(tmp_path / "dup", duplicate=True)
    with pytest.raises(Exception):
        prepare(qm, tmp_path / "dup.db", "pokec", "lra", csv_bundle=bundle)
    bundle, qm = _bundle(tmp_path / "dangling", dangling=True)
    with pytest.raises(ValueError, match="dangling"):
        prepare(qm, tmp_path / "dangling.db", "pokec", "lra", csv_bundle=bundle)

def test_csv_fast_path_supports_telecom_wide_tables(tmp_path):
    bundle = tmp_path / "telecom-integer"; bundle.mkdir()
    props = [f"attr{i}" for i in range(1, 42)]
    nodes = []
    for label, ident in zip(("cell", "user", "app", "package"), ("N0", "N1", "N2", "N3")):
        path = bundle / f"nodes_{label}.csv"
        with path.open("w", newline="") as h:
            w=csv.writer(h); w.writerow(["qm_id", *props]); w.writerow([ident, *range(1,42)])
        nodes.append({"label":label,"file":path.name,"properties":[{"name":x,"type":"integer"} for x in props]})
    rel=bundle/"relationships_bought.csv"
    with rel.open("w",newline="") as h:
        w=csv.writer(h); w.writerow(["from_qm_id","to_qm_id","attr1","attr2"]); w.writerow(["N0","N1","3","4"])
    manifest={"dataset":"telecom-integer","nodes":{str(i):x for i,x in enumerate(nodes)},"relationships":{"r":{"type":"bought","file":rel.name,"properties":[]}}}
    (bundle/"manifest.json").write_text(json.dumps(manifest))
    qm=tmp_path/"telecom.qm"; qm.write_text("N0:cell attr1:1 attr2:2\nN1:user attr1:1 attr2:2\n")
    meta=prepare(qm,tmp_path/"telecom.db","telecom","lia",csv_bundle=bundle)
    assert (meta["nodes"],meta["edges"],meta["scale"]) == (4,1,1000)


def test_ldbc10_csv_cross_file_duplicates_first_write_wins(tmp_path):
    bundle = tmp_path / "ldbc10"
    bundle.mkdir()
    entries = {}
    for index, (label, rows) in enumerate([
        ("Person", [("N0", "10", "20"), ("N1", "11", "21")]),
        ("Person", [("N0", "999", "999")]),
        ("Tag", [("N2", "12", "22")]),
        ("TagClass", [("N3", "13", "23")]),
    ]):
        path = bundle / f"nodes_{index}.csv"
        with path.open("w", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["qm_id", "id", "uid"])
            writer.writerows(rows)
        entries[str(index)] = {
            "label": label,
            "file": path.name,
            "properties": [{"name": "id", "type": "integer"}, {"name": "uid", "type": "integer"}],
        }
    rel = bundle / "relationships_KNOWS.csv"
    with rel.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["from_qm_id", "to_qm_id"])
        writer.writerow(["N0", "N1"])
    manifest = {
        "dataset": "ldbc10",
        "nodes": entries,
        "relationships": {"r": {"type": "KNOWS", "file": rel.name, "properties": []}},
    }
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    qm = tmp_path / "source.qm"
    qm.write_text("N0:Person id:10 uid:20\nN1:Person id:11 uid:21\n")
    meta = prepare(qm, tmp_path / "ldbc10.db", "ldbc10", "lra", csv_bundle=bundle)
    assert (meta["nodes"], meta["edges"], meta["duplicate_nodes_skipped"]) == (4, 1, 1)
    import duckdb
    with duckdb.connect(str(tmp_path / "ldbc10.db"), read_only=True) as con:
        assert con.execute("SELECT x,y FROM cpq_nodes WHERE qm_id='N0'").fetchone() == (10.0, 20.0)
        assert con.execute("SELECT count(*) FROM cpq_edges e LEFT JOIN cpq_nodes s ON s.id=e.src LEFT JOIN cpq_nodes t ON t.id=e.dst WHERE s.id IS NULL OR t.id IS NULL").fetchone()[0] == 0


def test_ldbc10_csv_skips_dangling_and_reindexes_edges(tmp_path):
    bundle, qm = _bundle(tmp_path / "mixed")
    manifest = json.loads((bundle / "manifest.json").read_text())
    base = manifest["nodes"]["p"]
    base["properties"] = [{"name": "id", "type": "integer"}, {"name": "uid", "type": "integer"}]
    manifest["dataset"] = "ldbc10"
    manifest["nodes"] = {str(i): dict(base, label=label) for i, label in enumerate(("Person", "Person", "Tag", "TagClass"))}
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    rel = bundle / "relationships_knows.csv"
    with rel.open("w", newline="") as h:
        w = csv.writer(h); w.writerow(["from_qm_id", "to_qm_id"]); w.writerow(["N0", "N9"]); w.writerow(["N1", "N0"])
    meta = prepare(qm, tmp_path / "mixed.db", "ldbc10", "lra", csv_bundle=bundle)
    assert (meta["source_edge_rows"], meta["dangling_edges_skipped"], meta["invalid_edge_rows"], meta["edges"]) == (2, 1, 0, 1)
    import duckdb
    with duckdb.connect(str(tmp_path / "mixed.db"), read_only=True) as con:
        assert con.execute("select id,src,dst from cpq_edges").fetchall() == [(0, 1, 0)]


def test_ldbc10_qm_skips_dangling_and_reindexes_edges(tmp_path):
    qm = tmp_path / "source.qm"
    qm.write_text("N0:Person id:10 uid:20\nN1:Person id:11 uid:21\nN0->N9:knows\nN1->N0:knows\n")
    meta = prepare(qm, tmp_path / "mixed-qm.db", "ldbc10", "lra")
    assert (meta["source_edge_rows"], meta["dangling_edges_skipped"], meta["invalid_edge_rows"], meta["edges"]) == (2, 1, 0, 1)
    import duckdb
    with duckdb.connect(str(tmp_path / "mixed-qm.db"), read_only=True) as con:
        assert con.execute("select id,src,dst from cpq_edges").fetchall() == [(0, 1, 0)]
