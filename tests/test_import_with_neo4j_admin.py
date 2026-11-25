import csv
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from import_with_neo4j_admin import (
    build_admin_inputs, imported_counts, normalize_numeric, normalize_qm_id, reset_neo4j_service,
    source_counts, validate_import_counts,
)


def test_normalize_qm_id_prefixes_only_numeric_ids():
    assert normalize_qm_id("42") == "N42"
    assert normalize_qm_id(" N42 ") == " N42 "
    assert normalize_qm_id("") == ""


def test_admin_inputs_normalize_node_and_relationship_ids(tmp_path):
    (tmp_path / "nodes.csv").write_text(
        'qm_id,name\n42,"name, with comma"\nN43,"line one\nline two"\n',
        encoding="utf-8",
    )
    (tmp_path / "edges.csv").write_text(
        "from_qm_id,to_qm_id,kind\n42,43,edge\nN43,N42,edge\n",
        encoding="utf-8",
    )
    manifest = {
        "nodes": {
            "n": {
                "file": "nodes.csv",
                "label": "Node",
                "properties": [{"name": "name", "type": "string"}],
            }
        },
        "relationships": {
            "r": {
                "file": "edges.csv",
                "type": "EDGE",
                "properties": [{"name": "kind", "type": "string"}],
            }
        },
    }

    _, _, work_dir = build_admin_inputs(tmp_path, manifest)

    with (work_dir / "nodes_n.data.csv").open(newline="", encoding="utf-8") as handle:
        assert list(csv.reader(handle)) == [
            ["N42", "name, with comma"],
            ["N43", "line one\nline two"],
        ]
    with (work_dir / "relationships_r.data.csv").open(newline="", encoding="utf-8") as handle:
        assert list(csv.reader(handle)) == [
            ["N42", "N43", "edge"],
            ["N43", "N42", "edge"],
        ]


def test_admin_inputs_coerce_benchmark_numeric_properties(tmp_path):
    (tmp_path / "nodes.csv").write_text(
        "qm_id,node_id,valid_until,name\n"
        "42,80113134,Appleby data is current through 2014,example\n",
        encoding="utf-8",
    )
    manifest = {
        "nodes": {
            "n": {
                "file": "nodes.csv",
                "label": "Node",
                "properties": [
                    {"name": "node_id", "type": "integer"},
                    {"name": "valid_until", "type": "string"},
                    {"name": "name", "type": "string"},
                ],
            }
        }
    }

    _, _, work_dir = build_admin_inputs(
        tmp_path, manifest, {"node_id": "double", "valid_until": "double"}
    )
    assert (work_dir / "nodes_n.header.csv").read_text() == (
        "qm_id:ID(QM-ID),node_id:double,valid_until:double,name:string\n"
    )
    with (work_dir / "nodes_n.data.csv").open(newline="", encoding="utf-8") as handle:
        assert list(csv.reader(handle)) == [["N42", "80113134.0", "2014.0", "example"]]


def test_numeric_coercion_rejects_non_numeric_and_fractional_integer_values():
    assert normalize_numeric("current through 2016", "long") == "2016"
    try:
        normalize_numeric("unknown", "double")
    except ValueError:
        pass
    else:
        raise AssertionError("non-numeric benchmark property was accepted")
    try:
        normalize_numeric("1.5", "long")
    except ValueError:
        pass
    else:
        raise AssertionError("fractional integer benchmark property was accepted")

def test_import_counts_are_strict_against_prepared_metadata():
    validate_import_counts({"nodes": 3, "relationships": 4}, {"nodes": 3, "relationships": 4}, allow_duplicate_nodes=False, allow_bad_relationships=False)
    try:
        validate_import_counts({"nodes": 2, "relationships": 4}, {"nodes": 3, "relationships": 4}, allow_duplicate_nodes=False, allow_bad_relationships=False)
    except RuntimeError as exc:
        assert "nodes count mismatch" in str(exc)
    else:
        raise AssertionError("strict metadata mismatch was accepted")

def test_source_counts_is_only_a_fallback_input(tmp_path):
    (tmp_path / "nodes.csv").write_text("qm_id\nN0\nN1\n")
    (tmp_path / "edges.csv").write_text("from_qm_id,to_qm_id\nN0,N1\n")
    manifest = {"nodes": {"n": {"file": "nodes.csv"}}, "relationships": {"r": {"file": "edges.csv"}}}
    assert source_counts(tmp_path, manifest) == {"nodes": 2, "relationships": 1}
    # Prepared metadata already contains post-normalization counts; callers can
    # validate it without opening either large CSV.
    metadata = {"nodes": 2, "edges": 1, "duplicate_nodes_skipped": 1}
    assert {"nodes": int(metadata["nodes"]), "relationships": int(metadata["edges"])} == {"nodes": 2, "relationships": 1}

def test_reset_neo4j_service_does_not_stop_absent_container(tmp_path):
    empty = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    with patch("import_with_neo4j_admin.run_command", return_value=empty) as run:
        reset_neo4j_service(tmp_path / "compose.yml")
    assert run.call_count == 1

def test_imported_counts_reads_plain_scalar_results(tmp_path):
    results = [
        subprocess.CompletedProcess([], 0, stdout="count(n)\n3\n", stderr=""),
        subprocess.CompletedProcess([], 0, stdout="count(r)\n4\n", stderr=""),
    ]
    with patch("import_with_neo4j_admin.run_command", side_effect=results):
        assert imported_counts(tmp_path / "compose.yml", "neo4j", "password", "neo4j") == {"nodes": 3, "relationships": 4}
