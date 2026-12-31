"""Regression checks for the proposal's Neo4j and Spanner translations."""
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remp.benchmark import _load_query_suite, build_source_remp, compile_benchmark_remp


def _compile(target, constraint, shape, profile, *, endpoint=None, spanner_max_hops=100):
    spec = _load_query_suite().QUERY_SPECS["pokec"]
    source = build_source_remp(
        spec,
        constraint,
        shape,
        profile=profile,
        nra_proposal=True,
        center_radius="25",
        trend_epsilon="25",
    )
    if endpoint is not None:
        source = source.replace("=> (?to)", f"=> ({endpoint})")
    return compile_benchmark_remp(source, target, spec=spec, spanner_max_hops=spanner_max_hops)


@pytest.mark.parametrize("target", ("cypher", "spanner"))
@pytest.mark.parametrize("shape", range(1, 13))
@pytest.mark.parametrize("constraint", ("D7", "D8", "D9"))
@pytest.mark.parametrize("profile", ("simple", "complex"))
def test_pokec_graph_proposal_compiles(target, shape, constraint, profile):
    translation = _compile(target, constraint, shape, profile)
    if shape in (3, 7, 8, 9):
        assert translation.equivalence_class == "exact_unbounded"
        assert translation.bounded_max_hops is None
    elif target == "cypher":
        assert translation.equivalence_class == "conditional_unbounded"
        assert translation.bounded_max_hops is None
    else:
        assert translation.equivalence_class == "bounded_approximation"
        assert translation.bounded_max_hops == 100
    assert translation.numeric_contract == "exact_int64"
    query, = translation.queries
    assert query.count("LIMIT 1") == 1
    if target == "spanner":
        counts = (2, 2, 1, 2, 2, 1, 8, 1, 4, 3, 4, 2)
        assert query.count("MATCH ANY ") == counts[shape - 1]
        assert query.count("UNION ALL") == counts[shape - 1] - 1
        assert query.count("{1,100}") == (2 if shape == 11 else int(shape not in (3, 7, 8, 9)))
        if counts[shape - 1] > 1:
            assert query.endswith("NEXT\nRETURN 1 AS hit\nLIMIT 1")
    else:
        counts = (1, 1, 1, 1, 1, 1, 8, 2, 4, 2, 1, 1)
        assert query.count("UNION ALL") == counts[shape - 1] - 1
        if shape in (1, 10, 11, 12):
            assert "*0.." in query
        if shape in (2, 4, 5, 6):
            assert ("{1,}" if shape == 6 else "{0,}") in query
    assert query.endswith("RETURN 1 AS hit\nLIMIT 1")
    assert "IS NOT NULL" in query
    assert all(param not in query for param in ("?x", "?y", "?u", "?v"))


@pytest.mark.parametrize("shape", (2, 7))
def test_ratio_spanner_checks_the_singleton_start_branch(shape):
    query, = _compile("spanner", "D9", shape, "simple").queries
    query = query.split("UNION ALL", 1)[0]
    assert query.startswith("GRAPH cpq_graph\nMATCH ANY (s WHERE")
    assert "s.x IS NOT NULL AND s.y IS NOT NULL" in query
    assert "CAST(s.x AS INT64)) <> 0 OR" in query
    assert "ABS(CAST(s.y AS INT64))" in query


def test_spanner_geometry_checks_every_segment_before_any_path_selection():
    query = next(q for q in _compile("spanner", "D8", 12, "complex", endpoint="N1").queries
                 if "{1,100}" in q)
    assert any("ARRAY_CONCAT(" in line and line.startswith("MATCH ANY (") for line in query.splitlines())
    assert query.count("ARRAY_CONCAT(") == 1
    assert "STRUCT(CAST(s.x AS INT64) AS x, CAST(s.y AS INT64) AS y)" in query
    assert "STRUCT(CAST(m1.x AS INT64) AS x, CAST(m1.y AS INT64) AS y)" in query
    assert "STRUCT(CAST(m2.x AS INT64) AS x, CAST(m2.y AS INT64) AS y)" in query
    assert "ARRAY_TRANSFORM(v2," in query
    assert "geom.points[SAFE_OFFSET(gk)]" in query


@pytest.mark.parametrize("constraint", ("D7", "D8"))
def test_spanner_repeated_coordinates_compact_only_global_triples(constraint):
    query = _compile("spanner", constraint, 4, "complex").queries[-1]
    assert "ARRAY(SELECT DISTINCT AS STRUCT pt.x AS x, pt.y AS y FROM UNNEST(ARRAY_CONCAT(" in query
    assert "ARRAY_LAST(v0).x" in query
    assert "ARRAY_FILTER(v0," in query
    assert "{1,100}" in query


def test_spanner_quantified_hop_pushes_local_necessary_checks():
    query = next(q for q in _compile("spanner", "D9", 4, "complex").queries
                 if "{1,100}" in q)
    repeat_body = query.split("((u0)", 1)[1].split("{1,100}", 1)[0]
    assert "[e0 WHERE e0.kind = 'follow']" in repeat_body
    assert "v0.x IS NOT NULL AND v0.y IS NOT NULL" in repeat_body
    assert "CAST(v0.x AS INT64)) <> 0 OR" in repeat_body
    assert "CAST(u0.x AS INT64)) * (CAST(v0.y AS INT64))" in repeat_body
    assert "geom.points[SAFE_OFFSET(gj)]" in query


