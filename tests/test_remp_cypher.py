"""Unit and live Neo4j 5.26 integration tests for `remp.cypher`, `cypher_executor`, and legacy Cypher refactor."""
from __future__ import annotations

import glob
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT.parent
SRC = ROOT / "src"
AGREE = ROOT / "test" / "agree"
MDB_ROOT = WORKSPACE / "MillenniumDB"
DATA_TEST_ROOT = MDB_ROOT / "tests" / "mql" / "test_suites"
EXECUTOR_SCRIPT = SRC / "remp" / "executors" / "cypher_executor.py"

for p in (SRC, AGREE):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from compare import compare_results
from corpus import discover_pairs
from native import read_csv

from millennium_queries import source_specs
from millennium_unbounded_cypher import (
    STAR_FREE_TEMPLATES,
    cypher_equivalence_metadata,
    unbounded_cypher,
)
from remp.cypher import CypherTranslation, translate_to_cypher
from remp.executors.cypher_executor import CypherExecutor, _is_wipe_allowed
from remp.oracle import evaluate_remp
from remp.qm_graph import parse_qm_file, parse_qm_text


_FORBIDDEN_WRITE_RE = re.compile(
    r"\b(?:CREATE|MERGE|SET|DELETE|DETACH|REMOVE|DROP|LOAD\s+CSV|APOC\.)\b",
    re.IGNORECASE,
)


@pytest.fixture(scope="module")
def neo4j_executor():
    with CypherExecutor() as ex:
        yield ex


def _run_live_vs_oracle(
    executor: CypherExecutor,
    qm_text: str,
    mql_query: str,
    *,
    allow_implicit_node_on_edge_repeat: bool = False,
) -> tuple[dict, dict, CypherTranslation]:
    graph = parse_qm_text(qm_text, name="synthetic")
    tr = translate_to_cypher(
        mql_query,
        allow_implicit_node_on_edge_repeat=allow_implicit_node_on_edge_repeat,
    )
    assert not _FORBIDDEN_WRITE_RE.search(tr.query), f"Forbidden write/APOC in query:\n{tr.query}"
    executor.ensure_graph(graph, graph_sha256=graph.source_sha256)
    actual = executor.execute_query(tr.query, params=tr.params)
    expected = evaluate_remp(graph, mql_query).to_agree_dict()
    return expected, actual, tr


# ---------------------------------------------------------------------------
# 1. Static Compiler Purity & Safety Tests
# ---------------------------------------------------------------------------

def test_all_82_mql_compile_to_pure_readonly_cypher_without_hop_caps():
    mql_files = sorted(DATA_TEST_ROOT.glob("data_test*/queries/*.mql"))
    assert len(mql_files) == 82
    for path in mql_files:
        tr = translate_to_cypher(path.read_text(encoding="utf-8"))
        assert isinstance(tr, CypherTranslation)
        assert tr.query.strip()
        assert tr.columns
        assert tr.equivalence_class == "exact_unbounded"
        assert not _FORBIDDEN_WRITE_RE.search(tr.query), f"Write/APOC detected in {path}:\n{tr.query}"
        assert "100" not in tr.query or "100" in path.read_text(encoding="utf-8")
        assert "*1.." not in tr.query and "*0.." not in tr.query
        if tr.strategy == "unbounded_reduce_closure":
            assert "reduce(" in tr.query
            assert "_nodeCount" in tr.query


def test_executor_wipe_safety_guard():
    assert _is_wipe_allowed("bolt://127.0.0.1:17687", allow_wipe_env="") is True
    assert _is_wipe_allowed("bolt://localhost:17687", allow_wipe_env="") is True
    assert _is_wipe_allowed("bolt://127.0.0.1:7687", allow_wipe_env="") is False
    assert _is_wipe_allowed("bolt://prod.example.com:17687", allow_wipe_env="") is False
    assert _is_wipe_allowed("bolt://127.0.0.1:7687", allow_wipe_env="1") is True


def test_executor_rejects_forbidden_oracle_fields(neo4j_executor: CypherExecutor):
    qm_path = DATA_TEST_ROOT / "data_test_lia" / "data_test_lia.qm"
    for bad_key in ("expected", "expected_csv", "mdb_result", "millennium_result", "oracle"):
        payload = {
            "target": "cypher",
            "query": "RETURN 1 AS ok",
            "graph_path": str(qm_path),
            bad_key: [],
        }
        with pytest.raises(ValueError, match="Forbidden oracle fields"):
            neo4j_executor.execute_request(payload)


# ---------------------------------------------------------------------------
# 2. All 106/106 `test/agree` Cases Executed LIVE on Neo4j 5.26
# ---------------------------------------------------------------------------

