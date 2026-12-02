"""Comprehensive unit and live DuckDB 1.4.4 + DuckPGQ integration tests for REMP SQL/PGQ.

Covers:
  1. SQL/PGQ compiler invariants (`GRAPH_TABLE` materialization in `setup_sql`, never
     nested inside `WITH RECURSIVE`, fail-loudly on missing DuckPGQ extension, protocol safety).
  2. All 106/106 live `test/agree` cases executed verbatim via `sqlpgq_executor.py` on
     DuckDB 1.4.4 + DuckPGQ and compared with `test/agree/compare.py::compare_results`
     against live fixed MillenniumDB baseline AND independent `remp.oracle`.
  3. End-to-end subprocess protocol verification via `test/agree/adapters.py::execute`.
  4. Synthetic adversarial edge cases against `remp.oracle`:
     zero-hop, 0-edge graphs, self-loops & repeated edges (WALK), positive & negative cycles,
     reversed comparisons (`age <= ?p`, `1 <= ?x`), INT vs REAL strict intervals,
     unbounded equality-on-end parameters, coupled linear parameters, disjunctive parameter
     guards, missing/NULL attributes (`0 * missing == 0`), type mismatches, negative numbers,
     modulo/division by zero, simultaneous register swaps & rolling updates, post-update
     guards, unset register reads, inverse steps in loops, edge attributes, multi-labels,
     literal-attribute edges, and LIMIT.
  5. Legacy C3, C4, C5, C6 regressions on `millennium_queries.py` and
     `millennium_unbounded_sql.py` (including live DuckPGQ `dialect="sqlpgq"` checks).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

import duckdb
import pytest

EVAL_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = EVAL_ROOT.parent
MILLENNIUM_ROOT = REPO_ROOT / "MillenniumDB"
AGREE_DIR = EVAL_ROOT / "test" / "agree"

for _p in (str(EVAL_ROOT / "src"), str(AGREE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import adapters as agree_adapters
from compare import compare_results
from corpus import discover_pairs
from millennium_queries import PROPERTY_GRAPH_DDL, Step, source_specs, sql_branch
from millennium_unbounded_sql import unbounded_sql
from remp.executors.sqlpgq_executor import (
    DEFAULT_DUCKPGQ_EXTENSION,
    SqlPgqExecutorError,
    execute_sqlpgq,
    resolve_duckpgq_extension,
    run_protocol_request,
)
from remp.oracle import evaluate_remp
from remp.qm_graph import parse_qm_file, parse_qm_text
from remp.sqlpgq import SqlPgqTranslation, compile_sqlpgq

_requires_duckpgq_144 = pytest.mark.skipif(
    duckdb.__version__ != "1.4.4",
    reason=(
        f"Live DuckPGQ extension requires DuckDB 1.4.4 (current environment has "
        f"DuckDB {duckdb.__version__}); run under .venv-duckpgq144/bin/python"
    ),
)


def _find_fixed_mdb_baseline() -> Path | None:
    """Locate a completed fixed-MDB baseline directory in /tmp if available."""
    candidates = sorted(
        Path("/tmp").glob("agree-baseline-fixed-*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for cand in candidates:
        rep = cand / "report.json"
        if rep.is_file():
            data = json.loads(rep.read_text(encoding="utf-8"))
            sources = data.get("sources", [])
            if (
                len(sources) == 106
                and all(s.get("status") == "ok" for s in sources)
                and data.get("fixture_disagreements", 0) == 0
            ):
                return cand
    return None


def _run_and_check_against_oracle(qm_text: str, query_text: str) -> tuple[SqlPgqTranslation, dict]:
    graph = parse_qm_text(qm_text, name="synthetic")
    expected = evaluate_remp(graph, query_text).to_agree_dict()
    tr = compile_sqlpgq(query_text)
    assert "GRAPH_TABLE" in tr.setup_sql
    assert "GRAPH_TABLE" not in tr.query
    got = execute_sqlpgq(graph, tr.query, setup_sql=tr.setup_sql, params=tr.params)
    assert got["target"] == "sqlpgq"
    assert "DuckPGQ" in got["engine"]
    cmp = compare_results(expected, got)
    assert cmp["equal"], f"Oracle vs SQL/PGQ mismatch:\nexpected={expected}\ngot={got}\ncmp={cmp}\nsql=\n{tr.query}"
    return tr, got


# ---------------------------------------------------------------------------
# 1. Compiler & Executor Protocol Invariants
# ---------------------------------------------------------------------------

def test_compiler_pure_ast_invariants_all_82_queries():
    """Pure compiler invariants run under any Python/DuckDB version."""
    pairs = discover_pairs(MILLENNIUM_ROOT)
    seen_queries = {p.query.path: p.query.text for p in pairs}
    assert len(seen_queries) == 82
    for qpath, qtext in seen_queries.items():
        tr = compile_sqlpgq(qtext)
        assert "GRAPH_TABLE" in tr.setup_sql, qpath
        assert "GRAPH_TABLE" not in tr.query, qpath
        if "DATA_TEST REAL" in qtext:
            assert tr.equivalence_class == "exact_unbounded_float64", qpath
            assert tr.numeric_contract == "ieee754_float64", qpath
        else:
            assert tr.equivalence_class == "exact_unbounded", qpath
            assert tr.numeric_contract == "exact_int", qpath
        assert tr.columns, qpath


def test_duckpgq_extension_present_and_fails_loudly_when_missing():
    ext = resolve_duckpgq_extension()
    assert ext.is_file()

    g = parse_qm_text('P1 :person age:10\n', name="tiny")
    tr = compile_sqlpgq("MATCH (?x) =[DATA_TEST INT MID (person {true})]=> (?x)\nRETURN ?x")
    with pytest.raises(SqlPgqExecutorError, match="refusing to fall back"):
        execute_sqlpgq(g, tr.query, setup_sql=tr.setup_sql, extension_path="/nonexistent/duckpgq.duckdb_extension")


def test_protocol_rejects_oracle_fields_and_wrong_target(tmp_path):
    gp = tmp_path / "g.qm"
    gp.write_text("P1 :person age:10\n", encoding="utf-8")
    with pytest.raises(SqlPgqExecutorError, match="forbidden oracle fields"):
        run_protocol_request({
            "target": "sqlpgq",
            "graph_path": str(gp),
            "query": "SELECT 1 AS x",
            "expected": [[1]],
        })
    with pytest.raises(SqlPgqExecutorError, match="unsupported target"):
        run_protocol_request({
            "target": "cypher",
            "graph_path": str(gp),
            "query": "SELECT 1 AS x",
        })


@_requires_duckpgq_144
def test_subprocess_agree_protocol_end_to_end(tmp_path):
    qm_path = MILLENNIUM_ROOT / "tests/mql/test_suites/data_test_lia/data_test_lia.qm"
    query_path = MILLENNIUM_ROOT / "tests/mql/test_suites/data_test_lia/queries/case5.mql"
    source_query = query_path.read_text(encoding="utf-8")
    tr = compile_sqlpgq(source_query)

    executor_script = EVAL_ROOT / "src" / "remp" / "executors" / "sqlpgq_executor.py"
    payload = agree_adapters.request(
        case_id="data_test_lia/data_test_lia/queries/case5",
        source_query=source_query,
        query_path=query_path,
        graph_path=qm_path,
        source_sha256="a" * 64,
        target="sqlpgq",
        graph_sha256="b" * 64,
    )
    out = agree_adapters.execute(
        [sys.executable, str(executor_script)],
        payload,
        tr.to_agree_dict(),
        tmp_path / "artifacts",
    )
    assert out["target"] == "sqlpgq"
    assert "DuckPGQ" in out["engine"]
    assert out["columns"] == ["e", "p", "q"]
    assert out["rows"] == [["[(P1)-[:friend]->(P4)-[:friend]->(P5)-[:friend]->(P6)]", 10, 56]]


# ---------------------------------------------------------------------------
# 2. All 106/106 Live `test/agree` Cases vs Fixed MDB Baseline & Oracle
# ---------------------------------------------------------------------------

@_requires_duckpgq_144
def test_all_106_agree_cases_live_duckpgq_exact_match():
    pairs = discover_pairs(MILLENNIUM_ROOT)
    assert len(pairs) == 106

    baseline_dir = _find_fixed_mdb_baseline()
    assert baseline_dir is not None, "Expected live fixed MDB baseline in /tmp/agree-baseline-fixed-*"
    manifest = json.loads((baseline_dir / "manifest.json").read_text(encoding="utf-8"))
    mdb_by_pair: dict[tuple[str, str], dict] = {}
    for row in manifest:
        key = (str(Path(row["graph_path"]).resolve()), str(Path(row["query_path"]).resolve()))
        mdb_by_pair[key] = json.loads((baseline_dir / "cases" / row["case_id"] / "mdb.json").read_text(encoding="utf-8"))

    assert len(mdb_by_pair) == 106

    # Cache parsed QmGraph objects per unique graph file
    graph_cache = {}
    checked = 0
    for pair in pairs:
        gkey = str(pair.graph.path.resolve())
        qkey = str(pair.query.path.resolve())
        mdb_res = mdb_by_pair[(gkey, qkey)]

        tr = compile_sqlpgq(pair.query.text)
        assert "GRAPH_TABLE" in tr.setup_sql
        assert "GRAPH_TABLE" not in tr.query
        expected_eq = "exact_unbounded_float64" if "DATA_TEST REAL" in pair.query.text else "exact_unbounded"
        assert tr.equivalence_class == expected_eq

        qm_graph = graph_cache.setdefault(gkey, parse_qm_file(pair.graph.path))
        got = execute_sqlpgq(qm_graph, tr.query, setup_sql=tr.setup_sql, params=tr.params)

        # 1) Compare against live fixed MDB output
        cmp_mdb = compare_results(mdb_res, got)
        assert cmp_mdb["equal"], (
            f"MDB mismatch on {pair.graph_id} x {pair.query_id}: {cmp_mdb}\n"
            f"MDB={mdb_res}\nGOT={got}\nSQL=\n{tr.query}"
        )

        # 2) Cross-check against independent pure-Python oracle
        oracle_res = evaluate_remp(qm_graph, pair.query.text).to_agree_dict()
        cmp_oracle = compare_results(oracle_res, got)
        assert cmp_oracle["equal"], (
            f"Oracle mismatch on {pair.graph_id} x {pair.query_id}: {cmp_oracle}\n"
            f"ORACLE={oracle_res}\nGOT={got}"
        )
        checked += 1

    assert checked == 106


# ---------------------------------------------------------------------------
# 3. Synthetic Adversarial Edge Cases vs `remp.oracle`
# ---------------------------------------------------------------------------

@_requires_duckpgq_144
def test_zero_hop_empty_edges_and_params():
    qm = """
    P1 :person age:10 name:"A"
    P2 :person age:25 name:"B"
    V1 :vehicle type:"car"
    """
    _run_and_check_against_oracle(
        qm,
        "MATCH (?x) =[DATA_TEST INT MID ?e (person {age >= 15 and ?p == age + 5})]=> (?x)\nRETURN ?x, ?e, ?p",
    )


@_requires_duckpgq_144
def test_self_loop_and_repeated_edges_walk_semantics():
    qm = """
    S :v age:5
    S->S :a w:2
    """
    # Must allow reusing the single self-loop edge twice (WALK, not TRAIL)
    _run_and_check_against_oracle(
        qm,
        "MATCH (S) =[DATA_TEST INT MID ?e (v {age == 5})/(:a {w == 2})/(v {true})/(:a {w == 2})/(v {true})]=> (?y)\nRETURN ?e, ?y",
    )
    # Kleene star including zero-hop AND loop on self-loop must terminate cleanly
    _run_and_check_against_oracle(
        qm,
        "MATCH (S) =[DATA_TEST INT MID ?e (v {true})/((:a {true})/(v {true}))*]=> (?y)\nRETURN ?e, ?y",
    )


@_requires_duckpgq_144
def test_cycles_and_negative_cycles_terminate():
    qm = """
    N1 :p age:10
    N2 :p age:20
    N3 :p age:30
    N1->N2 :e
    N2->N3 :e
    N3->N1 :e
    N2->N2 :e
    """
    # Unreachable target node on cyclic graph -> must terminate with 0 rows
    _, got = _run_and_check_against_oracle(
        qm,
        "MATCH (N1) =[DATA_TEST INT MID ?e (p {?k >= age})/((:e {true})/(p {?k >= age}))+]=> (N99)\nRETURN ?e, ?k",
    )
    assert got["rows"] == []

    # Unsatisfiable interval around a cycle -> must terminate with 0 rows
    _, got2 = _run_and_check_against_oracle(
        qm,
        "MATCH (N1) =[DATA_TEST INT MID ?e (p {?k == age})/((:e {true})/(p {?k == age}))+ / (:e {true})/(p {age == 30})]=> (N3)\nRETURN ?e, ?k",
    )
    assert got2["rows"] == []


@_requires_duckpgq_144
def test_reversed_bounds_and_strict_intervals_int_vs_real():
    qm = """
    P1 :person age:10
    P2 :person age:12
    P3 :person age:11
    P1->P2 :friend
    P2->P3 :friend
    """
    # Reversed inequalities `age <= ?p` in both star-free and unbounded
    _run_and_check_against_oracle(
        qm,
        "MATCH (P1) =[DATA_TEST INT MID ?e (person {age <= ?p})/(:friend {true})/(person {age <= ?p})]=> (P2)\nRETURN ?e, ?p",
    )
    _run_and_check_against_oracle(
        qm,
        "MATCH (P1) =[DATA_TEST INT MID ?e (person {age <= ?p})/((:friend {true})/(person {age <= ?p}))+]=> (P3)\nRETURN ?e, ?p",
    )

    # Strict interval: 10 < ?p < 11 -> UNSAT in INT, 10.5 in REAL
    _, got_int = _run_and_check_against_oracle(
        qm,
        "MATCH (P1) =[DATA_TEST INT MID ?e (person {?p > age})/(:friend {true})/(person {?p < age - 1})]=> (P2)\nRETURN ?e, ?p",
    )
    assert got_int["rows"] == []
    _, got_real = _run_and_check_against_oracle(
        qm,
        "MATCH (P1) =[DATA_TEST REAL MID ?e (person {?p > age})/(:friend {true})/(person {?p < age - 1})]=> (P2)\nRETURN ?e, ?p",
    )
    assert got_real["rows"] == [["[(P1)-[:friend]->(P2)]", 10.5]]

    # Strict lower bound dominating max_age in case5-style unbounded query (both INT and REAL)
    # P1(10) -> P2(12) -> P3(11): p = 10, q > p + 5 (=15), q >= 12 -> tight witness q = 16!
    for theory in ("INT", "REAL"):
        _, got_c5 = _run_and_check_against_oracle(
            qm,
            f"MATCH (P1) =[DATA_TEST {theory} MID ?e (person {{?p == age and ?q - ?p > 5}})/((:friend {{true}})/(person {{?p <= age and ?q >= age}}))+ / (:friend {{true}})/(person {{true}})]=> (P3)\nRETURN ?e, ?p, ?q",
        )
        assert len(got_c5["rows"]) == 1
        assert float(got_c5["rows"][0][1]) == 10.0
        assert float(got_c5["rows"][0][2]) == 16.0


@_requires_duckpgq_144
def test_unbounded_interval_and_equality_on_end_and_inverse_loop():
    qm = """
    P1 :person age:10
    P2 :person age:13
    P3 :person age:12
    P4 :person age:25
    P2->P1 :friend
    P3->P2 :friend
    P4->P3 :friend
    """
    # Unbounded inverse edge step `^(:friend)/(person ...)` with interval parameter
    for theory in ("INT", "REAL"):
        _run_and_check_against_oracle(
            qm,
            f"MATCH (P1) =[DATA_TEST {theory} MID ?e (person {{?p >= age and ?p <= age + 5}})/(^(:friend {{true}})/(person {{?p >= age and ?p <= age + 5}}))+]=> (?y)\nRETURN ?e, ?y, ?p",
        )

    # Equality on end node after loop upper bounds
    _run_and_check_against_oracle(
        qm,
        "MATCH (P1) =[DATA_TEST INT MID ?e (person {?p <= age})/(^(:friend {true})/(person {?p <= age}))+ / ^(:friend {true})/(person {?p == age - 2})]=> (P3)\nRETURN ?e, ?p",
    )


@_requires_duckpgq_144
def test_star_free_coupled_linear_and_disjunctive_params():
    qm = """
    P1 :person age:10
    P2 :person age:6
    P1->P2 :friend
    """
    # Coupled linear: ?p + ?q <= 20, ?p - ?q >= 4, ?q >= age(P2) = 6 -> ?q = 6, ?p = 10
    _run_and_check_against_oracle(
        qm,
        "MATCH (P1) =[DATA_TEST INT MID ?e (person {?p + ?q <= 20 and ?p - ?q >= 4})/(:friend {true})/(person {?q >= age})]=> (P2)\nRETURN ?e, ?p, ?q",
    )
    # Disjunctive parameter guard (`?p == 10 or ?p == 15` combined with `?p == 6 + 4 = 10`)
    tr_disj = compile_sqlpgq(
        "MATCH (P1) =[DATA_TEST INT MID ?e (person {?p == age or ?p == age + 5})/(:friend {true})/(person {?p == age + 4})]=> (P2)\nRETURN ?e, ?p"
    )
    got_disj = execute_sqlpgq(parse_qm_text(qm, name="disj"), tr_disj.query, setup_sql=tr_disj.setup_sql)
    assert got_disj["columns"] == ["e", "p"]
    assert got_disj["rows"] == [["[(P1)-[:friend]->(P2)]", 10]]


@_requires_duckpgq_144
def test_missing_attrs_definedness_and_negative_mod_div():
    qm_numeric = """
    P1 :person age:-4
    P2 :person age:-6
    P3 :person name:"NoAge"
    P1->P2 :friend
    P1->P3 :friend
    """
    # `0 * missing == 0` MUST reject P3 (never erase definedness)
    _, got = _run_and_check_against_oracle(
        qm_numeric,
        "MATCH (P1) =[DATA_TEST INT MID ?e (person {true})/(:friend {true})/(person {0 * age == 0})]=> (?y)\nRETURN ?y",
    )
    assert got["rows"] == [["P2"]]

    # Type-mismatched string attribute in numeric guard MUST be safely rejected (not crash)
    qm_badtype = qm_numeric + '\nP4 :person age:"not_a_number"\nP1->P4 :friend\n'
    tr_bad = compile_sqlpgq(
        "MATCH (P1) =[DATA_TEST INT MID ?e (person {true})/(:friend {true})/(person {0 * age == 0})]=> (?y)\nRETURN ?y"
    )
    got_bad = execute_sqlpgq(parse_qm_text(qm_badtype, name="badtype"), tr_bad.query, setup_sql=tr_bad.setup_sql)
    assert got_bad["rows"] == [["P2"]]

    # Negative modulo (Python-consistent: -4 % 5 == 1, -6 % 2 == 0)
    _run_and_check_against_oracle(
        qm_numeric,
        "MATCH (?x) =[DATA_TEST INT MID (person {age % 5 == 1})/(:friend {true})/(person {age % 2 == 0})]=> (?y)\nRETURN ?x, ?y",
    )

    # Modulo / division by zero must return 0 rows without throwing
    _, got_div0 = _run_and_check_against_oracle(
        qm_numeric,
        "MATCH (P1) =[DATA_TEST INT MID (person {age % 0 == 0})/(:friend {true})/(person {true})]=> (?y)\nRETURN ?y",
    )
    assert got_div0["rows"] == []


@_requires_duckpgq_144
def test_registers_simultaneous_swap_post_update_and_unbounded_cycle():
    qm = """
    N1 :node a:10 b:20
    N2 :node a:15 b:25
    N3 :node a:22 b:30
    N4 :node a:5  b:10
    N1->N2 :step w:3
    N2->N3 :step w:4
    N3->N1 :step w:1
    N2->N4 :step w:2
    """
    # Simultaneous swap (??x = ??y, ??y = ??x) + post-update guard on start node
    _run_and_check_against_oracle(
        qm,
        (
            "MATCH (N1) =[DATA_TEST INT MID ?e "
            "(node {??x = a, ??y = b in ??x == 10 and ??y == 20})/"
            "(:step {w >= 2})/"
            "(node {??x = ??y, ??y = ??x in ??x == 20 and ??y == 10})/"
            "(:step {true})/"
            "(node {a > ??x and b > ??y})]=> (?t)\nRETURN ?e, ?t"
        ),
    )

    # Unset register read must fail cleanly
    _, got_unset = _run_and_check_against_oracle(
        qm,
        "MATCH (N1) =[DATA_TEST INT MID (node {??unset == 10})]=> (?t)\nRETURN ?t",
    )
    assert got_unset["rows"] == []

    # Unbounded strictly increasing rolling register on cyclic graph (N1->N2->N3->N1)
    _run_and_check_against_oracle(
        qm,
        (
            "MATCH (N1) =[DATA_TEST INT MID ?e "
            "(node {??old = a, ??cur = a in true})/"
            "((:step {true})/(node {??old = ??cur, ??cur = a in ??cur > ??old}))+]=> (?t)\n"
            "RETURN ?e, ?t"
        ),
    )


@_requires_duckpgq_144
def test_unbounded_non_start_register_init_and_guard():
    """Regression for High #3: non-start unbounded step initializing an unset register and guarding it."""
    qm = """
    N1 :node a:5
    N2 :node a:15
    N3 :node a:25
    N4 :node a:8
    N1->N2 :step w:3
    N2->N3 :step w:4
    N3->N1 :step w:1
    N1->N4 :step w:2
    """
    # Node initializes previously-unset ??r and immediately guards ??r > 10 inside `+`
    _, got_node = _run_and_check_against_oracle(
        qm,
        (
            "MATCH (N1) =[DATA_TEST INT MID ?e "
            "(node {true})/"
            "((:step {true})/(node {??r = a in ??r > 10}))+]=> (?t)\n"
            "RETURN ?e, ?t"
        ),
    )
    assert sorted(r[1] for r in got_node["rows"]) == ["N2", "N3"]

    # Edge initializes previously-unset ??ew and immediately guards ??ew >= 3 inside `+`,
    # then target node reads ??ew
    _, got_edge = _run_and_check_against_oracle(
        qm,
        (
            "MATCH (N1) =[DATA_TEST INT MID ?e "
            "(node {true})/"
            "((:step {??ew = w in ??ew >= 3})/(node {a > ??ew}))+]=> (?t)\n"
            "RETURN ?e, ?t"
        ),
    )
    assert sorted(r[1] for r in got_edge["rows"]) == ["N2", "N3"]