def test_spanner_q4_preserves_full_range_and_mandatory_suffix():
    query, = _compile("spanner", "D8", 4, "simple", spanner_max_hops=5).queries
    zero, positive = query.split("UNION ALL")
    assert "'follow'" not in zero and "'favorite'" in zero
    assert "'follow'" in positive and "'favorite'" in positive
    assert "{1,5}" in positive and positive.count("{") == 1


@pytest.mark.parametrize("constraint", ("D7", "D8", "D9"))
def test_spanner_initial_repeat_binds_start_coordinates_once(constraint):
    query = next(q for q in _compile("spanner", constraint, 4, "complex").queries
                 if "{1,100}" in q)
    repeat_body = query.split("((u0)", 1)[1].split("{1,100}", 1)[0]
    assert repeat_body.count("FROM cpq_nodes WHERE qm_id = 'N0'") == 2
    assert "(SELECT x FROM cpq_nodes WHERE qm_id = 'N0') AS x" in repeat_body
    assert "(SELECT y FROM cpq_nodes WHERE qm_id = 'N0') AS y" in repeat_body
    assert "v0.x >= geom_start.x" in repeat_body
    assert "v0.x - geom_start.x" in repeat_body
    assert ("v0.y >= geom_start.y" in repeat_body) == (constraint != "D9")
    assert "CAST(geom_start.x AS INT64)" in repeat_body
    assert "CAST(geom_start.y AS INT64)" in repeat_body
    assert "geom.points[SAFE_OFFSET(gj)]" in query


def test_cypher_ratio_checks_repeated_segment_and_start_without_losing_register():
    query, = _compile("cypher", "D9", 4, "complex").queries
    assert "Follow" in query and "Favorite" in query
    repeated = next(line for line in query.splitlines() if line.startswith("MATCH p0="))
    assert "(geom_to:`people`) WHERE" in repeated
    assert "geom_to.`AGE` IS NOT NULL" in repeated
    assert "geom_to.`AGE` >= n0.`AGE`" in repeated
    assert "geom_to.`AGE` - n0.`AGE`" in repeated
    assert "geom_to.`completion_percentage` >= n0.`completion_percentage`" not in repeated
    assert "{0,}" in repeated
    assert "nodes(p0)[1..] AS seg0, nodes(p1)[1..] AS seg1" in query
    assert "CASE WHEN size(seg0) > 0 THEN (last(seg0).`AGE`) ELSE (n0.`AGE`) END" in query
    assert "toInteger(n0.`AGE`), toInteger(n0.`completion_percentage`)" in query
    assert "all(gi IN range(0, size(points) - 1)" in query
    assert "points[gi][0]) <> 0 OR" in query
    assert query.index("n0.`AGE` IS NOT NULL") < query.index("MATCH p0")


@pytest.mark.parametrize("target", ("cypher", "spanner"))
@pytest.mark.parametrize("endpoint", (None, "N1"))
def test_geometry_preserves_final_repetition(target, endpoint):
    query, = _compile(target, "D7", 12, "complex", endpoint=endpoint).queries
    if target == "spanner":
        assert "{1,100}" in query and "ARRAY_TRANSFORM(v2," in query
        assert "geom.points[SAFE_OFFSET(gk)]" in query
    else:
        assert "*0.." in query and "node IN seg2" in query
        assert "points[gk]" in query
    assert (".qm_id = 'N1'" in query) == (endpoint is not None)


@pytest.mark.parametrize("constraint", ("D7", "D8", "D9"))
def test_spanner_plus_checks_all_positions_inside_match_any(constraint):
    query, = _compile("spanner", constraint, 6, "simple").queries
    graph, match, projection, limit = query.splitlines()
    assert graph == "GRAPH cpq_graph" and match.startswith("MATCH ANY (")
    assert "e0.kind = 'follow'" in match and "{1,100}" in match
    assert "STRUCT(CAST(s.x AS INT64) AS x, CAST(s.y AS INT64) AS y)" in match
    assert "ARRAY_TRANSFORM(v0," in match
    assert "geom.points[SAFE_OFFSET(gj)]" in match
    assert ("geom.points[SAFE_OFFSET(gk)]" in match) == (constraint != "D9")
    assert projection == "RETURN 1 AS hit" and limit == "LIMIT 1"


@pytest.mark.parametrize("profile", ("simple", "complex"))
def test_spanner_disk_optional_steps_share_distances(profile):
    # Expanding every occurrence used to exceed Omni's 1000-function limit.
    query, = _compile("spanner", "D7", 7, profile).queries
    alternatives = query.split("\nUNION ALL\n")
    assert len(alternatives) == 8
    longest, = [b for b in alternatives if "e2.kind" in b]
    for i, j in ((0, 1), (0, 2), (0, 3), (1, 2), (1, 3), (2, 3)):
        assert longest.count(f" AS d{i}_{j}") == 1
        assert f"(tri.d{i}_{j}) * 1 <= 2500 * (1)" in longest
    for triple in ("0_1_2", "0_1_3", "0_2_3", "1_2_3"):
        assert longest.count(f" AS area{triple}") == 1
        assert f"tri.area{triple} * tri.area{triple}" in longest
