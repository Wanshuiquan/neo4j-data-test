"""DuckDB execution tests for the manually derived proposal predicates."""
from pathlib import Path
import os
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remp.benchmark import _load_query_suite, build_source_remp, compile_benchmark_remp


@pytest.mark.parametrize(
    ("constraint", "coords", "expected"),
    [
        ("D7", [(-4, 0), (4, 0), (0, 7), (0, 7)], True),
        ("D7", [(-4, 0), (4, 0), (0, 9), (0, 9)], False),
        ("D8", [(0, 0), (1, 1), (2, 0), (2, 0)], True),
        ("D8", [(0, 0), (1, 2), (2, 0), (2, 0)], False),
        ("D8", [(1, 1), (1, 2), (2, 2), (2, 2)], True),
        ("D8", [(1, 0), (1, 2), (2, 2), (2, 2)], False),
        ("D9", [(-1, -2), (1, 3), (0, 0), (2, 5)], True),
        ("D9", [(-1, -2), (1, 3), (0, 0), (2, 6)], False),
        ("D9", [(0, 0), (-1, -2), (1, 3), (2, 5)], True),
        ("D9", [(-1, -2), (1, 3), (0, 1), (2, 5)], False),
        ("D9", [(0, 1), (-1, -2), (1, 3), (2, 5)], False),
        ("D9", [(0, 0), (0, 0), (0, 0), (0, 0)], True),
    ],
)
def test_proposal_pokec_sql_closed_and_finite(constraint, coords, expected):
    duckdb = pytest.importorskip("duckdb")
    spec = _load_query_suite().QUERY_SPECS["pokec"]
    ext = os.environ.get("CPQ_DUCKPGQ_EXTENSION")
    config = {"allow_unsigned_extensions": "true"} if ext else {}
    with duckdb.connect(":memory:", config=config) as con:
        con.execute("CREATE TABLE cpq_nodes(id INT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
        con.execute("CREATE TABLE cpq_edges(src INT, dst INT, kind VARCHAR)")
        con.executemany("INSERT INTO cpq_nodes VALUES (?, ?, ?, ?, ?)", [
            (i, f"N{i}", "|people|", x, y) for i, (x, y) in enumerate(coords)
        ])
        # Q3 is finite. For Q4, the loops can repeat without changing
        # the geometric state, and only the Favorite edge 2 → 3 can accept.
        con.executemany("INSERT INTO cpq_edges VALUES (?, ?, ?)", [
            (0, 1, "Follow"), (1, 2, "Favorite"), (2, 3, "FollowAnonymously"),
            (0, 0, "Follow"), (1, 1, "Follow"), (1, 0, "Follow"), (1, 2, "Follow"),
            (2, 3, "Favorite"), (2, 2, "Follow"),
        ])
        if ext:
            path = ext.replace("'", "''")
            con.execute(f"LOAD '{path}'")
            con.execute(
                "CREATE PROPERTY GRAPH cpq_graph VERTEX TABLES (cpq_nodes) "
                "EDGE TABLES (cpq_edges SOURCE KEY (src) REFERENCES cpq_nodes (id) "
                "DESTINATION KEY (dst) REFERENCES cpq_nodes (id))"
            )
        for shape in (3, 4):
            # Q4 targets the vertex reached by its final Favorite edge.
            source = build_source_remp(
                spec, constraint, shape, profile="simple", nra_proposal=True,
                center_radius="5", trend_epsilon="0.5",
            )
            if shape == 4:
                source = source.replace("=> (?to)", "=> (N3)")
            compiled = compile_benchmark_remp(source, "sqlpgq" if ext else "sql", spec=spec)
            assert compiled.numeric_contract == "exact_int128"
            if compiled.setup_sql:
                con.execute(compiled.setup_sql)
            assert con.execute(compiled.queries[0]).fetchall() == ([(1,)] if expected else [])
            if shape == 3:
                # N0's answer must match the single-start query irrespective
                # of the other starts, including a missing origin.
                con.execute(
                    "CREATE TEMP TABLE cpq_verification_starts AS "
                    "SELECT * FROM (VALUES ('N0'), ('N1'), ('N5')) AS roots(start_id)"
                )
                variable = source.replace("MATCH (N0)", "MATCH (?s)")
                batched = compile_benchmark_remp(
                    variable, compiled.target, spec=spec, batch_starts=True,
                )
                one = compile_benchmark_remp(variable, compiled.target, spec=spec).queries[0]
                found = {row[0] for row in con.execute(batched.queries[0]).fetchall()}
                assert ("N0" in found) == expected
                assert found == {i for i in ("N0", "N1", "N5") if con.execute(one, [i]).fetchone()}


@pytest.mark.parametrize(("point", "expected"), [((0, 2), False), ((0, 1), True), ((-1, 3), True)])
@pytest.mark.parametrize("profile", ["simple", "complex"])
def test_ratio_zero_hop_checks_initial_point(point, expected, profile):
    duckdb = pytest.importorskip("duckdb")
    spec = _load_query_suite().QUERY_SPECS["pokec"]
    with duckdb.connect(":memory:") as con:
        con.execute("CREATE TABLE cpq_nodes(id INT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
        con.execute("CREATE TABLE cpq_edges(src INT, dst INT, kind VARCHAR)")
        con.execute("INSERT INTO cpq_nodes VALUES (0, 'N0', '|people|', ?, ?)", point)
        source = build_source_remp(
            spec, "D9", 2, profile=profile, nra_proposal=True, trend_epsilon="1",
        )
        query = compile_benchmark_remp(source, "sql", spec=spec).queries[0]
        assert con.execute(query).fetchall() == ([(1,)] if expected else [])


@pytest.mark.parametrize("profile", ["simple", "complex"])
def test_batch_verification_respects_origins_and_terminates_on_cycles(profile):
    duckdb = pytest.importorskip("duckdb")
    spec = _load_query_suite().QUERY_SPECS["pokec"]
    with duckdb.connect(":memory:") as con:
        con.execute("CREATE TABLE cpq_nodes(id INT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
        con.execute("CREATE TABLE cpq_edges(src INT, dst INT, kind VARCHAR)")
        con.execute(
            "INSERT INTO cpq_nodes VALUES (0,'N0','|people|',0,0), (1,'N1','|people|',1,20), "
            "(2,'N2','|people|',2,40), (3,'N3','|people|',2,55)"
        )
        con.execute(
            "INSERT INTO cpq_edges VALUES (0,0,'Follow'), (0,1,'Follow'), "
            "(1,1,'Follow'), (1,2,'Favorite'), (2,2,'Follow'), (2,3,'Favorite')"
        )
        starts = ["N0", "N1", "N2", "N3", "absent"]
        con.execute("CREATE TEMP TABLE cpq_verification_starts(start_id VARCHAR NOT NULL)")
        con.executemany("INSERT INTO cpq_verification_starts VALUES (?)", [(i,) for i in starts])
        for constraint in ("D7","D8","D9"):
            source = build_source_remp(
                spec, constraint, 4, profile=profile, start_node="?s", nra_proposal=True,
                center_radius="25", trend_epsilon="0.5",
            )
            bench = compile_benchmark_remp(source, "sql", spec=spec).queries[0]
            answers = {i for i in starts if con.execute(bench, [i] * bench.count("?")).fetchone()}
            bulk = compile_benchmark_remp(source, "sql", spec=spec, batch_starts=True).queries[0]
            assert {row[0] for row in con.execute(bulk).fetchall()} == answers


@pytest.mark.parametrize("batch", (False, True))
@pytest.mark.parametrize("shape,expected", [(2, [0, 1, 2]), (6, [1, 2])])
def test_accepting_prefix_still_reaches_later_endpoints(batch, shape, expected):
    """Expose the actual CTE relation before Boolean projection on a two-edge chain."""
    duckdb = pytest.importorskip("duckdb")
    spec = _load_query_suite().QUERY_SPECS["pokec"]
    source = build_source_remp(spec, "D7", shape, profile="simple", start_node="?s",
                               nra_proposal=True, center_radius="25")
    sql, = compile_benchmark_remp(source, "sql", spec=spec, batch_starts=batch).queries
    cte, projection = sql.rsplit("\nSELECT ", 1)
    accept = projection.split("state IN ", 1)[1].splitlines()[0]
    with duckdb.connect(":memory:") as con:
        con.execute("CREATE TABLE cpq_nodes AS SELECT i AS id, 'N' || i AS qm_id, "
                    "'|people|' AS labels, i AS x, i AS y FROM range(3) t(i)")
        con.execute("CREATE TABLE cpq_edges AS SELECT * FROM (VALUES "
                    "(0,1,'Follow'),(1,2,'Follow')) t(src,dst,kind)")
        con.execute("CREATE TEMP TABLE cpq_verification_starts AS SELECT 'N0' AS start_id")
        rows = con.execute(f"{cte} SELECT DISTINCT node_id FROM walk WHERE state IN {accept} ORDER BY 1",
                           [] if batch else ["N0"]).fetchall()
        assert [node for node, in rows] == expected
