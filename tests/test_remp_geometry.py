"""REMP geometry regression tests for the benchmark compiler."""
from pathlib import Path
from fractions import Fraction
from itertools import combinations
import os
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remp.benchmark import _load_query_suite, build_source_remp, compile_benchmark_remp


@pytest.mark.parametrize("target", ("sqlpgq", "cypher", "spanner"))
@pytest.mark.parametrize("shape", (3, 7, 8, 9))
@pytest.mark.parametrize("constraint", ("D13", "D14"))
def test_finite_geometry_compiles_with_exact_pokec_arithmetic(target, shape, constraint):
    source = build_source_remp("pokec", constraint, shape, profile="simple", start_node="N0")
    spec = _load_query_suite().QUERY_SPECS["pokec"]
    translation = compile_benchmark_remp(source, target, spec=spec)
    assert translation.equivalence_class == "exact_unbounded"
    assert translation.numeric_contract == ("exact_int128" if target == "sqlpgq" else "exact_int64")
    assert translation.bounded_max_hops is None
    assert all("?x" not in query and "?a" not in query for query in translation.queries)


def test_unequal_disk_radii_are_not_silently_removed():
    source = build_source_remp("pokec", "D14", 3, profile="simple", radius="5")
    mixed = source.replace("<= 25", "<= 26", 1)
    assert mixed != source
    with pytest.raises(NotImplementedError):
        compile_benchmark_remp(mixed, "sql")


def test_distinct_lexical_radii_survive_binary64_rounding_in_analysis():
    source = build_source_remp("pokec", "D14", 3, profile="simple", radius="5")
    mixed = source.replace("<= 25", "<= 25.00000000000000000001", 1)
    mixed = mixed.replace("<= 25}", "<= 25.0}")
    assert mixed != source
    with pytest.raises(NotImplementedError):
        compile_benchmark_remp(mixed, "sql")


@pytest.mark.parametrize("target,cast", [
    ("sqlpgq", "AS DOUBLE)"),
    ("cypher", "toFloat("),
    ("spanner", "AS FLOAT64)"),
])
def test_non_pokec_geometry_has_explicit_float_operands(target, cast):
    source = build_source_remp("ldbc10", "D14", 3, profile="simple")
    spec = _load_query_suite().QUERY_SPECS["ldbc10"]
    translation = compile_benchmark_remp(source, target, spec=spec)
    assert translation.numeric_contract == "ieee754_float64"
    assert cast in translation.queries[0]