def test_live_neo4j_matches_all_106_agree_cases(neo4j_executor: CypherExecutor):
    pairs = discover_pairs(MDB_ROOT)
    assert len(pairs) == 106

    # Locate latest fixed MDB baseline if present on disk
    baseline_dirs = sorted(glob.glob("/tmp/agree-baseline-fixed-*"))
    baseline_root = Path(baseline_dirs[-1]) if baseline_dirs else None

    checked_mdb_baseline = 0
    checked_primary_csv = 0
    for pair in pairs:
        tr = translate_to_cypher(pair.query.text)
        assert not _FORBIDDEN_WRITE_RE.search(tr.query)

        graph = parse_qm_file(pair.graph.path)
        neo4j_executor.ensure_graph(graph, graph_sha256=pair.graph.source_sha256)
        actual = neo4j_executor.execute_query(tr.query, params=tr.params)
        assert actual["target"] == "cypher"
        assert actual["engine"].startswith("Neo4j 5.26")
        assert actual["columns"] == tr.columns

        # 1) Compare against independent formal oracle
        oracle_res = evaluate_remp(graph, pair.query.text).to_agree_dict()
        cmp_oracle = compare_results(oracle_res, actual)
        assert cmp_oracle["equal"], (
            f"Neo4j mismatch vs oracle on {pair.query_id} ({pair.graph.name}): {cmp_oracle}\n"
            f"oracle={oracle_res}\nactual={actual}\nquery=\n{tr.query}"
        )

        # 2) Compare against primary CSV fixture
        fixture = pair.query.path.with_suffix(".csv")
        if pair.graph_role == "primary" and fixture.is_file():
            expected_csv = read_csv(fixture)
            cmp_csv = compare_results(expected_csv, actual)
            assert cmp_csv["equal"], (
                f"Neo4j mismatch vs CSV on {pair.query_id}: {cmp_csv}\n"
                f"csv={expected_csv}\nactual={actual}"
            )
            checked_primary_csv += 1

        # 3) Compare against live fixed MillenniumDB baseline JSON when available
        if baseline_root is not None:
            case_rel = Path(pair.query_id).relative_to(pair.suite).with_suffix("")
            mdb_json_path = baseline_root / "cases" / pair.suite / pair.graph.name / case_rel / "mdb.json"
            if mdb_json_path.is_file():
                mdb_res = json.loads(mdb_json_path.read_text(encoding="utf-8"))
                cmp_mdb = compare_results(mdb_res, actual)
                assert cmp_mdb["equal"], (
                    f"Neo4j mismatch vs live MDB on {pair.query_id} ({pair.graph.name}): {cmp_mdb}\n"
                    f"mdb={mdb_res}\nactual={actual}\nquery=\n{tr.query}"
                )
                checked_mdb_baseline += 1

    assert checked_primary_csv == 82
    if baseline_root is not None:
        assert checked_mdb_baseline == 106


