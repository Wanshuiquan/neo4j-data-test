"""Comprehensive unit & oracle verification tests for the unified `remp` compiler foundation."""
from __future__ import annotations

from pathlib import Path
import sys
import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT.parent
SRC = ROOT / "src"
AGREE = ROOT / "test" / "agree"
MDB_EVAL = WORKSPACE / "MillenniumDB" / "evaluation"

for p in (SRC, AGREE, MDB_EVAL):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from compare import compare_results
from corpus import discover_pairs
from native import read_csv

from remp import (
    AttrRef,
    BinOp,
    BoolLit,
    Cmp,
    EdgeAtom,
    Endpoint,
    IntLit,
    NodeAtom,
    ParamRef,
    RegAssign,
    RegRef,
    RempParseError,
    analyze_parameters,
    build_coverage_matrix,
    compile_automaton,
    d1_exact,
    d2_exact,
    d3_exact,
    d4_exact,
    d5_exact,
    d6_exact,
    d7_exact,
    d8_exact,
    d9_exact,
    d10_exact,
    d11_exact,
    d12_exact,
    evaluate_remp,
    expr_to_str,
    lookup_coverage,
    numeric_contract,
    parse_formula,
    parse_pattern,
    parse_qm_file,
    parse_qm_text,
    parse_remp,
    parse_remp_file,
    solve_ground_constraints,
    unroll_bounded_branches,
    unroll_star_free_branches,
)


MDB_ROOT = WORKSPACE / "MillenniumDB"
DATA_TEST_ROOT = MDB_ROOT / "tests" / "mql" / "test_suites"


# ---------------------------------------------------------------------------
# 1. Parser Tests (All 82 data_test*.mql + All 288 query_suite.py REMPs)
# ---------------------------------------------------------------------------

def test_parse_all_82_data_test_mql_files():
    mql_files = sorted(DATA_TEST_ROOT.glob("data_test*/queries/*.mql"))
    assert len(mql_files) == 82
    for path in mql_files:
        q = parse_remp_file(path)
        assert q.theory in ("INT", "REAL")
        assert q.solver_mode in ("MID", "HEAVY", "LIGHT")
        assert len(q.return_items) >= 1
        auto = compile_automaton(q.pattern)
        assert len(auto.start_transitions) >= 1
        assert len(auto.accept_states) >= 1
        plan = analyze_parameters(auto, q.theory)
        assert plan.eliminated_without_solver is True


def test_parse_all_288_benchmark_query_suite_remps():
    import query_suite

    total = 0
    for profile in ("simple", "complex"):
        for integer_mode in (False, True):
            queries = query_suite.build_constraint_queries(
                query_suite.QUERY_SPECS["pokec"],
                mode="MID",
                integer_mode=integer_mode,
                query_profile=profile,
            )
            for tq in queries:
                full = f"MATCH (N1) =[{tq.query}]=> (?t) RETURN 1 LIMIT 1"
                rq = parse_remp(full)
                assert rq.start == Endpoint("const", "N1")
                assert rq.end == Endpoint("var", "t")
                assert rq.limit == 1
                auto = compile_automaton(rq.pattern)
                assert len(auto.start_transitions) >= 1
                analyze_parameters(auto, rq.theory)
                total += 1
    assert total == 288


def test_parse_register_assignments_and_reverse_arrow():
    updates, guard = parse_formula("??old = ??cur, ??cur = val in ??cur >= ??old and ??cur <= ?p")
    assert updates == (
        RegAssign("old", RegRef("cur")),
        RegAssign("cur", AttrRef("val")),
    )
    assert "cur" in expr_to_str(guard)

    # Reverse arrow `<=[...]=` swaps endpoints and keeps pattern un-inverted (matching MDB query_visitor.cc:1176-1197)
    q = parse_remp("MATCH (P1) <=[DATA_TEST INT MID (person {true})/(:friend {true})/(person {true})]= (P2) RETURN 1")
    assert q.start == Endpoint("const", "P2")
    assert q.end == Endpoint("const", "P1")
    auto = compile_automaton(q.pattern)
    assert len(auto.edge_transitions) == 1
    assert auto.edge_transitions[0].direction == "out"

    with pytest.raises(RempParseError):
        parse_remp("NOT A VALID MQL QUERY")


# ---------------------------------------------------------------------------
# 2. Automaton & Unrolling Tests
# ---------------------------------------------------------------------------

