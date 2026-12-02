import pytest
from compare import compare_results


def result(rows, columns=None):
    return {"columns": columns or ["x"], "rows": rows}


def test_full_bag_not_endpoint_existence():
    assert not compare_results(result([["P1"], ["P2"]]), result([["P1"]]))["equal"]
    assert not compare_results(result([["P1"], ["P1"]]), result([["P1"]]))["equal"]
    assert compare_results(result([["P1"], ["P2"]]), result([["P2"], ["P1"]]))["equal"]
    assert not compare_results(result([["P1"], ["P2"]]), result([["P2"], ["P1"]]), ordered=True)["equal"]


def test_numeric_format_only_no_witness_tolerance():
    assert compare_results(result([["56"]]), result([[56.0]]))["equal"]
    assert not compare_results(result([["56"]]), result([[57]]))["equal"]
    assert not compare_results(result([["56"]]), result([[56.00001]]))["equal"]
    assert not compare_results(result([["null"]]), result([[None]]))["equal"]
    assert not compare_results(result([[""]]), result([[None]]))["equal"]


def test_paths_keep_direction_and_all_steps():
    path = {"type": "path", "nodes": ["P3", "P1"],
            "edges": [{"label": "friend", "direction": "in"}]}
    assert compare_results(result([["[(P3)<-[:friend]-(P1)]"]]), result([[path]]))["equal"]
    path["edges"][0]["direction"] = "out"
    assert not compare_results(result([["[(P3)<-[:friend]-(P1)]"]]), result([[path]]))["equal"]


def test_columns_and_width_are_checked():
    assert not compare_results(result([[1]], ["p"]), result([[1]], ["q"]))["equal"]
    with pytest.raises(ValueError):
        compare_results(result([[1, 2]]), result([[1]]))
