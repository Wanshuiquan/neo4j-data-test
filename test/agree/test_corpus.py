from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).parent))
from source_parser import discover_data_tests, discover_queries, parse_mql, parse_qm
from corpus import discover_pairs


ROOT = Path(__file__).parents[3] / "MillenniumDB" / "tests" / "mql"


def test_all_data_test_fixtures_are_discovered():
    graphs = discover_data_tests(ROOT)
    queries = discover_queries(ROOT)
    # These are generated from the repository tree, rather than a case list;
    # the count catches accidental fixture omissions while the glob remains
    # future-proof when MillenniumDB adds another data_test family.
    assert len(graphs) == 9
    assert len(queries) == 82
    assert {g.name for g in graphs} == {
        "data_test", "data_test_int", "data_test_lia", "data_test_lia_heavy",
        "data_test_lia_light", "data_test_lra", "data_test_lra_heavy",
        "data_test_lra_light", "data_test_naive",
    }


def test_qm_retains_literal_vertices_and_attribute_edges():
    graph = next(g for g in discover_data_tests(ROOT) if g.name == "data_test_lia")
    assert "P1" in graph.vertices and "100" in graph.vertices
    assert graph.vertices["P1"].attrs["name"] == "Juan"
    assert any(e.src == "P1" and e.dst == "100" and e.label == "savings" for e in graph.edges)


def test_parser_preserves_unbounded_and_inverse_path_operators():
    q = parse_mql(ROOT / "test_suites/data_test_lia/queries/case3.mql")
    assert any(a.repeat == "+" for a in q.path_ast)
    q = parse_mql(ROOT / "test_suites/data_test_lia/queries/case6.mql")
    assert any(a.inverse for a in q.path_ast)


def test_parser_keeps_return_and_limit_without_expected_csv():
    q = parse_mql(ROOT / "test_suites/data_test_naive/queries/case4.mql")
    assert q.returns == ("p",)
    assert q.limit == 1
    assert not hasattr(q, "expected")


def test_manifest_pairs_each_graph_with_each_query():
    pairs = discover_pairs(ROOT)
    assert len(pairs) == 106
    assert sum(p.graph_role == "extra_graph" for p in pairs) == 24
    assert len({(p.graph_id, p.query_id) for p in pairs}) == len(pairs)


def test_parse_text_and_recursive_inverse_group():
    from source_parser import parse_text
    q = parse_text('MATCH (P1) =[DATA_TEST INT MID ^((:friend {true})/(person {true}))]=> (P2) RETURN ?x')
    assert q.path_ast[0].inverse
    assert q.path_ast[0].children and q.path_ast[0].children[0].kind == "group"


def test_unknown_query_syntax_is_rejected():
    from source_parser import parse_text
    try:
        parse_text('MATCH (P1) =[DATA_TEST INT MID ???]=> (P2) RETURN ?x')
    except ValueError:
        return
    raise AssertionError("unknown path syntax was accepted")


def test_manifest_keeps_unknown_source_query_verbatim():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d) / "test_suites" / "data_test_future"
        (root / "queries").mkdir(parents=True)
        (root / "nested").mkdir()
        (root / "nested" / "future.unknown.qm").write_text("future graph syntax\n", encoding="utf-8")
        source = "MATCH ??? future syntax\n"
        (root / "queries" / "unknown.mql").write_text(source, encoding="utf-8")
        from corpus import discover_pairs
        pairs = discover_pairs(Path(d))
        assert len(pairs) == 1
        assert pairs[0].query.text == source
        assert pairs[0].graph.path.name == "future.unknown.qm"
        assert pairs[0].graph.source_sha256


def test_qm_repeated_vertex_declarations_merge():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "x.qm"
        p.write_text("P :person name:\"A\"\nP :extra age:2\n", encoding="utf-8")
        v = parse_qm(p).vertices["P"]
        assert set(v.labels) == {"person", "extra"}
        assert v.attrs == {"name": "A", "age": 2}