def test_automaton_group_inversion_and_edge_repeat_and_zero_hop():
    # case5: ^((:friend {true})/(person {...})) reverses to (^person)/(^:friend) which is dead at edge parity
    q5 = parse_remp_file(DATA_TEST_ROOT / "data_test_lia" / "queries" / "case5.mql")
    a5 = compile_automaton(q5.pattern)
    assert a5.has_unbounded_loop is True
    assert a5.is_star_free is False
    assert all(et.direction == "out" for et in a5.edge_transitions)
    assert len(unroll_bounded_branches(a5, max_hops=3)) == 2  # 2-hop and 3-hop

    # case3: (:owns {true})+ followed by (vehicle | home)
    q3 = parse_remp_file(DATA_TEST_ROOT / "data_test_lia" / "queries" / "case3.mql")
    a3 = compile_automaton(q3.pattern)
    assert a3.is_star_free is True
    branches3 = unroll_star_free_branches(a3)
    assert len(branches3) == 2
    assert {b.steps[0].node.label for b in branches3} == {"vehicle", "home"}

    # case11: zero-hop (?x) =[(person {true})]=> (?x)
    q11 = parse_remp_file(DATA_TEST_ROOT / "data_test_lia" / "queries" / "case11.mql")
    a11 = compile_automaton(q11.pattern)
    assert a11.accepts_zero_hop is True
    assert a11.is_star_free is True
    branches11 = unroll_star_free_branches(a11)
    assert len(branches11) == 1
    assert branches11[0].num_hops == 0


def test_automaton_pre_guard_and_definedness_preservation():
    pat = parse_pattern("(n {??r = x in 0 * y == 0 and ??r == 5})")
    auto = compile_automaton(pat)
    nt = auto.start_transitions[0]
    assert nt.required_properties == frozenset({"x", "y"})
    assert nt.post_guard != nt.pre_guard
    assert "x" in expr_to_str(nt.pre_guard)


# ---------------------------------------------------------------------------
# 3. Lossless `.qm` Graph Parser Tests
# ---------------------------------------------------------------------------

def test_qm_graph_lossless_and_literal_attr_resolution():
    qm_path = DATA_TEST_ROOT / "data_test_lia" / "data_test_lia.qm"
    g = parse_qm_file(qm_path)
    assert len(g.nodes) == 26
    assert len(g.edges) == 33
    assert len(g.object_edges()) == 17
    assert len(g.literal_attr_edges()) == 16
    assert g.nodes["NAME1"].labels == ()
    assert g.nodes["NAME1"].props["value"] == "Trek Name Node"
    # Virtual literal-attribute-edge resolution without losing the raw edge
    p2_props = g.resolved_node_props("P2")
    assert p2_props["age"] == 22
    assert p2_props["strength"] == 40.3
    assert p2_props["stars"] == 1.88
    assert p2_props["savings"] == 150
    assert p2_props["nick_name"] == "xPx"
    assert any(e.src == "P2" and e.label == "stars" and e.is_literal_attr_edge for e in g.edges)
    # Missing attributes on P5/P6 remain absent
    assert "stars" not in g.resolved_node_props("P5")
    assert "strength" not in g.resolved_node_props("P5")


# ---------------------------------------------------------------------------
# 4. Oracle Verification on All 106 `test/agree` Pairs + Synthetic Edge Cases
# ---------------------------------------------------------------------------

def test_oracle_matches_all_106_agree_cases_against_fixtures():
    pairs = discover_pairs(MDB_ROOT)
    assert len(pairs) == 106
    checked_primary = 0
    for pair in pairs:
        g = parse_qm_file(pair.graph.path)
        q = parse_remp(pair.query.text)
        res = evaluate_remp(g, q)
        assert len(res.rows) >= 1, f"Unexpected empty result on {pair.query_id}"
        fixture = pair.query.path.with_suffix(".csv")
        if pair.graph_role == "primary" and fixture.is_file():
            expected = read_csv(fixture)
            cmp = compare_results(expected, res.to_agree_dict())
            assert cmp["equal"], f"Oracle mismatch vs CSV on {pair.query_id}: {cmp}\nexpected={expected}\ngot={res.to_agree_dict()}"
            checked_primary += 1
    assert checked_primary == 82