def test_executor_cli_protocol_and_sha256_caching(neo4j_executor: CypherExecutor):
    qm_path = DATA_TEST_ROOT / "data_test_lia" / "data_test_lia.qm"
    graph = parse_qm_file(qm_path)

    # Force reload once, then confirm subsequent identical SHA skips wipe/reload
    assert neo4j_executor.ensure_graph(graph, force_reload=True) is True
    assert neo4j_executor.ensure_graph(graph, force_reload=False) is False

    # Test exact `test/agree` stdin/stdout JSON subprocess protocol on star-free & unbounded cases
    for rel in (
        "data_test_lia/queries/case4.mql",
        "data_test_lia/queries/case5.mql",
        "data_test_lia/queries/case10.mql",
        "data_test_lra/queries/case10.mql",
        "data_test_naive/queries/case4.mql",
    ):
        q_path = DATA_TEST_ROOT / rel
        src_query = q_path.read_text(encoding="utf-8")
        tr = translate_to_cypher(src_query)
        payload = {
            "case_id": rel,
            "source_query": src_query,
            "query_path": str(q_path),
            "graph_path": str(qm_path),
            "source_sha256": "test_src_sha",
            "graph_sha256": graph.source_sha256,
            "target": "cypher",
            "query": tr.query,
            "params": tr.params,
        }
        proc = subprocess.run(
            [sys.executable, str(EXECUTOR_SCRIPT)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, f"CLI failed on {rel}: stderr={proc.stderr}"
        out = json.loads(proc.stdout)
        assert out["target"] == "cypher"
        assert out["engine"].startswith("Neo4j 5.26")
        expected = evaluate_remp(graph, src_query).to_agree_dict()
        cmp = compare_results(expected, out)
        assert cmp["equal"], f"CLI mismatch on {rel}: {cmp}"


# ---------------------------------------------------------------------------
# 3. Synthetic Live Edge Cases on Neo4j 5.26 vs Independent `remp.oracle`
# ---------------------------------------------------------------------------

def test_live_synthetic_walk_repeated_edges_on_self_loop(neo4j_executor: CypherExecutor):
    # Proves separate single-hop MATCH clauses allow reusing the SAME edge twice (WALK != TRAIL!)
    qm = "S :v x:1\nS->S :a\n"
    mql = "MATCH (S) =[DATA_TEST INT MID ?e (v {true})/(:a {true})/(v {true})/(:a {true})/(v {true})]=> (S) RETURN ?e"
    exp, act, tr = _run_live_vs_oracle(neo4j_executor, qm, mql)
    assert tr.strategy == "star_free_walk_match"
    assert compare_results(exp, act)["equal"]
    assert act["rows"] == [["[(S)-[:a]->(S)-[:a]->(S)]"]]


def test_live_synthetic_zero_hop_star_free_and_unbounded_star(neo4j_executor: CypherExecutor):
    qm = "A :v x:10\nB :v x:3\nA->B :e\n"
    # Star-free zero-hop with guard
    mql0 = "MATCH (?u) =[DATA_TEST INT MID ?p (v {x > 5})]=> (?u) RETURN ?u, ?p"
    exp0, act0, _ = _run_live_vs_oracle(neo4j_executor, qm, mql0)
    assert compare_results(exp0, act0)["equal"]
    assert act0["rows"] == [["A", "[(A)]"]]

    # Unbounded Kleene star `*` accepting zero-hop AND multi-hop
    mql_star = "MATCH (A) =[DATA_TEST INT MID ?p (v {true})/((:e {true})/(v {true}))*]=> (?t) RETURN ?t, ?p"
    exp_s, act_s, tr_s = _run_live_vs_oracle(neo4j_executor, qm, mql_star)
    assert tr_s.strategy == "unbounded_reduce_closure"
    assert compare_results(exp_s, act_s)["equal"]
    assert sorted(r[0] for r in act_s["rows"]) == ["A", "B"]


def test_live_synthetic_cycles_and_long_chain_without_hop_cap(neo4j_executor: CypherExecutor):
    # Cycle termination (A <-> B -> C)
    qm_cyc = "A :v x:1\nB :v x:2\nC :v x:3\nA->B :e\nB->A :e\nB->C :e\n"
    mql_cyc = "MATCH (A) =[DATA_TEST INT MID ?p (v {true})/((:e {true})/(v {true}))+]=> (?t) RETURN ?t, ?p"
    exp_c, act_c, _ = _run_live_vs_oracle(neo4j_executor, qm_cyc, mql_cyc)
    assert compare_results(exp_c, act_c)["equal"]
    assert sorted(r[0] for r in act_c["rows"]) == ["A", "B", "C"]

    # 25-hop chain proving zero hardcoded hop cap (graph-derived round bound traverses full chain!)
    chain_lines = [f"N{i} :v x:{i}" for i in range(26)] + [f"N{i}->N{i+1} :e" for i in range(25)]
    qm_chain = "\n".join(chain_lines) + "\n"
    mql_chain = "MATCH (N0) =[DATA_TEST INT MID (v {?p >= x})/((:e {true})/(v {?p >= x}))+]=> (N25) RETURN ?p"
    exp_ch, act_ch, tr_ch = _run_live_vs_oracle(neo4j_executor, qm_chain, mql_chain)
    assert tr_ch.strategy == "unbounded_reduce_closure"
    assert compare_results(exp_ch, act_ch)["equal"]
    assert act_ch["rows"] == [[25]]


def test_live_synthetic_missing_attrs_and_definedness_preservation(neo4j_executor: CypherExecutor):
    # `0 * y == 0` MUST evaluate to FALSE when `y` is missing!
    qm = "A :n x:5\nB :n x:5 y:10\n"
    mql = "MATCH (?u) =[DATA_TEST INT MID (n {0 * y == 0})]=> (?u) RETURN ?u"
    exp, act, _ = _run_live_vs_oracle(neo4j_executor, qm, mql)
    assert compare_results(exp, act)["equal"]
    assert act["rows"] == [["B"]]


def test_live_synthetic_simultaneous_register_updates_star_free_and_unbounded(neo4j_executor: CypherExecutor):
    # 1) Star-free simultaneous swap `(??old, ??cur) <- (??cur, x)` + post-update guard
    qm1 = "N0 :v x:10\nN1 :v x:15\nN2 :v x:12\nN0->N1 :e\nN1->N2 :e\n"
    mql1 = (
        "MATCH (N0) =[DATA_TEST INT MID "
        "(v {??cur = x in ??cur == 10})/"
        "(:e {true})/(v {??old = ??cur, ??cur = x in ??cur > ??old})/"
        "(:e {true})/(v {??old = ??cur, ??cur = x in ??cur < ??old})"
        "]=> (?t) RETURN ?t"
    )
    exp1, act1, _ = _run_live_vs_oracle(neo4j_executor, qm1, mql1)
    assert compare_results(exp1, act1)["equal"]
    assert act1["rows"] == [["N2"]]

    # 2) Unbounded `+` with strictly increasing simultaneous register updates (trap edge 10 -> 5 rejected!)
    qm2 = (
        "N0 :v x:10\nN1 :v x:20\nN2 :v x:30\nN3 :v x:5\nN4 :v x:25\n"
        "N0->N1 :e\nN1->N2 :e\nN0->N3 :e\nN3->N4 :e\n"
    )
    mql2 = (
        "MATCH (N0) =[DATA_TEST INT MID ?p "
        "(v {??cur = x in true})/"
        "((:e {true})/(v {??old = ??cur, ??cur = x in ??cur > ??old}))+"
        "]=> (?t) RETURN ?t, ?p"
    )
    exp2, act2, tr2 = _run_live_vs_oracle(neo4j_executor, qm2, mql2)
    assert tr2.strategy == "unbounded_reduce_closure"
    assert compare_results(exp2, act2)["equal"]
    assert sorted(r[0] for r in act2["rows"]) == ["N1", "N2"]


def test_live_synthetic_global_param_conflict_and_interval_bounds(neo4j_executor: CypherExecutor):
    # 1) Locally SAT on each node, globally UNSAT on path
    qm1 = "A :v x:0\nB :v x:1\nA->B :e\n"
    mql1 = "MATCH (A) =[DATA_TEST REAL MID (v {?p < x})/(:e {true})/(v {?p > x})]=> (B) RETURN ?p"
    exp1, act1, _ = _run_live_vs_oracle(neo4j_executor, qm1, mql1)
    assert compare_results(exp1, act1)["equal"]
    assert act1["rows"] == []

    # 2) Unbounded global interval parameter: x=0->1->2->3 with `x - 1 <= ?p <= x + 1`
    # Global intersection non-empty for N1 (p=0), N2 (p=1), EMPTY for N3!
    qm2 = "N0 :v x:0\nN1 :v x:1\nN2 :v x:2\nN3 :v x:3\nN0->N1 :e\nN1->N2 :e\nN2->N3 :e\n"
    mql2 = (
        "MATCH (N0) =[DATA_TEST REAL MID "
        "(v {?p >= x - 1 and ?p <= x + 1})/"
        "((:e {true})/(v {?p >= x - 1 and ?p <= x + 1}))+"
        "]=> (?t) RETURN ?t"
    )
    exp2, act2, tr2 = _run_live_vs_oracle(neo4j_executor, qm2, mql2)
    assert tr2.strategy == "unbounded_reduce_closure"
    assert compare_results(exp2, act2)["equal"]
    assert sorted(r[0] for r in act2["rows"]) == ["N1", "N2"]

    # 3) INT vs REAL open interval: `?p > 10 and ?p < 11` is UNSAT in INT, SAT (10.5) in REAL
    qm3 = "A :v x:10\nB :v x:11\nA->B :e\n"
    mql_int = "MATCH (A) =[DATA_TEST INT MID (v {?p > x})/(:e {true})/(v {?p < x})]=> (B) RETURN ?p"
    mql_real = "MATCH (A) =[DATA_TEST REAL MID (v {?p > x})/(:e {true})/(v {?p < x})]=> (B) RETURN ?p"
    exp_i, act_i, _ = _run_live_vs_oracle(neo4j_executor, qm3, mql_int)
    exp_r, act_r, _ = _run_live_vs_oracle(neo4j_executor, qm3, mql_real)
    assert compare_results(exp_i, act_i)["equal"] and act_i["rows"] == []
    assert compare_results(exp_r, act_r)["equal"] and act_r["rows"] == [[10.5]]


def test_live_synthetic_negative_modulo_and_unlabeled_implicit_edge_plus(neo4j_executor: CypherExecutor):
    # Negative modulo matching Python/Z3 Euclidean semantics
    qm_mod = "A :v age:-5\nB :v age:-1\nC :v age:7\n"
    mql_mod = "MATCH (?u) =[DATA_TEST INT MID (v {age % 5 == 0})]=> (?u) RETURN ?u"
    exp_m, act_m, _ = _run_live_vs_oracle(neo4j_executor, qm_mod, mql_mod)
    assert compare_results(exp_m, act_m)["equal"]
    assert act_m["rows"] == [["A"]]

    # Unbounded edge-only `+` traversing an unlabeled intermediate node (`:__Node`)
    qm_unlbl = "A :src\nMID value:\"unlabeled\"\nC :dst\nA->MID :go\nMID->C :go\n"
    mql_unlbl = "MATCH (A) =[DATA_TEST INT MID (src {true})/(:go {true})+/(dst {true})]=> (?t) RETURN ?t"
    tr = translate_to_cypher(mql_unlbl, allow_implicit_node_on_edge_repeat=True)
    assert tr.strategy == "unbounded_reduce_closure"
    g = parse_qm_text(qm_unlbl, name="unlabeled_mid")
    neo4j_executor.ensure_graph(g, graph_sha256=g.source_sha256)
    res = neo4j_executor.execute_query(tr.query, params=tr.params)
    assert res["rows"] == [["C"]]


def test_live_synthetic_neq_param_bounds_int_and_real(neo4j_executor: CypherExecutor):
    qm = "A :v x:10\nB :v x:20\nA->B :e\n"

    # 1) Lower-bounded + != at boundary: `?p >= 10 and ?p != 10` -> SAT (shifts witness to 11)
    mql_lb = "MATCH (A) =[DATA_TEST INT MID (v {?p >= x and ?p != x})]=> (A) RETURN ?p"
    exp_lb, act_lb, _ = _run_live_vs_oracle(neo4j_executor, qm, mql_lb)
    assert len(act_lb["rows"]) == 1 and act_lb["rows"][0][0] == 11
    assert compare_results(exp_lb, act_lb)["equal"]

    # 2) Upper-bounded + != at boundary: `?p <= 10 and ?p != 10` -> SAT (shifts witness to 9)
    mql_ub = "MATCH (A) =[DATA_TEST INT MID (v {?p <= x and ?p != x})]=> (A) RETURN ?p"
    exp_ub, act_ub, _ = _run_live_vs_oracle(neo4j_executor, qm, mql_ub)
    assert len(act_ub["rows"]) == 1 and act_ub["rows"][0][0] == 9
    assert compare_results(exp_ub, act_ub)["equal"]

    # 3) Singleton interval excluded: `?p >= 20 and ?p <= 20 and ?p != 20` -> UNSAT (both INT and REAL)
    for theory in ("INT", "REAL"):
        mql_unsat = f"MATCH (B) =[DATA_TEST {theory} MID (v {{?p >= x and ?p <= x and ?p != x}})]=> (B) RETURN ?p"
        exp_u, act_u, _ = _run_live_vs_oracle(neo4j_executor, qm, mql_unsat)
        assert act_u["rows"] == []
        assert compare_results(exp_u, act_u)["equal"]

    # 4) Interval [10, 20] excluding lower endpoint 10 -> SAT with witness 11 (INT) / interior (REAL)
    mql_int_iv = "MATCH (A) =[DATA_TEST INT MID (v {?p >= x and ?p != x})/(:e {true})/(v {?p <= x})]=> (B) RETURN ?p"
    exp_iv, act_iv, _ = _run_live_vs_oracle(neo4j_executor, qm, mql_int_iv)
    assert act_iv["rows"] == [[11]]
    assert compare_results(exp_iv, act_iv)["equal"]

    # 5) REAL [10, 11] excluding BOTH endpoints 10 and 11 -> SAT in REAL (interior point), UNSAT in INT
    qm2 = "A :v x:10\nB :v x:11\nA->B :e\n"
    mql_both_int = "MATCH (A) =[DATA_TEST INT MID (v {?p >= x and ?p != x})/(:e {true})/(v {?p <= x and ?p != x})]=> (B) RETURN ?p"
    mql_both_real = "MATCH (A) =[DATA_TEST REAL MID (v {?p >= x and ?p != x})/(:e {true})/(v {?p <= x and ?p != x})]=> (B) RETURN ?p"
    exp_bi, act_bi, _ = _run_live_vs_oracle(neo4j_executor, qm2, mql_both_int)
    assert act_bi["rows"] == [] and compare_results(exp_bi, act_bi)["equal"]
    _, act_br, _ = _run_live_vs_oracle(neo4j_executor, qm2, mql_both_real)
    assert len(act_br["rows"]) == 1 and 10.0 < float(act_br["rows"][0][0]) < 11.0


def test_live_synthetic_reduce_div_by_zero_and_same_step_dynamic_eq(neo4j_executor: CypherExecutor):
    # 1) Unbounded reduce() with zero divisor in dynamic register update & guard MUST NOT throw ArithmeticException!
    qm_div = (
        "N0 :v x:10 d:2\n"
        "N1 :v x:10 d:0\n"
        "N2 :v x:10 d:5\n"
        "N0->N1 :e\nN0->N2 :e\nN2->N1 :e\n"
    )
    mql_div = (
        "MATCH (N0) =[DATA_TEST INT MID "
        "(v {??r = x / d in ??r == 5})/"
        "((:e {true})/(v {??q = x / d in ??q > 0 and x % d == 0}))+"
        "]=> (?t) RETURN ?t"
    )
    exp_d, act_d, tr_d = _run_live_vs_oracle(neo4j_executor, qm_div, mql_div)
    assert tr_d.strategy == "unbounded_reduce_closure"
    assert compare_results(exp_d, act_d)["equal"]
    assert act_d["rows"] == [["N2"]]

    # 2) Unbounded reduce() where BOTH edge and node bind the SAME dynamic_eq parameter `?p` on the SAME step
    qm_eq = (
        "N0 :v x:1\n"
        "N1 :v x:7\n"
        "N2 :v x:9\n"
        "N3 :v x:7\n"
        "N0->N1 :e w:7\n"
        "N0->N2 :e w:8\n"
        "N1->N3 :e w:7\n"
        "N1->N2 :e w:7\n"
    )
    mql_eq = (
        "MATCH (N0) =[DATA_TEST INT MID "
        "(v {true})/"
        "((:e {?p == w})/(v {?p == x}))+"
        "]=> (?t) RETURN ?t, ?p"
    )
    exp_e, act_e, tr_e = _run_live_vs_oracle(neo4j_executor, qm_eq, mql_eq)
    assert tr_e.strategy == "unbounded_reduce_closure"
    assert compare_results(exp_e, act_e)["equal"]
    assert sorted(act_e["rows"]) == [["N1", 7], ["N3", 7]]


# ---------------------------------------------------------------------------
# 4. Legacy `millennium_unbounded_cypher.py` E1/E4 Refactor Tests
# ---------------------------------------------------------------------------

def test_legacy_unbounded_cypher_e1_e4_metadata_and_coercion():
    spec = source_specs()["pokec"]

    # Default register_semantics='intended' must NOT inject silent toInteger truncation on LRA/NRA
    q_d2_intended = unbounded_cypher(spec, "D2", 2, profile="complex")[0]
    q_d2_source = unbounded_cypher(spec, "D2", 2, profile="complex", register_semantics="source")[0]
    assert "toInteger(" not in q_d2_intended
    assert "toInteger(" in q_d2_source

    # E1 metadata accurately distinguishes star-free WALK vs segment TRAIL_SEGMENT
    for tid in range(1, 13):
        meta = cypher_equivalence_metadata("D1", tid, profile="complex", register_semantics="intended")
        if tid in STAR_FREE_TEMPLATES:
            assert meta.equivalence_class == "exact_unbounded"
            assert meta.path_mode == "WALK"
        else:
            assert meta.equivalence_class == "conditional_unbounded"
            assert meta.path_mode == "TRAIL_SEGMENT"
        assert meta.numeric_coercion == "none"

    meta_src = cypher_equivalence_metadata("D1", 2, register_semantics="source")
    assert meta_src.numeric_coercion == "legacy_toInteger_truncation"

    # Definedness fixes (C5, C6, D5):
    q_d9 = unbounded_cypher(spec, "D9", 2, profile="simple")[0]
    assert "head(vals).y IS NOT NULL" in q_d9
    assert "all(v IN tail(vals) WHERE v.y IS NOT NULL)" not in q_d9

    q_d10 = unbounded_cypher(spec, "D10", 2, profile="simple")[0]
    assert ".y IS NOT NULL" not in q_d10

    q_d5 = unbounded_cypher(spec, "D5", 2, profile="simple")[0]
    assert "all(v IN vals WHERE v.y IS NOT NULL)" in q_d5

    q_d4 = unbounded_cypher(spec, "D4", 2, profile="simple")[0]
    assert "2 * " in q_d4


# ---------------------------------------------------------------------------
# 5. Live Audit Regression Tests (CE01-CE13 & PC01/PC03) on Neo4j 5.26
# ---------------------------------------------------------------------------

def test_live_audit_ce01_to_ce13_and_pc01_pc03(neo4j_executor: CypherExecutor):
    """Live Neo4j 5.26 verification of all soundness audit counterexamples & positive controls."""
    # CE01: INT lower-bound ceil rounding (star-free)
    exp, act, _ = _run_live_vs_oracle(
        neo4j_executor,
        "N0 :AuditN\n",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {2 * ?p >= 1 and ?p <= 0})]=> (?end) RETURN ?end",
    )
    assert act["rows"] == [] and compare_results(exp, act)["equal"]

    # CE02: INT lower-bound ceil rounding inside unbounded loop
    exp, act, _ = _run_live_vs_oracle(
        neo4j_executor,
        "N0 :AuditN\nN1 :AuditN\nN0->N1 :a\n",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {true})/((:a {true})/(AuditN {2 * ?p >= 1 and ?p <= 0}))+]=> (?end) RETURN ?end",
    )
    assert act["rows"] == [] and compare_results(exp, act)["equal"]

    # CE03: INT non-unit equality divisibility (2 * ?p == 1 -> UNSAT; 2 * ?p == 4 -> SAT with p=2)
    exp, act, _ = _run_live_vs_oracle(
        neo4j_executor,
        "N0 :AuditN\n",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {2 * ?p == 1})]=> (?end) RETURN ?end",
    )
    assert act["rows"] == [] and compare_results(exp, act)["equal"]

    exp, act, _ = _run_live_vs_oracle(
        neo4j_executor,
        "N0 :AuditN\n",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {2 * ?p == 4})]=> (?end) RETURN ?end, ?p",
    )
    assert act["rows"] == [["N0", 2]] and compare_results(exp, act)["equal"]

    # CE04: Exact 64-bit INT precision (2^53 + 1 <> 2^53)
    exp, act, _ = _run_live_vs_oracle(
        neo4j_executor,
        "N0 :AuditN a:9007199254740993\n",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {a == 9007199254740992})]=> (?end) RETURN ?end",
    )
    assert act["rows"] == [] and compare_results(exp, act)["equal"]

    # CE05: Exact binary64 float formatting (1 <> 1.0000000000000002)
    exp, act, tr = _run_live_vs_oracle(
        neo4j_executor,
        "N0 :AuditN a:1\n",
        "MATCH (N0) =[DATA_TEST REAL MID (AuditN {a == 1.0000000000000002})]=> (?end) RETURN ?end",
    )
    assert "1.0000000000000002" in tr.query
    assert act["rows"] == [] and compare_results(exp, act)["equal"]

    # CE06: Outer WHERE clause emitted (star-free and unbounded)
    exp, act, _ = _run_live_vs_oracle(
        neo4j_executor,
        "N0 :AuditN\n",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {true})]=> (?end) WHERE 1 == 0 RETURN ?end",
    )
    assert act["rows"] == [] and compare_results(exp, act)["equal"]

    exp, act, _ = _run_live_vs_oracle(
        neo4j_executor,
        "N0 :AuditN\nN1 :AuditN\nN0->N1 :a\n",
        "MATCH (N0) =[DATA_TEST INT MID (AuditN {true})/((:a {true})/(AuditN {true}))+]=> (?end) WHERE 1 == 0 RETURN ?end",
    )
    assert act["rows"] == [] and compare_results(exp, act)["equal"]

    # CE07 & CE08: Reverse outer MATCH arrow (`<=[...]=`) swaps endpoints without inverting pattern
    qm_arrow = "N0 :AuditN\nN1 :AuditN\nN0->N1 :a\n"
    exp, act, _ = _run_live_vs_oracle(
        neo4j_executor,
        qm_arrow,
        "MATCH (N0) <=[DATA_TEST INT MID (AuditN {true})/(:a {true})/(AuditN {true})]= (N1) RETURN 1",
    )
    assert act["rows"] == [] and compare_results(exp, act)["equal"]

    exp, act, _ = _run_live_vs_oracle(
        neo4j_executor,
        qm_arrow,
        "MATCH (N0) <=[DATA_TEST INT MID (AuditN {true})/((:a {true})/(AuditN {true}))+]= (N1) RETURN 1",
    )
    assert act["rows"] == [] and compare_results(exp, act)["equal"]

    # CE09: Valid REAL parameter witness for `?p <= 0 and ?p < 100` (must be <= 0, never 99.0!)
    exp, act, _ = _run_live_vs_oracle(
        neo4j_executor,
        qm_arrow,
        "MATCH (N0) =[DATA_TEST REAL MID (AuditN {true})/((:a {true})/(AuditN {?p <= 0 and ?p < 100}))+]=> (?end) RETURN ?p",
    )
    assert len(act["rows"]) == 1
    w_p = float(act["rows"][0][0])
    assert w_p <= 0.0 and w_p < 100.0
    assert compare_results(exp, act)["equal"]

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
    exp, act, _ = _run_live_vs_oracle(neo4j_executor, qm_alt_bad, q_ce10)
    assert act["rows"] == [] and compare_results(exp, act)["equal"]

    exp, act, _ = _run_live_vs_oracle(neo4j_executor, qm_alt_good, q_ce10)
    assert act["rows"] == [[1]] and compare_results(exp, act)["equal"]

    exp, act, _ = _run_live_vs_oracle(neo4j_executor, qm_alt_bad, q_ce13)
    assert act["rows"] == [] and compare_results(exp, act)["equal"]

    exp, act, _ = _run_live_vs_oracle(neo4j_executor, qm_alt_good, q_ce13)
    assert act["rows"] == [[1]] and compare_results(exp, act)["equal"]

    # CE11: INT lower-bound ceil rounding with register copy & read in unbounded loop
    exp, act, _ = _run_live_vs_oracle(
        neo4j_executor,
        "N0 :N a:0\nN1 :N a:0\nN0->N1 :e\n",
        "MATCH (N0) =[DATA_TEST INT MID ?w (N {??r = a})/((:e {true})/(N {a == ??r and 2 * ?p >= 1 and ?p <= 0}))+]=> (N1) RETURN 1",
    )
    assert act["rows"] == [] and compare_results(exp, act)["equal"]