@_requires_duckpgq_144
def test_multilabel_literal_attr_edges_and_limit():
    qm = """
    P1 :person :vip age:10
    P1->4.5 :rating type:"value"
    P2 :person age:20
    P2->3.2 :rating type:"value"
    P3 :person age:30
    P3->5.0 :rating type:"value"
    P1->P2 :knows weight:2
    P1->P3 :knows weight:5
    """
    _run_and_check_against_oracle(
        qm,
        "MATCH (?x) =[DATA_TEST REAL MID ?e (vip {rating > 4.0})/(:knows {weight >= 2})/(person {rating >= 3.0})]=> (?y)\nRETURN ?x, ?y, ?e",
    )
    tr = compile_sqlpgq(
        "MATCH (?x) =[DATA_TEST REAL MID ?e (vip {rating > 4.0})/(:knows {weight >= 2})/(person {rating >= 3.0})]=> (?y)\nRETURN ?y\nLIMIT 1"
    )
    got = execute_sqlpgq(parse_qm_text(qm, name="lim"), tr.query, setup_sql=tr.setup_sql)
    assert got["columns"] == ["y"]
    assert len(got["rows"]) == 1


# ---------------------------------------------------------------------------
# 4. Legacy C3, C4, C5, C6 Benchmark SQL Regressions (incl. Live DuckPGQ)
# ---------------------------------------------------------------------------