def test_oracle_synthetic_edge_cases():
    # 1) WALK vs TRAIL on 1-node self-loop: v / a / v / a / v must be accepted under WALK
    g_loop = parse_qm_text("S :v x:1\nS->S :a\n")
    q_loop = "MATCH (S) =[DATA_TEST INT MID ?e (v {true})/(:a {true})/(v {true})/(:a {true})/(v {true})]=> (S) RETURN ?e"
    r_loop = evaluate_remp(g_loop, q_loop)
    assert r_loop.rows == [["[(S)-[:a]->(S)-[:a]->(S)]"]]

    # 2) Missing attribute with 0 * missing == 0 must evaluate to FALSE (definedness preserved)
    g_miss = parse_qm_text("A :n x:5\nB :n x:5 y:10\n")
    q_zero_null = "MATCH (?u) =[DATA_TEST INT MID (n {0 * y == 0})]=> (?u) RETURN ?u"
    r_zn = evaluate_remp(g_miss, q_zero_null)
    assert r_zn.rows == [["B"]]

    # 3) Post-update guard & simultaneous register swap `(??old, ??cur) <- (??cur, x)`
    g_reg = parse_qm_text(
        "N0 :v x:10\nN1 :v x:15\nN2 :v x:12\n"
        "N0->N1 :e\nN1->N2 :e\n"
    )
    q_reg = (
        "MATCH (N0) =[DATA_TEST INT MID "
        "(v {??cur = x in ??cur == 10})/"
        "(:e {true})/(v {??old = ??cur, ??cur = x in ??cur > ??old})/"
        "(:e {true})/(v {??old = ??cur, ??cur = x in ??cur < ??old})"
        "]=> (?t) RETURN ?t"
    )
    r_reg = evaluate_remp(g_reg, q_reg)
    assert r_reg.rows == [["N2"]]

    # 4) Global existential parameter conflict: locally SAT on each node, globally UNSAT
    g_param = parse_qm_text("A :v x:0\nB :v x:1\nA->B :e\n")
    q_conflict = "MATCH (A) =[DATA_TEST REAL MID (v {?p < x})/(:e {true})/(v {?p > x})]=> (B) RETURN ?p"
    assert evaluate_remp(g_param, q_conflict).rows == []

    # 5) RHS missing attribute policy: MDB (`rhs_missing_fails=True`) rejects; paper (`False`) accepts if unread
    g_rhs = parse_qm_text("A :v\n")
    q_rhs = "MATCH (A) =[DATA_TEST INT MID (v {??r = missing in true})]=> (A) RETURN 1"
    assert evaluate_remp(g_rhs, q_rhs, rhs_missing_fails=True).rows == []
    assert evaluate_remp(g_rhs, q_rhs, rhs_missing_fails=False).rows == [["1"]]

    # 6) Cycle termination with unbounded `+`
    g_cyc = parse_qm_text("A :v x:1\nB :v x:2\nC :v x:3\nA->B :e\nB->A :e\nB->C :e\n")
    q_cyc = "MATCH (A) =[DATA_TEST INT MID (v {true})/((:e {true})/(v {true}))+]=> (?t) RETURN ?t"
    r_cyc = evaluate_remp(g_cyc, q_cyc)
    assert sorted(r[0] for r in r_cyc.rows) == ["A", "B", "C"]


# ---------------------------------------------------------------------------
# 5. QE & Verified D1-D12 Exact Formulas (C1-C7 Regressions)
# ---------------------------------------------------------------------------