def test_live_astra62_regressions(neo4j_executor):
    """Live Neo4j regression tests for Astra 6.2 Blocker 3, Blocker 4, High 2, High 3."""
    qm_iso = "N0 :people\n"

    # Blocker 3: Outer WHERE float semantics under DATA_TEST INT
    exp, act, _ = _run_live_vs_oracle(
        neo4j_executor,
        qm_iso,
        "MATCH (?s) =[DATA_TEST INT MID (people {true})]=> (?to) WHERE 1.5 == 1.0 RETURN 1 LIMIT 1",
    )
    assert act["rows"] == [] and compare_results(exp, act)["equal"]

    exp, act, _ = _run_live_vs_oracle(
        neo4j_executor,
        qm_iso,
        "MATCH (?s) =[DATA_TEST INT MID (people {true})]=> (?to) WHERE 1.0 == 1 RETURN 1 LIMIT 1",
    )
    assert act["rows"] == [[1]] and compare_results(exp, act)["equal"]

    # Blocker 4: Multi-!= empty integer domain in both orders
    for q in (
        "MATCH (N0) =[DATA_TEST INT MID (people {?p >= 0 and ?p <= 1 and ?p != 1 and ?p != 0})]=> (?to) RETURN ?p",
        "MATCH (N0) =[DATA_TEST INT MID (people {?p >= 0 and ?p <= 1 and ?p != 0 and ?p != 1})]=> (?to) RETURN ?p",
    ):
        exp, act, _ = _run_live_vs_oracle(neo4j_executor, qm_iso, q)
        assert act["rows"] == [] and compare_results(exp, act)["equal"]

    # High 2: INT64_MAX ceil division without overflow
    exp, act, _ = _run_live_vs_oracle(
        neo4j_executor,
        qm_iso,
        "MATCH (N0) =[DATA_TEST INT MID (people {2 * ?p >= 9223372036854775807})]=> (?to) RETURN ?p",
    )
    assert len(act["rows"]) == 1
    assert int(act["rows"][0][0]) == 4611686018427387904

    # High 2: REAL strict bound witness at -2^53 (must be strictly < -9007199254740992.0!)
    exp, act, _ = _run_live_vs_oracle(
        neo4j_executor,
        qm_iso,
        "MATCH (N0) =[DATA_TEST REAL MID (people {?p < -9007199254740992.0})]=> (?to) RETURN ?p",
    )
    assert len(act["rows"]) == 1
    assert float(act["rows"][0][0]) < -9007199254740992.0

    # High 3: zero-hop var-end on isolated node
    exp, act, _ = _run_live_vs_oracle(
        neo4j_executor,
        qm_iso,
        "MATCH (N0) =[DATA_TEST INT MID (people {true})]=> (?to) RETURN ?to",
    )
    assert act["rows"] == [["N0"]] and compare_results(exp, act)["equal"]

    # R2 High 3: Half-open REAL interval 2^53 < p <= 2^53 + 2 picks right endpoint 2^53 + 2
    _, act_hr, _ = _run_live_vs_oracle(
        neo4j_executor,
        qm_iso,
        "MATCH (N0) =[DATA_TEST REAL MID (people {?p > 9007199254740992.0 and ?p <= 9007199254740994.0})]=> (?to) RETURN ?p",
    )
    assert len(act_hr["rows"]) == 1
    assert float(act_hr["rows"][0][0]) == 9007199254740994.0

    # Symmetric: 2^53 <= p < 2^53 + 2 picks left endpoint 2^53
    _, act_hl, _ = _run_live_vs_oracle(
        neo4j_executor,
        qm_iso,
        "MATCH (N0) =[DATA_TEST REAL MID (people {?p >= 9007199254740992.0 and ?p < 9007199254740994.0})]=> (?to) RETURN ?p",
    )
    assert len(act_hl["rows"]) == 1
    assert float(act_hl["rows"][0][0]) == 9007199254740992.0

    # R3 High 3: Redundant strict upper/lower bound in half-open REAL interval
    _, act_r3r, _ = _run_live_vs_oracle(
        neo4j_executor,
        qm_iso,
        "MATCH (N0) =[DATA_TEST REAL MID (people {?p > 9007199254740992.0 and ?p <= 9007199254740994.0 and ?p < 9007199254740996.0})]=> (?to) RETURN ?p",
    )
    assert len(act_r3r["rows"]) == 1
    assert float(act_r3r["rows"][0][0]) == 9007199254740994.0

    _, act_r3l, _ = _run_live_vs_oracle(
        neo4j_executor,
        qm_iso,
        "MATCH (N0) =[DATA_TEST REAL MID (people {?p >= 9007199254740992.0 and ?p > 9007199254740988.0 and ?p < 9007199254740994.0})]=> (?to) RETURN ?p",
    )
    assert len(act_r3l["rows"]) == 1
    assert float(act_r3l["rows"][0][0]) == 9007199254740992.0

    _, act_r3n, _ = _run_live_vs_oracle(
        neo4j_executor,
        qm_iso,
        "MATCH (N0) =[DATA_TEST REAL MID (people {?p >= 9007199254740992.0 and ?p > 9007199254740988.0 and ?p <= 9007199254740994.0 and ?p < 9007199254740996.0 and ?p != 9007199254740992.0})]=> (?to) RETURN ?p",
    )
    assert len(act_r3n["rows"]) == 1
    assert float(act_r3n["rows"][0][0]) == 9007199254740994.0