def _load_legacy_chain_duckpgq(points: list[tuple[float | None, float | None]]):
    con = duckdb.connect()
    ext = resolve_duckpgq_extension()
    con.execute("LOAD '" + str(ext).replace("'", "''") + "'")
    con.execute("CREATE TABLE cpq_nodes(id BIGINT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
    con.execute("CREATE TABLE cpq_edges(id BIGINT, src BIGINT, dst BIGINT, kind VARCHAR)")
    con.executemany(
        "INSERT INTO cpq_nodes VALUES (?, ?, ?, ?, ?)",
        [(i, "s0" if i == 0 else f"n{i}", "|people|", x, y) for i, (x, y) in enumerate(points)],
    )
    if len(points) > 1:
        con.executemany(
            "INSERT INTO cpq_edges VALUES (?, ?, ?, ?)",
            [(i + 1, i, i + 1, "Follow") for i in range(len(points) - 1)],
        )
    con.execute(PROPERTY_GRAPH_DDL)
    return con


@_requires_duckpgq_144
def test_legacy_c3_d4_lower_bound_fixed():
    spec = source_specs()["pokec"]
    con = _load_legacy_chain_duckpgq([(0, 0), (0, 0)])
    try:
        for profile in ("simple", "complex"):
            for dialect in ("sql", "sqlpgq"):
                fin_q = sql_branch(spec, "D4", (Step(1, 1),), start_id="s0", dialect=dialect, profile=profile)
                rec_q = unbounded_sql(spec, "D4", 6, start_id="s0", dialect=dialect, profile=profile)[0]
                assert con.execute(fin_q).fetchone() is None, (profile, dialect, "C3 finite D4 false positive")
                assert con.execute(rec_q).fetchone() is None, (profile, dialect, "C3 recursive D4 false positive")
    finally:
        con.close()


@_requires_duckpgq_144
def test_legacy_c4_d5_unbounded_no_spurious_start_drift():
    spec = source_specs()["pokec"]
    # 7-edge chain d_i = 15*i (0..105), y_i = 0: x = 5 satisfies |d_i - 5| <= 100 and |105 - 5| >= 100
    pts = [(15 * i, 0) for i in range(8)]
    con = _load_legacy_chain_duckpgq(pts)
    try:
        for profile in ("simple", "complex"):
            for dialect in ("sql", "sqlpgq"):
                fin_q = sql_branch(spec, "D5", (Step(1, 1),) * 7, start_id="s0", dialect=dialect, profile=profile)
                rec_q = unbounded_sql(spec, "D5", 6, start_id="s0", dialect=dialect, profile=profile)[0]
                assert con.execute(fin_q).fetchone() is not None, (profile, dialect, "C4 finite D5 false negative")
                assert con.execute(rec_q).fetchone() is not None, (profile, dialect, "C4 recursive D5 false negative")
    finally:
        con.close()


@_requires_duckpgq_144
def test_legacy_c5_c6_d9_d10_no_spurious_nonnull_y():
    spec = source_specs()["pokec"]
    # C5: D9 reads y on start (index 0) ONLY, never on step nodes (index >= 1)
    con_d9 = _load_legacy_chain_duckpgq([(1, 1), (2, None)])
    try:
        for profile in ("simple", "complex"):
            for dialect in ("sql", "sqlpgq"):
                fin_q = sql_branch(spec, "D9", (Step(1, 1),), start_id="s0", dialect=dialect, profile=profile)
                rec_q = unbounded_sql(spec, "D9", 6, start_id="s0", dialect=dialect, profile=profile)[0]
                assert con_d9.execute(fin_q).fetchone() is not None, (profile, dialect, "C5 finite D9 false negative")
                assert con_d9.execute(rec_q).fetchone() is not None, (profile, dialect, "C5 recursive D9 false negative")
    finally:
        con_d9.close()

    # C6: D10 never reads y on start OR step nodes
    con_d10 = _load_legacy_chain_duckpgq([(1, None), (2, None)])
    try:
        for profile in ("simple", "complex"):
            for dialect in ("sql", "sqlpgq"):
                fin_q = sql_branch(spec, "D10", (Step(1, 1),), start_id="s0", dialect=dialect, profile=profile)
                rec_q = unbounded_sql(spec, "D10", 6, start_id="s0", dialect=dialect, profile=profile)[0]
                assert con_d10.execute(fin_q).fetchone() is not None, (profile, dialect, "C6 finite D10 false negative")
                assert con_d10.execute(rec_q).fetchone() is not None, (profile, dialect, "C6 recursive D10 false negative")
    finally:
        con_d10.close()


@_requires_duckpgq_144
def test_legacy_unbounded_duckpgq_matches_sql_all_288_combos():
    """Live DuckPGQ 1.4.4 verification of all 12 constraints x 2 profiles x 12 templates."""
    spec = source_specs()["pokec"]
    con = duckdb.connect()
    ext = resolve_duckpgq_extension()
    con.execute("LOAD '" + str(ext).replace("'", "''") + "'")
    con.execute("CREATE TABLE cpq_nodes(id BIGINT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
    con.execute("CREATE TABLE cpq_edges(id BIGINT, src BIGINT, dst BIGINT, kind VARCHAR)")
    values = [(0, 0), (1, -1), (2, 2), (3, -3)]
    con.executemany(
        "INSERT INTO cpq_nodes VALUES (?, ?, ?, ?, ?)",
        [(i, "s0" if i == 0 else f"n{i}", "|people|", float(x), float(y)) for i, (x, y) in enumerate(values)],
    )
    edges = []
    eid = 1
    for src in range(3):
        for dst in range(src + 1, 4):
            for kind in ("Follow", "Favorite", "FollowAnonymously"):
                edges.append((eid, src, dst, kind))
                eid += 1
    con.executemany("INSERT INTO cpq_edges VALUES (?, ?, ?, ?)", edges)
    con.execute(PROPERTY_GRAPH_DDL)
    try:
        checked = 0
        for constraint in [f"D{i}" for i in range(1, 13)]:
            for profile in ("simple", "complex"):
                for template in range(1, 13):
                    sql_hit = bool(con.execute(
                        unbounded_sql(spec, constraint, template, start_id="s0", dialect="sql", profile=profile)[0]
                    ).fetchone())
                    pgq_hit = bool(con.execute(
                        unbounded_sql(spec, constraint, template, start_id="s0", dialect="sqlpgq", profile=profile)[0]
                    ).fetchone())
                    assert pgq_hit == sql_hit, (constraint, profile, template)
                    checked += 1
        assert checked == 288
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 5. Live Audit Regression Tests (CE01-CE13 & PC01/PC03) on DuckDB + DuckPGQ
# ---------------------------------------------------------------------------

@_requires_duckpgq_144
def test_live_audit_ce01_to_ce13_and_pc01_pc03():
    """Live DuckDB 1.4.4 + DuckPGQ verification of all soundness audit counterexamples & controls."""
    # CE01: INT lower-bound ceil rounding (star-free)
    _, got = _run_and_check_against_oracle(
        "N0 :AuditN\n",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {2 * ?p >= 1 and ?p <= 0})]=> (?end) RETURN ?end",
    )
    assert got["rows"] == []

    # CE02: INT lower-bound ceil rounding inside unbounded loop
    _, got = _run_and_check_against_oracle(
        "N0 :AuditN\nN1 :AuditN\nN0->N1 :a\n",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {true})/((:a {true})/(AuditN {2 * ?p >= 1 and ?p <= 0}))+]=> (?end) RETURN ?end",
    )
    assert got["rows"] == []

    # CE03: INT non-unit equality divisibility
    _, got = _run_and_check_against_oracle(
        "N0 :AuditN\n",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {2 * ?p == 1})]=> (?end) RETURN ?end",
    )
    assert got["rows"] == []

    _, got = _run_and_check_against_oracle(
        "N0 :AuditN\n",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {2 * ?p == 4})]=> (?end) RETURN ?end, ?p",
    )
    assert got["rows"] == [["N0", 2]]

    # CE04: Exact 64-bit INT precision (2^53 + 1 <> 2^53)
    _, got = _run_and_check_against_oracle(
        "N0 :AuditN a:9007199254740993\n",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {a == 9007199254740992})]=> (?end) RETURN ?end",
    )
    assert got["rows"] == []

    # CE05: Exact binary64 float formatting (1 <> 1.0000000000000002)
    tr, got = _run_and_check_against_oracle(
        "N0 :AuditN a:1\n",
        "MATCH (N0) =[DATA_TEST REAL MID (AuditN {a == 1.0000000000000002})]=> (?end) RETURN ?end",
    )
    assert "1.0000000000000002" in tr.query
    assert got["rows"] == []

    # CE06: Outer WHERE clause emitted (star-free and unbounded)
    _, got = _run_and_check_against_oracle(
        "N0 :AuditN\n",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {true})]=> (?end) WHERE 1 == 0 RETURN ?end",
    )
    assert got["rows"] == []

    _, got = _run_and_check_against_oracle(
        "N0 :AuditN\nN1 :AuditN\nN0->N1 :a\n",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {true})/((:a {true})/(AuditN {true}))+]=> (?end) WHERE 1 == 0 RETURN ?end",
    )
    assert got["rows"] == []

    # CE07 & CE08: Reverse outer MATCH arrow (`<=[...]=`) swaps endpoints without inverting pattern
    qm_arrow = "N0 :AuditN\nN1 :AuditN\nN0->N1 :a\n"
    _, got = _run_and_check_against_oracle(
        qm_arrow,
        "MATCH (N0) <=[DATA_TEST INT MID (AuditN {true})/(:a {true})/(AuditN {true})]= (N1) RETURN 1",
    )
    assert got["rows"] == []

    _, got = _run_and_check_against_oracle(
        qm_arrow,
        "MATCH (N0) <=[DATA_TEST INT MID (AuditN {true})/((:a {true})/(AuditN {true}))+]= (N1) RETURN 1",
    )
    assert got["rows"] == []

    # CE09: Valid REAL parameter witness for `?p <= 0 and ?p < 100` (must be <= 0, never 99.0!)
    _, got = _run_and_check_against_oracle(
        qm_arrow,
        "MATCH (N0) =[DATA_TEST REAL MID (AuditN {true})/((:a {true})/(AuditN {?p <= 0 and ?p < 100}))+]=> (?end) RETURN ?p",
    )
    assert len(got["rows"]) == 1
    w_p = float(got["rows"][0][0])
    assert w_p <= 0.0 and w_p < 100.0

    # CE10, PC01, CE13, PC03: Multi-alternative loop step correlation
    qm_alt_bad = (
        "N0 :N\nN1 :N\nN2 :N\nN3 :N\n"
        "N0->N1 :e x:0 y:0\nN1->N2 :e x:0 y:0\nN2->N3 :e x:0 y:-1\n"
    )
    qm_alt_good = (
        "N0 :N\nN1 :N\nN2 :N\nN3 :N\n"
        "N0->N1 :e x:0 y:0\nN1->N2 :e x:0 y:0\nN2->N3 :e x:0 y:0\n"
    )
    q_ce10 = (
        "MATCH (N0) =[DATA_TEST INT MID ?w (N {?p == 0})/"
        "(((:e {x == 0 and y >= ?p}) | (:e {x == 1 and y < ?p}))/(N {true}))+]=> (N3) RETURN 1"
    )
    q_ce13 = (
        "MATCH (N0) =[DATA_TEST INT MID ?w (N {?p == 0})/"
        "(((:e {y >= ?p}) | (:e {false and ?p >= 0}))/(N {true}))+]=> (N3) RETURN 1"
    )
    _, got = _run_and_check_against_oracle(qm_alt_bad, q_ce10)
    assert got["rows"] == []

    _, got = _run_and_check_against_oracle(qm_alt_good, q_ce10)
    assert got["rows"] == [[1]]

    _, got = _run_and_check_against_oracle(qm_alt_bad, q_ce13)
    assert got["rows"] == []

    _, got = _run_and_check_against_oracle(qm_alt_good, q_ce13)
    assert got["rows"] == [[1]]

    # CE11: INT lower-bound ceil rounding with register copy & read in unbounded loop
    _, got = _run_and_check_against_oracle(
        "N0 :N a:0\nN1 :N a:0\nN0->N1 :e\n",
        "MATCH (N0) =[DATA_TEST INT MID ?w (N {??r = a})/((:e {true})/(N {a == ??r and 2 * ?p >= 1 and ?p <= 0}))+]=> (N1) RETURN 1",
    )
    assert got["rows"] == []