def test_qe_c1_through_c7_regressions():
    # C1: D4 R=4, 0->4->8 fails start-drift |8 - 0| <= 4
    assert d4_exact([0, 4, 8], R=4, complex_profile=False) is False
    # C3: D4 single edge 0->0 fails positive lower bound x >= 1 with 2x <= |0 - 0|
    assert d4_exact([0, 0], R=100, complex_profile=False) is False
    assert d4_exact([0, 0], R=100, complex_profile=True) is False
    assert d4_exact([0, 2], R=100, complex_profile=False) is False  # 1-hop needs 2*max_delta <= gap
    assert d4_exact([0, 1, 2], R=100, complex_profile=False) is True  # x=1 witness

    # C4: D5 7-edge chain d_i = 15*i with R=100, S=15, E=100 IS SAT (witness x=5)
    assert d5_exact([15 * i for i in range(8)], R=100, S=15, E=100, complex_profile=False) is True
    assert d5_exact([15 * i for i in range(8)], R=100, S=15, E=100, complex_profile=True) is True
    # D5 zero-hop can be SAT (R=100, E=100, d0=101 -> x=1)
    assert d5_exact([101], R=100, S=15, E=100, complex_profile=False) is True

    # C2: D10 complex slot sequence (1, 1, 2) with values 0->2->1->1 MUST be accepted
    assert d10_exact([0, 2, 1, 1], R=10, slots=(1, 1, 2), complex_profile=True) is True
    # C5: D9 simple (1, 1) -> (2, None) MUST be accepted (b1 not read!)
    assert d9_exact([(1, 1), (2, None)], complex_profile=False) is True
    # C6: D10 simple (1, None) -> (2, None) MUST be accepted (only attr1 needed!)
    assert d10_exact([1, 2], complex_profile=False) is True

    # D1 empty center set (complex zero-hop) is True; simple checks start
    assert d1_exact([(1.0, 2.0)], C=5.0, R=5.0, complex_profile=True) is True
    assert d2_exact([(1.0, 2.0), (2.0, 2.0)], C=5.0) is True
    assert d2_exact([(1.0, 2.0), (1.0, 3.0)], C=5.0) is False
    assert d3_exact([10.0, 20.0], S=10.0, E=5.0, end_indices=[1]) is True
    assert d6_exact([1, 2, 5, 3], Rp=10, Es=5, R=10, E=2, complex_profile=True) is True
    assert d7_exact([(1.0, 2.0), (5.0, 6.0)]) is True
    assert d8_exact([(0.0, 1.0), (2.0, 3.0)]) is False
    assert d8_exact([(0.0, 1.0), (-2.0, 3.0)]) is True
    assert d11_exact([1, 2, 3]) is True
    assert d12_exact([(0, 0), (2, 3)]) is False
    assert d12_exact([(1, 0), (2, 3)]) is True


def test_solve_ground_constraints_int_and_real():
    # Strict integer inequality: ?p > 10 and ?p <= 12 -> tight witness 11
    sol_int = solve_ground_constraints(
        [Cmp(">", ParamRef("p"), IntLit(10)), Cmp("<=", ParamRef("p"), IntLit(12))],
        ["p"],
        "INT",
    )
    assert sol_int == {"p": 11}

    # Unsatisfiable integer open interval: ?p > 10 and ?p < 11
    assert solve_ground_constraints(
        [Cmp(">", ParamRef("p"), IntLit(10)), Cmp("<", ParamRef("p"), IntLit(11))],
        ["p"],
        "INT",
    ) is None

    # Satisfiable real open interval: ?p > 10 and ?p < 11 -> midpoint 10.5
    sol_real = solve_ground_constraints(
        [Cmp(">", ParamRef("p"), IntLit(10)), Cmp("<", ParamRef("p"), IntLit(11))],
        ["p"],
        "REAL",
    )
    assert sol_real == {"p": 10.5}


# ---------------------------------------------------------------------------
# 6. Coverage Matrix & Numeric Contracts (E1 & E4)
# ---------------------------------------------------------------------------

def test_coverage_matrix_and_numeric_contracts():
    matrix = build_coverage_matrix(semantic_mode="intended", gql_max_hops=100)
    assert len(matrix) == 12 * 12 * 2 * 4

    # Star-free templates (3, 7, 8, 9) are exact_unbounded across all 3 target engines
    for tid in (3, 7, 8, 9):
        for backend in ("sqlpgq", "cypher", "gql"):
            rows = lookup_coverage(matrix, template_id=tid, backend=backend)
            assert len(rows) == 24
            assert all(r.status == "exact_unbounded" for r in rows)

    # Unbounded templates on Spanner GQL are explicitly tagged bounded_max_hops
    gql_q6 = lookup_coverage(matrix, template_id=6, backend="gql")
    assert all(r.status == "bounded_max_hops" and r.max_hops == 100 for r in gql_q6)

    # Numeric contracts exist for all backend x domain pairs
    for backend in ("mdb", "cypher", "sqlpgq", "gql"):
        for domain in ("LRA", "LIA", "NRA", "NIA"):
            nc = numeric_contract(backend, domain, semantic_mode="intended")
            assert nc.domain == domain
            assert nc.null_policy


