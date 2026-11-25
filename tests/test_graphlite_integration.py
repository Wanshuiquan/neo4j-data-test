"""Opt-in real GraphLite integration test.

Run with RUN_GRAPHLITE_INTEGRATION=1 and graphlite-ai-local available.
"""
import csv
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

def test_graphlite_tiny_persistent_stream_and_native_counts(tmp_path):
    if os.environ.get("RUN_GRAPHLITE_INTEGRATION") != "1":
        pytest.skip("set RUN_GRAPHLITE_INTEGRATION=1 to run real GraphLite integration")
    image = os.environ.get("GRAPH_LITE_IMAGE", "graphlite-ai-local")
    probe = subprocess.run(["docker", "image", "inspect", image], capture_output=True, text=True)
    if probe.returncode != 0:
        pytest.skip(f"GraphLite image unavailable: {image}")
    import sys
    sys.path.insert(0, str(ROOT / "src"))
    from engine_adapters import GraphliteAdapter
    from benchmark_millennium_queries import _dataset_config
    from millennium_queries import source_specs

    asset = tmp_path / "import" / "ldbc10"; asset.mkdir(parents=True)
    graph = tmp_path / "graph"; graph.mkdir()
    (asset / "nodes_person.csv").write_text("qm_id,id,uid\nN0,10,100\nN1,11,101\nN2,12,102\n")
    (asset / "edges.csv").write_text("from_qm_id,to_qm_id\nN0,N1\nN1,N2\nN2,N0\n")
    (asset / "manifest.json").write_text(json.dumps({
        "dataset": "ldbc10",
        "nodes": {"p": {"file": "nodes_person.csv", "label": "Person", "properties": [{"name": "id", "type": "integer"}, {"name": "uid", "type": "integer"}]}},
        "relationships": {"r": {"file": "edges.csv", "type": "KNOWS"}},
    }))
    adapter = GraphliteAdapter(import_root=str(tmp_path / "import"), graphlite_path=str(graph),
                               graphlite_image=image, graphlite_batch_size=2)
    dataset = _dataset_config("ldbc10", source_specs()["ldbc10"], 1)
    adapter._ensure_dataset_loaded(dataset, asset_dir=asset, db_dir=graph,
                                   graph_path="/benchmark/ldbc10", asset_name="ldbc10")
    marker = json.loads((graph / ".graphlite_loaded").read_text())
    assert marker["inserted_nodes"] == 3 and marker["inserted_edges"] == 3
    assert marker["node_label_counts"] == {"Person": 3}
    assert marker["edge_type_counts"] == {"KNOWS": 3}
    assert marker["property_counts"] == {"id": 3, "uid": 3}


def test_graphlite_batch_cap_and_two_batches(tmp_path):
    if os.environ.get("RUN_GRAPHLITE_INTEGRATION") != "1":
        pytest.skip("set RUN_GRAPHLITE_INTEGRATION=1 to run real GraphLite integration")
    image = os.environ.get("GRAPH_LITE_IMAGE", "graphlite-ai-local")
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode != 0:
        pytest.skip(f"GraphLite image unavailable: {image}")
    import sys
    sys.path.insert(0, str(ROOT / "src"))
    from engine_adapters import GraphliteAdapter
    from benchmark_millennium_queries import _dataset_config
    from millennium_queries import source_specs
    asset = tmp_path / "import" / "ldbc01"; asset.mkdir(parents=True)
    graph = tmp_path / "graph"; graph.mkdir()
    (asset / "nodes_person.csv").write_text("qm_id\n" + "\n".join(f"N{i}" for i in range(50)) + "\n")
    (asset / "edges.csv").write_text("from_qm_id,to_qm_id\n" + "\n".join(f"N{i},N{(i+1)%50}" for i in range(50)) + "\n")
    (asset / "manifest.json").write_text(json.dumps({"dataset":"ldbc01", "nodes":{"p":{"file":"nodes_person.csv","label":"person"}}, "relationships":{"r":{"file":"edges.csv","type":"KNOWS"}}}))
    capped = GraphliteAdapter(graphlite_path=str(tmp_path / "cap"), graphlite_image=image, graphlite_batch_size=84)
    assert capped._batch_size == 25
    assert GraphliteAdapter(graphlite_path=str(tmp_path / "cap2"), graphlite_image=image, graphlite_batch_size=50)._batch_size == 25
    adapter = GraphliteAdapter(import_root=str(tmp_path / "import"), graphlite_path=str(graph), graphlite_image=image, graphlite_batch_size=25)
    assert adapter._batch_size == 25
    dataset = _dataset_config("ldbc01", source_specs()["ldbc01"], 1)
    adapter._ensure_dataset_loaded(dataset, asset_dir=asset, db_dir=graph, graph_path="/benchmark/ldbc01", asset_name="ldbc01")
    marker = json.loads((graph / ".graphlite_loaded").read_text())
    assert marker["inserted_nodes"] == 50 and marker["inserted_edges"] == 50