def test_live_astra62_regressions():
    """Live DuckPGQ regression tests for Astra 6.2 Blocker 3, Blocker 4, High 2, High 3."""
    qm_iso = "N0 :people\n"

    # Blocker 3: Outer WHERE float semantics under DATA_TEST INT
    _, got = _run_and_check_against_oracle(
        qm_iso,
        "MATCH (?s) =[DATA_TEST INT MID (people {true})]=> (?to) WHERE 1.5 == 1.0 RETURN 1 LIMIT 1",
    )
    assert got["rows"] == []

    _, got = _run_and_check_against_oracle(
        qm_iso,
        "MATCH (?s) =[DATA_TEST INT MID (people {true})]=> (?to) WHERE 1.0 == 1 RETURN 1 LIMIT 1",
    )
    assert got["rows"] == [[1]]

    # Blocker 4: Multi-!= empty integer domain in BOTH orders + positive control
    for q in (
        "MATCH (N0) =[DATA_TEST INT MID (people {?p >= 0 and ?p <= 1 and ?p != 1 and ?p != 0})]=> (?to) RETURN ?p",
        "MATCH (N0) =[DATA_TEST INT MID (people {?p >= 0 and ?p <= 1 and ?p != 0 and ?p != 1})]=> (?to) RETURN ?p",
    ):
        _, got = _run_and_check_against_oracle(qm_iso, q)
        assert got["rows"] == []

    _, got = _run_and_check_against_oracle(
        qm_iso,
        "MATCH (N0) =[DATA_TEST INT MID (people {?p >= 0 and ?p <= 2 and ?p != 1 and ?p != 0})]=> (?to) RETURN ?p",
    )
    assert got["rows"] == [[2]]

    # High 2: INT64_MAX ceil division with HUGEINT (zero overflow)
    _, got = _run_and_check_against_oracle(
        qm_iso,
        "MATCH (N0) =[DATA_TEST INT MID (people {2 * ?p >= 9223372036854775807})]=> (?to) RETURN ?p",
    )
    assert len(got["rows"]) == 1
    assert int(got["rows"][0][0]) == 4611686018427387904

    # High 2: REAL strict bound witness at -2^53 (must be strictly < -9007199254740992.0!)
    graph_iso = parse_qm_text(qm_iso, name="synthetic")
    tr_h2_real = compile_sqlpgq(
        "MATCH (N0) =[DATA_TEST REAL MID (people {?p < -9007199254740992.0})]=> (?to) RETURN ?p"
    )
    got_h2_real = execute_sqlpgq(
        graph_iso, tr_h2_real.query, setup_sql=tr_h2_real.setup_sql, params=tr_h2_real.params
    )
    assert len(got_h2_real["rows"]) == 1
    assert float(got_h2_real["rows"][0][0]) < -9007199254740992.0

    # High 3: zero-hop var-end on isolated node
    _, got = _run_and_check_against_oracle(
        qm_iso,
        "MATCH (N0) =[DATA_TEST INT MID (people {true})]=> (?to) RETURN ?to",
    )
    assert got["rows"] == [["N0"]]

    # R2 Blocker B: REAL mode IntLit must NOT prematurely round to DOUBLE (2^53+1 vs 2^53)
    _, got = _run_and_check_against_oracle(
        qm_iso,
        "MATCH (N0) =[DATA_TEST REAL MID (people {9007199254740993 == 9007199254740992})]=> (?to) RETURN 1",
    )
    assert got["rows"] == []

    _, got = _run_and_check_against_oracle(
        qm_iso,
        "MATCH (N0) =[DATA_TEST REAL MID (people {9007199254740993 == 9007199254740993})]=> (?to) RETURN 1",
    )
    assert got["rows"] == [[1]]

    _, got = _run_and_check_against_oracle(
        qm_iso,
        "MATCH (N0) =[DATA_TEST REAL MID (people {?p >= 9007199254740993 and ?p <= 9007199254740992})]=> (?to) RETURN ?p",
    )
    assert got["rows"] == []

    # R3 Blocker 2: Mixed IntLit/FloatLit comparisons at 2^53+1 vs 2^53.0 must be exact
    _, got = _run_and_check_against_oracle(
        qm_iso,
        "MATCH (N0) =[DATA_TEST REAL MID (people {9007199254740993 == 9007199254740992.0})]=> (?to) RETURN 1",
    )
    assert got["rows"] == []

    _, got = _run_and_check_against_oracle(
        qm_iso,
        "MATCH (N0) =[DATA_TEST REAL MID (people {9007199254740993 > 9007199254740992.0})]=> (?to) RETURN 1",
    )
    assert got["rows"] == [[1]]

    _, got = _run_and_check_against_oracle(
        qm_iso,
        "MATCH (N0) =[DATA_TEST REAL MID (people {9007199254740992 == 9007199254740992.0})]=> (?to) RETURN 1",
    )
    assert got["rows"] == [[1]]

    _, got = _run_and_check_against_oracle(
        qm_iso,
        "MATCH (N0) =[DATA_TEST REAL MID (people {?p >= 9007199254740993 and ?p <= 9007199254740992.0})]=> (?to) RETURN ?p",
    )
    assert got["rows"] == []

    # R8: REAL numeric contract & IEEE-754 float64 edge cases (no decimal truncation or square overflow)
    qm_r8 = """
    N0 :people small:0.00000000001 strength:1000000000 fa:1.5 fb:2.5
    """
    tr_r8_real = compile_sqlpgq(
        "MATCH (N0) =[DATA_TEST REAL MID (people {small > 0})]=> (?to) RETURN 1"
    )
    assert tr_r8_real.equivalence_class == "exact_unbounded_float64"
    assert tr_r8_real.numeric_contract == "ieee754_float64"
    assert any("IEEE-754 float64" in c for c in tr_r8_real.caveats)

    tr_r8_int = compile_sqlpgq(
        "MATCH (N0) =[DATA_TEST INT MID (people {strength > 0})]=> (?to) RETURN 1"
    )
    assert tr_r8_int.equivalence_class == "exact_unbounded"
    assert tr_r8_int.numeric_contract == "exact_int"

    _, got = _run_and_check_against_oracle(
        qm_r8,
        "MATCH (N0) =[DATA_TEST REAL MID (people {small == 0})]=> (?to) RETURN 1",
    )
    assert got["rows"] == []

    _, got = _run_and_check_against_oracle(
        qm_r8,
        "MATCH (N0) =[DATA_TEST REAL MID (people {small > 0})]=> (?to) RETURN 1",
    )
    assert got["rows"] == [[1]]

    _, got = _run_and_check_against_oracle(
        qm_r8,
        "MATCH (N0) =[DATA_TEST REAL MID (people {strength * strength > 0})]=> (?to) RETURN 1",
    )
    assert got["rows"] == [[1]]

    _, got = _run_and_check_against_oracle(
        qm_r8,
        "MATCH (N0) =[DATA_TEST REAL MID (people {fa * fb == 3.75})]=> (?to) RETURN 1",
    )
    assert got["rows"] == [[1]]

    _, got = _run_and_check_against_oracle(
        qm_r8,
        "MATCH (N0) =[DATA_TEST REAL MID (people {?p >= 1.25 and ?p >= 0.5 and ?p <= 1.25})]=> (?to) RETURN ?p",
    )
    assert got["rows"] == [[1.25]]

    # R9: REAL huge literal product (1e48 fits in binary64, must not overflow INT128)
    # and overflow-free open-interval midpoint at 1e308..1.5e308
    _, got = _run_and_check_against_oracle(
        qm_r8,
        "MATCH (N0) =[DATA_TEST REAL MID (people {1e16 * 1e16 * 1e16 > strength})]=> (?to) RETURN 1",
    )
    assert got["rows"] == [[1]]

    qm_r9 = """
    N0 :people a:1e308 b:1.5e308 c:-1e308
    """
    _, got = _run_and_check_against_oracle(
        qm_r9,
        "MATCH (N0) =[DATA_TEST REAL MID (people {?p > a and ?p < b})]=> (?to) RETURN 1",
    )
    assert got["rows"] == [[1]]

    _, got = _run_and_check_against_oracle(
        qm_r9,
        "MATCH (N0) =[DATA_TEST REAL MID (people {?p > c and ?p < a and ?p != 0.0})]=> (?to) RETURN 1",
    )
    assert got["rows"] == [[1]]

    # R10: ULP-narrow open interval with != exclusion (nextafter completeness)
    qm_r10 = """
    N0 :people a:1.0000000000000004 b:1.000000000000001
    """
    _, got = _run_and_check_against_oracle(
        qm_r10,
        "MATCH (N0) =[DATA_TEST REAL MID (people {?p > a and ?p < b and ?p != 1.0000000000000009})]=> (?to) RETURN 1",
    )
    assert got["rows"] == [[1]]