def test_cli_protocol_and_reexports():
    import remp
    from remp.cli import GeneratorProtocolError, handle_protocol_payload

    for sym in ("translate_to_cypher", "compile_sqlpgq", "compile_gql", "compile_iso_gql", "compile_spanner_gql"):
        assert hasattr(remp, sym)

    q5 = (DATA_TEST_ROOT / "data_test_lia" / "queries" / "case5.mql").read_text(encoding="utf-8")
    out_cypher = handle_protocol_payload({"source_query": q5, "target": "cypher"})
    assert out_cypher["query"].strip() and isinstance(out_cypher["params"], dict)
    out_sql = handle_protocol_payload({"source_query": q5, "target": "sqlpgq"})
    assert "GRAPH_TABLE" in out_sql["setup_sql"] and out_sql["query"].strip()
    out_gql = handle_protocol_payload({"source_query": q5, "target": "gql"}, gql_dialect="spanner")
    assert out_gql["query"].strip()
    out_iso = handle_protocol_payload({"source_query": q5, "target": "gql"}, gql_dialect="iso_gql")
    assert out_iso["query"].strip()

    with pytest.raises(GeneratorProtocolError, match="forbidden oracle fields"):
        handle_protocol_payload({"source_query": q5, "target": "cypher", "expected": []})


def test_qe_div_by_zero_propagation_and_disjunctive_params():
    from remp import LogicOp, UnaryOp

    # Inner division/modulo by zero inside outer BinOp/UnaryOp must evaluate to UNSAT (not TypeError)
    div_zero_bin = Cmp("==", BinOp("+", BinOp("/", IntLit(10), IntLit(0)), IntLit(1)), IntLit(1))
    assert solve_ground_constraints([div_zero_bin], [], "INT") is None
    assert solve_ground_constraints([div_zero_bin], [], "REAL") is None

    mod_zero_unary = Cmp("==", UnaryOp("-", BinOp("%", IntLit(10), IntLit(0))), IntLit(0))
    assert solve_ground_constraints([mod_zero_unary], [], "INT") is None

    # Disjunctive parameter constraints: `?p == 1 or ?p == 2` must solve cleanly (not default to 0)
    disj = LogicOp("or", (Cmp("==", ParamRef("p"), IntLit(1)), Cmp("==", ParamRef("p"), IntLit(2))))
    sol = solve_ground_constraints([disj], ["p"], "INT")
    assert sol in ({"p": 1}, {"p": 2})

    # Disjunction combined with bound selecting the second branch:
    # `(?p == 1 or ?p >= 5) and ?p >= 3` -> `?p = 5`
    disj2 = LogicOp("or", (Cmp("==", ParamRef("p"), IntLit(1)), Cmp(">=", ParamRef("p"), IntLit(5))))
    sol2 = solve_ground_constraints([disj2, Cmp(">=", ParamRef("p"), IntLit(3))], ["p"], "INT")
    assert sol2 == {"p": 5}

    # Negated parameter constraint: `not (?p == 0) and ?p >= 0` -> `?p = 1`
    neg_c = UnaryOp("not", Cmp("==", ParamRef("p"), IntLit(0)))
    sol3 = solve_ground_constraints([neg_c, Cmp(">=", ParamRef("p"), IntLit(0))], ["p"], "INT")
    assert sol3 == {"p": 1}

    # End-to-end oracle with disjunctive parameter query
    g = parse_qm_text("A :v x:1\n")
    q = "MATCH (A) =[DATA_TEST INT MID (v {?p == 1 or ?p == 2})]=> (A) RETURN ?p"
    res = evaluate_remp(g, q)
    assert res.rows in ([["1"]], [["2"]])


# ---------------------------------------------------------------------------
# 7. Audit Regressions (CE01, CE02, CE03, CE05, CE06, CE07, CE08, CE11)
# ---------------------------------------------------------------------------