@pytest.mark.parametrize(("constraint", "coords", "expected"), [
    ("D14", [(-4, 0), (4, 0), (0, 9), (0, 9)], []),
    ("D14", [(-4, 0), (4, 0), (0, 7), (0, 7)], [(1,)]),
    ("D14", [(0, 0), (0, 0), (10, 0), (0, 0)], [(1,)]),
    ("D13", [(0, 0), (0, 0), (0, 1), (0, 2)], [(1,)]),
    ("D13", [(0, 0), (0, 0), (0, 1), (1, 0)], []),
])
def test_geometry_sql_fixture(constraint, coords, expected):
    duckdb = pytest.importorskip("duckdb")
    spec = _load_query_suite().QUERY_SPECS["pokec"]
    opts = {"radius": "5"} if constraint == "D14" else {}
    source = build_source_remp("pokec", constraint, 3, profile="simple", start_node="N0", **opts)
    query, = compile_benchmark_remp(source, "sql", spec=spec).queries
    with duckdb.connect() as con:
        con.execute("CREATE TABLE cpq_nodes(id INT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
        con.execute("CREATE TABLE cpq_edges(src INT, dst INT, kind VARCHAR)")
        con.executemany("INSERT INTO cpq_nodes VALUES (?, ?, ?, ?, ?)", [
            (i, f"N{i}", "|people|", x, y) for i, (x, y) in enumerate(coords)
        ])
        con.execute(
            "INSERT INTO cpq_edges VALUES (0, 1, 'Follow'), (1, 2, 'Favorite'), (2, 3, 'FollowAnonymously')"
        )
        assert con.execute(query).fetchall() == expected


def _disk_oracle(points):
    centers = set(points)
    for (a, b), (c, d) in combinations(points, 2):
        centers.add((Fraction(a + c, 2), Fraction(b + d, 2)))
    for (a, b), (c, d), (e, f) in combinations(points, 3):
        denominator = 2 * (a * (d - f) + c * (f - b) + e * (b - d))
        if denominator:
            p, q, r = a*a + b*b, c*c + d*d, e*e + f*f
            centers.add((
                Fraction(p * (d - f) + q * (f - b) + r * (b - d), denominator),
                Fraction(p * (e - c) + q * (a - e) + r * (c - a), denominator),
            ))
    return any(all((x - a)**2 + (y - b)**2 <= 25 for a, b in points) for x, y in centers)


def _line_oracle(points):
    slopes = {
        Fraction(y - b, x - a) if a != x else None
        for (a, b), (x, y) in combinations(points, 2)
    }
    return len(slopes) <= 1


def _q4_oracle(coords, edges, condition):
    states = {(0, frozenset([coords[0]]))}
    seen = set()
    while states:
        node, points = states.pop()
        seen.add((node, points))
        for source, dest, kind in edges:
            if source != node or coords[dest] is None:
                continue
            suffix = points | {coords[dest]}
            if condition(suffix):
                if kind == "Favorite":
                    return True
                if (dest, suffix) not in seen:
                    states.add((dest, suffix))
    return False


@pytest.mark.parametrize(("constraint", "coords", "endpoints", "expected"), [
    ("D14", [(-4, 0), (4, 0), (0, 9)], [(1, 2)], False),
    ("D14", [(-4, 0), (4, 0), (0, 9), (0, 7)], [(1, 2), (1, 3)], True),
    ("D14", [(-4, 0), (4, 0), (5, 0)], [(1, 2)], True),
    ("D14", [(-4, 0), (4, 0), None], [(1, 2)], False),
    ("D13", [(0, 0), (0, 1), (0, 2)], [(1, 2)], True),
    ("D13", [(0, 0), (0, 1), (1, 2)], [(1, 2)], False),
    ("D13", [(0, 0), (0, 0), (1, 2)], [(1, 2)], True),
    ("D13", [(0, 0), (0, 1)], [(0, 1)], True),
])
def test_geometry_sql_unbounded_q4(constraint, coords, endpoints, expected):
    duckdb = pytest.importorskip("duckdb")
    extension = os.environ.get("CPQ_DUCKPGQ_EXTENSION")
    spec = _load_query_suite().QUERY_SPECS["pokec"]
    opts = {"radius": "5"} if constraint == "D14" else {}
    source = build_source_remp("pokec", constraint, 4, profile="simple", start_node="N0", **opts)
    compiled = compile_benchmark_remp(source, "sqlpgq" if extension else "sql", spec=spec)
    edges = [(0, 0, "Follow"), (0, 1, "Follow"), (1, 0, "Follow")]
    edges += [(src, dst, "Favorite") for src, dst in endpoints]
    assert _q4_oracle(coords, edges, _disk_oracle if constraint == "D14" else _line_oracle) == expected
    config = {"allow_unsigned_extensions": "true"} if extension else {}
    with duckdb.connect(config=config) as con:
        con.execute("CREATE TABLE cpq_nodes(id INT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
        con.execute("CREATE TABLE cpq_edges(src INT, dst INT, kind VARCHAR)")
        con.executemany("INSERT INTO cpq_nodes VALUES (?, ?, ?, ?, ?)", [
            (i, f"N{i}", "|people|", *(point or (None, None))) for i, point in enumerate(coords)
        ])
        con.executemany("INSERT INTO cpq_edges VALUES (?, ?, ?)", edges)
        if extension:
            path = extension.replace("'", "''")
            con.execute(f"LOAD '{path}'")
            con.execute(
                "CREATE PROPERTY GRAPH cpq_graph VERTEX TABLES (cpq_nodes) "
                "EDGE TABLES (cpq_edges SOURCE KEY (src) REFERENCES cpq_nodes (id) "
                "DESTINATION KEY (dst) REFERENCES cpq_nodes (id))"
            )
            con.execute(compiled.setup_sql)
        query, = compiled.queries
        assert con.execute(query).fetchall() == ([(1,)] if expected else [])
