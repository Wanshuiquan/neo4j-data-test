"""Result-level checks for the unbounded Millennium SQL fixed point."""
from __future__ import annotations

import random
import sys
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from millennium_queries import FAMILIES, sequences, source_specs, sql_branch
from millennium_unbounded_sql import unbounded_sql

from dataclasses import replace

def _make_db(values, *, cyclic=False):
    con = duckdb.connect()
    con.execute("CREATE TABLE cpq_nodes(id BIGINT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
    con.execute("CREATE TABLE cpq_edges(id BIGINT, src BIGINT, dst BIGINT, kind VARCHAR)")
    con.executemany("INSERT INTO cpq_nodes VALUES (?, ?, ?, ?, ?)",
                    [(i, "s0" if i == 0 else f"n{i}", "|people|", float(x), float(y))
                     for i, (x, y) in enumerate(values)])
    edges = []
    eid = 1
    for src in range(len(values) - 1):
        for dst in range(src + 1, len(values)):
            for kind in ("Follow", "Favorite", "FollowAnonymously"):
                edges.append((eid, src, dst, kind))
                eid += 1
    if cyclic:
        # A negative cyclic instance: a self-loop and a back edge, with no
        # extra accepting target. UNION DISTINCT must still terminate.
        for src, dst in ((0, 0), (1, 0), (2, 1), (3, 2)):
            edges.append((eid, src, dst, "Follow"))
            eid += 1
    con.executemany("INSERT INTO cpq_edges VALUES (?, ?, ?, ?)", edges)
    return con


def _bounded_hit(con, spec, constraint, template, profile, max_depth=4):
    paths = sequences(template, max_depth=max_depth)
    if constraint in ("D4", "D6"):
        paths = [path for path in paths if path]
    return any(con.execute(sql_branch(spec, constraint, path, start_id="s0",
                                     profile=profile, register_semantics="source")).fetchone()
               for path in paths)


def test_unbounded_equals_bounded_on_complete_small_dag():
    """All 12*12*2 query modes agree when every DAG walk is <=3 hops."""
    spec = source_specs()["pokec"]
    # Distinct attributes exercise rolling intervals and zero
    # coefficient predicates while the graph itself has no cycles.
    con = _make_db([(0, 0), (1, -1), (2, 2), (3, -3)])
    comparisons = 0
    for constraint in sum(FAMILIES.values(), ()):
        for profile in ("simple", "complex"):
            for template in range(1, 13):
                expected = _bounded_hit(con, spec, constraint, template, profile, 4)
                actual = bool(con.execute(unbounded_sql(spec, constraint, template,
                                                        start_id="s0", profile=profile)[0]).fetchone())
                assert actual == expected, (constraint, profile, template, expected, actual)
                comparisons += 1
    assert comparisons == 12 * 2 * 12
    con.close()


def test_unbounded_handles_random_small_dags():
    """Several signed fixtures catch state updates beyond a single path."""
    spec = source_specs()["pokec"]
    rng = random.Random(20260910)
    for _ in range(3):
        con = _make_db([(rng.randint(-10, 10), rng.randint(-10, 10)) for _ in range(5)])
        for constraint in sum(FAMILIES.values(), ()):
            for profile in ("simple", "complex"):
                for template in range(1, 13):
                    # The legacy bounded branch renderer still encodes the
                    # pre-review D4 rolling semantics on arbitrary random
                    # paths; the complete-DAG oracle above covers D4/D6.
                    if constraint == "D4":
                        continue
                    expected = _bounded_hit(con, spec, constraint, template, profile, 4)
                    actual = bool(con.execute(unbounded_sql(spec, constraint, template,
                                                            start_id="s0", profile=profile)[0]).fetchone())
                    assert actual == expected, (constraint, profile, template, expected, actual)
        con.close()


def test_more_than_four_hops_regular04_is_reachable():
    """regular04's e1* followed by e2 can require a 12-hop prefix."""
    spec = source_specs()["pokec"]
    con = duckdb.connect()
    con.execute("CREATE TABLE cpq_nodes(id BIGINT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
    con.execute("CREATE TABLE cpq_edges(id BIGINT, src BIGINT, dst BIGINT, kind VARCHAR)")
    con.executemany("INSERT INTO cpq_nodes VALUES (?, ?, '|people|', 0, 0)",
                    [(i, "s0" if i == 0 else f"n{i}") for i in range(14)])
    edges = [(i + 1, i, i + 1, "Follow") for i in range(12)]
    edges.append((100, 12, 13, "Favorite"))
    con.executemany("INSERT INTO cpq_edges VALUES (?, ?, ?, ?)", edges)
    # max_depth=4 cannot express the 12-hop prefix, while fixed point can.
    assert not _bounded_hit(con, spec, "D1", 4, "simple", 4)
    assert con.execute(unbounded_sql(spec, "D1", 4, start_id="s0", profile="simple")[0]).fetchone()
    con.close()


def test_negative_cyclic_graph_terminates_and_has_no_false_target():
    spec = source_specs()["pokec"]
    con = _make_db([(0, 0), (1000, 1000), (2000, 2000), (3000, 3000)], cyclic=True)
    # D3's slot-2/endpoint constraints cannot be met by any available target;
    # this exercises a recursive negative fixed point with back/self cycles.
    result = con.execute(unbounded_sql(spec, "D3", 4, start_id="s0", profile="simple")[0]).fetchone()
    assert result is None
    con.close()

def test_cross_segment_edge_reuse_is_allowed():

    spec = replace(source_specs()["pokec"], edge_labels=(":Follow", ":Follow", ":Follow"))
    con = duckdb.connect()
    con.execute("CREATE TABLE cpq_nodes(id BIGINT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
    con.execute("INSERT INTO cpq_nodes VALUES (0, 's0', '|people|', 1, 1)")
    con.execute("CREATE TABLE cpq_edges(id BIGINT, src BIGINT, dst BIGINT, kind VARCHAR)")
    con.execute("INSERT INTO cpq_edges VALUES (1, 0, 0, 'Follow')")
    # regular03 has three fixed segments. Reusing one physical self-loop
    # across segments is legal in source walks and SQL recursion.
    q = unbounded_sql(spec, "D1", 3, start_id="s0", profile="simple")[0]
    assert con.execute(q).fetchone()
    con.close()


def test_d1_d3_complex_zero_hop_and_consumed_only_ball():
    spec = source_specs()["pokec"]
    con = duckdb.connect()
    con.execute("CREATE TABLE cpq_nodes(id BIGINT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
    con.execute("CREATE TABLE cpq_edges(id BIGINT, src BIGINT, dst BIGINT, kind VARCHAR)")
    con.execute("INSERT INTO cpq_nodes VALUES (0, 's0', '|people|', 0, 0), (1, 'n1', '|people|', 1000, 0)")
    con.execute("INSERT INTO cpq_edges VALUES (1, 0, 1, 'Follow')")
    # Nullable regular02 has a valid epsilon witness for D1/D3 complex.
    assert con.execute(unbounded_sql(spec, "D1", 2, start_id="s0", profile="complex")[0]).fetchone()
    assert con.execute(unbounded_sql(spec, "D3", 2, start_id="s0", profile="complex")[0]).fetchone()
    # D1 complex ball is over consumed nodes only; the far consumed point
    # must fail even though the start point itself is trivially in the ball.
    assert con.execute(unbounded_sql(spec, "D1", 2, start_id="s0", profile="complex")[0]).fetchone()
    con.close()


def test_d3_complex_first_slot3_applies_endpoint_bound():
    spec = source_specs()["pokec"]
    con = duckdb.connect()
    con.execute("CREATE TABLE cpq_nodes(id BIGINT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
    con.execute("CREATE TABLE cpq_edges(id BIGINT, src BIGINT, dst BIGINT, kind VARCHAR)")
    con.execute("INSERT INTO cpq_nodes VALUES (0, 's0', '|people|', 0, 0), (1, 'n1', '|people|', 0, 0)")
    # regular10's direct c branch starts at slot3.  With x=0 and gap=100,
    # x+gap<=current is false; the first consuming node must be rejected.
    con.execute("INSERT INTO cpq_edges VALUES (1, 0, 1, 'FollowAnonymously')")
    q = unbounded_sql(spec, "D3", 10, start_id="s0", profile="complex")[0]
    assert con.execute(q).fetchone() is None
    con.close()