def test_audit_ce01_ce02_ce03_ce11_int_rounding_and_divisibility():
    from remp.ast import (
        IntCeilDiv,
        IntFloorDiv,
        collect_attrs,
        collect_params,
        collect_regs,
        substitute_expr,
    )
    from remp.qe import _eval_ground_value

    # AST helpers for IntCeilDiv / IntFloorDiv
    c_expr = IntCeilDiv(BinOp("+", AttrRef("x"), RegRef("r")), ParamRef("d"))
    f_expr = IntFloorDiv(AttrRef("y"), IntLit(2))
    assert collect_attrs(c_expr) == frozenset({"x"})
    assert collect_regs(c_expr) == frozenset({"r"})
    assert collect_params(c_expr) == frozenset({"d"})
    assert collect_attrs(f_expr) == frozenset({"y"})
    sub_c = substitute_expr(c_expr, attrs={"x": IntLit(3)}, regs={"r": IntLit(2)}, params={"d": IntLit(2)})
    assert sub_c == IntCeilDiv(BinOp("+", IntLit(3), IntLit(2)), IntLit(2))
    assert expr_to_str(IntCeilDiv(IntLit(1), IntLit(2))) == "ceil_div(1, 2)"
    assert expr_to_str(IntFloorDiv(IntLit(1), IntLit(2))) == "floor_div(1, 2)"

    # Exact integer arithmetic evaluation (positive, zero, negative numerators, div-by-zero)
    assert _eval_ground_value(IntCeilDiv(IntLit(1), IntLit(2)), {}, "INT") == 1
    assert _eval_ground_value(IntCeilDiv(IntLit(2), IntLit(2)), {}, "INT") == 1
    assert _eval_ground_value(IntCeilDiv(IntLit(-1), IntLit(2)), {}, "INT") == 0
    assert _eval_ground_value(IntCeilDiv(IntLit(-3), IntLit(2)), {}, "INT") == -1
    assert _eval_ground_value(IntFloorDiv(IntLit(1), IntLit(2)), {}, "INT") == 0
    assert _eval_ground_value(IntFloorDiv(IntLit(-1), IntLit(2)), {}, "INT") == -1
    assert _eval_ground_value(IntFloorDiv(IntLit(-2), IntLit(2)), {}, "INT") == -1
    assert _eval_ground_value(IntCeilDiv(IntLit(1), IntLit(0)), {}, "INT") is None
    assert _eval_ground_value(IntFloorDiv(IntLit(1), IntLit(0)), {}, "INT") is None

    # CE01: 2 * ?p >= 1 and ?p <= 0 -> UNSAT; lower bound is IntCeilDiv(1, 2), strict=False
    g_ce01 = parse_qm_text("N0 :AuditN\n")
    q_ce01 = parse_remp("MATCH (N0) =[DATA_TEST INT MID (AuditN {2 * ?p >= 1 and ?p <= 0})]=> (?end) RETURN ?end")
    plan_ce01 = analyze_parameters(compile_automaton(q_ce01.pattern), "INT")
    p_spec = plan_ce01.params["p"]
    assert len(p_spec.lower_bounds) == 1
    assert p_spec.lower_bounds[0].expr == IntCeilDiv(IntLit(1), IntLit(2))
    assert p_spec.lower_bounds[0].strict is False
    assert evaluate_remp(g_ce01, q_ce01).rows == []

    # Strict > and < and negative coefficients in INT
    q_strict = parse_remp(
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {2 * ?a > 1 and 2 * ?b <= 1 and 2 * ?c < 1 and -2 * ?d <= -1 and -2 * ?e >= 1})]=> (?end) RETURN ?end"
    )
    plan_s = analyze_parameters(compile_automaton(q_strict.pattern), "INT")
    # 2 * ?a > 1 -> ?a >= floor_div(1, 2) + 1 (strict=False)
    assert plan_s.params["a"].lower_bounds[0].expr == BinOp("+", IntFloorDiv(IntLit(1), IntLit(2)), IntLit(1))
    assert plan_s.params["a"].lower_bounds[0].strict is False
    # 2 * ?b <= 1 -> ?b <= floor_div(1, 2) (strict=False)
    assert plan_s.params["b"].upper_bounds[0].expr == IntFloorDiv(IntLit(1), IntLit(2))
    assert plan_s.params["b"].upper_bounds[0].strict is False
    # 2 * ?c < 1 -> ?c <= ceil_div(1, 2) - 1 (strict=False)
    assert plan_s.params["c"].upper_bounds[0].expr == BinOp("-", IntCeilDiv(IntLit(1), IntLit(2)), IntLit(1))
    assert plan_s.params["c"].upper_bounds[0].strict is False
    # -2 * ?d <= -1 -> 2 * ?d >= 1 -> ?d >= ceil_div(1, 2) (positive denominator 2!)
    assert plan_s.params["d"].lower_bounds[0].expr == IntCeilDiv(IntLit(1), IntLit(2))
    assert plan_s.params["d"].lower_bounds[0].strict is False
    # -2 * ?e >= 1 -> 2 * ?e <= -1 -> ?e <= floor_div(-1, 2) (positive denominator 2!)
    assert plan_s.params["e"].upper_bounds[0].expr == IntFloorDiv(IntLit(-1), IntLit(2))
    assert plan_s.params["e"].upper_bounds[0].strict is False

    # CE02: loop with 2 * ?p >= 1 and ?p <= 0 -> UNSAT
    g_ce02 = parse_qm_text("N0 :AuditN\nN1 :AuditN\nN0->N1 :a\n")
    q_ce02 = "MATCH (N0) =[DATA_TEST INT MID (AuditN {true})/((:a {true})/(AuditN {2 * ?p >= 1 and ?p <= 0}))+]=> (?end) RETURN ?end"
    assert evaluate_remp(g_ce02, q_ce02).rows == []

    # CE03: 2 * ?p == 1 must retain divisibility/original equality check and return []
    q_ce03 = parse_remp("MATCH (N0) =[DATA_TEST INT MID (AuditN {2 * ?p == 1})]=> (?end) RETURN ?end")
    plan_ce03 = analyze_parameters(compile_automaton(q_ce03.pattern), "INT")
    assert plan_ce03.params["p"].kind == "equality"
    assert len(plan_ce03.params["p"].extra_constraints) >= 1
    assert evaluate_remp(g_ce01, q_ce03).rows == []
    # Positive control: 2 * ?p == 2 -> SAT
    q_ce03_sat = parse_remp("MATCH (N0) =[DATA_TEST INT MID (AuditN {2 * ?p == 2})]=> (?end) RETURN ?end")
    assert evaluate_remp(g_ce01, q_ce03_sat).rows == [["N0"]]

    # CE11: register + 2 * ?p >= 1 and ?p <= 0 -> UNSAT
    g_ce11 = parse_qm_text("N0 :N a:5\nN1 :N a:5\nN0->N1 :e\n")
    q_ce11 = (
        "MATCH (N0) =[DATA_TEST INT MID ?w "
        "(N {??r = a})/((:e {true})/(N {a == ??r and 2 * ?p >= 1 and ?p <= 0}))+"
        "]=> (N1) RETURN 1"
    )
    assert evaluate_remp(g_ce11, q_ce11).rows == []


def test_audit_ce05_exact_binary64_float_formatting():
    from remp.ast import FloatLit

    val = 1.0000000000000002
    assert expr_to_str(FloatLit(val)) == "1.0000000000000002"

    g_ce05_false = parse_qm_text("N0 :AuditN a:1\n")
    q_ce05 = "MATCH (N0) =[DATA_TEST REAL MID (AuditN {a == 1.0000000000000002})]=> (?end) RETURN ?end"
    assert evaluate_remp(g_ce05_false, q_ce05).rows == []

    g_ce05_true = parse_qm_text("N0 :AuditN a:1.0000000000000002\n")
    assert evaluate_remp(g_ce05_true, q_ce05).rows == [["N0"]]


def test_audit_ce06_outer_where_and_unparsed_clauses():
    g = parse_qm_text("N0 :AuditN\nN1 :AuditN\nN0->N1 :a\n")

    # CE06: outer WHERE 1 == 0 must be parsed and evaluated to []
    q_ce06 = parse_remp("MATCH (N0) =[DATA_TEST INT MID (AuditN {true})]=> (?end) WHERE 1 == 0 RETURN ?end")
    assert q_ce06.outer_where == Cmp("==", IntLit(1), IntLit(0))
    assert evaluate_remp(g, q_ce06).rows == []

    # Outer WHERE referencing endpoint variable
    q_where_ep = parse_remp(
        'MATCH (N0) =[DATA_TEST INT MID (AuditN {true})/((:a {true})/(AuditN {true}))*]=> (?end) WHERE ?end != "N0" RETURN ?end'
    )
    assert evaluate_remp(g, q_where_ep).rows == [["N1"]]

    # Unrecognized / unsupported clauses MUST loudly raise RempParseError
    bad_queries = [
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {true})]=> (?end) OPTIONAL MATCH (?end)-[:a]->(?z) RETURN ?end",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {true})]=> (?end) RETURN ?end ORDER BY ?end",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {true})]=> (?end) RETURN ?end GROUP BY ?end",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {true})]=> (?end) RETURN ?end LIMIT 1 OFFSET 1",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {true})]=> (?end) WHERE 1 == 1 GROUP BY ?end RETURN ?end",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {true})]=> (?end) RETURN DISTINCT ?end",
        "EXTRA MATCH (N0) =[DATA_TEST INT MID (AuditN {true})]=> (?end) RETURN ?end",
    ]
    for bad in bad_queries:
        with pytest.raises(RempParseError):
            parse_remp(bad)


def test_audit_ce07_ce08_reverse_match_arrow():
    # Graph has only N0 -> N1 (:a)
    g_fwd = parse_qm_text("N0 :AuditN\nN1 :AuditN\nN0->N1 :a\n")
    # Graph has N1 -> N0 (:a)
    g_rev = parse_qm_text("N0 :AuditN\nN1 :AuditN\nN1->N0 :a\n")

    # CE07: (N0) <=[... :a ...]= (N1) searches from N1 along forward :a to N0
    q_ce07 = parse_remp("MATCH (N0) <=[DATA_TEST INT MID (AuditN {true})/(:a {true})/(AuditN {true})]= (N1) RETURN 1")
    assert q_ce07.start == Endpoint("const", "N1")
    assert q_ce07.end == Endpoint("const", "N0")
    assert evaluate_remp(g_fwd, q_ce07).rows == []
    assert evaluate_remp(g_rev, q_ce07).rows == [["1"]]

    # CE08: reverse arrow with loop `+`
    q_ce08 = parse_remp("MATCH (N0) <=[DATA_TEST INT MID (AuditN {true})/((:a {true})/(AuditN {true}))+]= (N1) RETURN 1")
    assert q_ce08.start == Endpoint("const", "N1")
    assert q_ce08.end == Endpoint("const", "N0")
    assert evaluate_remp(g_fwd, q_ce08).rows == []
    assert evaluate_remp(g_rev, q_ce08).rows == [["1"]]


def test_astra62_outer_where_float_and_numeric_boundaries():
    from fractions import Fraction

    g = parse_qm_text("N0 :people\n")

    # Blocker 3: outer WHERE float comparison under DATA_TEST INT must NOT truncate 1.5 to 1
    q_b3 = parse_remp(
        "MATCH (?s) =[DATA_TEST INT MID (people {true})]=> (?to) WHERE 1.5 == 1.0 RETURN 1 LIMIT 1"
    )
    assert evaluate_remp(g, q_b3).rows == []
    q_b3_true = parse_remp(
        "MATCH (?s) =[DATA_TEST INT MID (people {true})]=> (?to) WHERE 1.0 == 1 RETURN 1 LIMIT 1"
    )
    assert evaluate_remp(g, q_b3_true).rows == [["1"]]

    # Blocker 4: multi-!= empty integer domain in both orders
    q_b4_a = parse_remp(
        "MATCH (N0) =[DATA_TEST INT MID (people {?p >= 0 and ?p <= 1 and ?p != 1 and ?p != 0})]=> (?to) RETURN ?p"
    )
    q_b4_b = parse_remp(
        "MATCH (N0) =[DATA_TEST INT MID (people {?p >= 0 and ?p <= 1 and ?p != 0 and ?p != 1})]=> (?to) RETURN ?p"
    )
    assert evaluate_remp(g, q_b4_a).rows == []
    assert evaluate_remp(g, q_b4_b).rows == []

    # High 2: INT64_MAX ceil division & REAL -2^53 strict bound
    q_h2_int = parse_remp(
        "MATCH (N0) =[DATA_TEST INT MID (people {2 * ?p >= 9223372036854775807})]=> (?to) RETURN ?p"
    )
    res_h2_int = evaluate_remp(g, q_h2_int)
    assert len(res_h2_int.rows) == 1
    assert int(res_h2_int.rows[0][0]) * 2 >= 9223372036854775807

    q_h2_real = parse_remp(
        "MATCH (N0) =[DATA_TEST REAL MID (people {?p < -9007199254740992.0})]=> (?to) RETURN ?p"
    )
    res_h2_real = evaluate_remp(g, q_h2_real)
    assert len(res_h2_real.rows) == 1
    assert Fraction(res_h2_real.rows[0][0]) < Fraction(-9007199254740992)

    # High 3: zero-hop var-end on isolated node
    q_h3 = parse_remp("MATCH (N0) =[DATA_TEST INT MID (people {true})]=> (?to) RETURN ?to")
    assert evaluate_remp(g, q_h3).rows == [["N0"]]
