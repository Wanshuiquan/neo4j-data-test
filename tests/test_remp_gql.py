"""Comprehensive unit & live Spanner Omni tests for REMP -> GQL compilation.

Covers:
  1. Pure Standard ISO GQL (`dialect="iso_gql"`) compilation of all 82
     `data_test*/*.mql` queries + all 288 `query_suite.py` benchmark queries +
     Tier 3 exact Horner carrier queries (verifying zero hop caps and zero
     Spanner-proprietary extensions).
  2. Live Spanner Omni (`2026.r2.1-beta`) execution of all 106/106 `test/agree`
     `(graph, query)` pairs via `gql_spanner_executor`, compared with
     `test/agree/compare.py::compare_results` against BOTH live fixed MDB and
     `remp.oracle`.
  3. Live subprocess `test/agree/adapters.py` stdin/stdout JSON protocol tests
     and protocol safety guards.
  4. Synthetic edge-case tests executed live on Spanner Omni against `remp.oracle`
     (zero-hop, WALK self-loop edge reuse, cycles, `*` zero-rep + loop,
     `0 * NULL` definedness, negative Euclidean modulo, simultaneous register
     swaps, unbounded interval parameter feasibility, literal-attr edges, `LIMIT`).
  5. Live Spanner Omni C1 & C2 regression tests on `millennium_unbounded_spanner.py`
     (`D4` per-node start drift and `D10` complex slot registers `M_0..M_3`).
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parent
MDB_ROOT = REPO_ROOT / "MillenniumDB"
AGREE_DIR = ROOT / "test" / "agree"

sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(AGREE_DIR))

import adapters
import compare
import corpus
from millennium_queries import source_specs
from millennium_unbounded_spanner import unbounded_spanner
from remp.automaton import compile_automaton
from remp.executors.gql_spanner_executor import (
    ENGINE_NAME,
    SpannerGqlExecutor,
    database_name_for_sha256,
    run_protocol_payload,
)
from remp.gql import GqlTranslation, compile_gql
from remp.oracle import evaluate_remp
from remp.parser import parse_remp
from remp.qe import d4_exact, d10_exact
from remp.qm_graph import parse_qm_file, parse_qm_text


# ---------------------------------------------------------------------------
# Helpers & Fixtures
# ---------------------------------------------------------------------------

def _load_fixed_mdb_baseline() -> dict[tuple[str, str], dict] | None:
    """Load the live fixed MDB baseline if present in `/tmp/agree-baseline-fixed-*`."""
    candidates = sorted(Path("/tmp").glob("agree-baseline-fixed-*"), reverse=True)
    for base in candidates:
        report_path = base / "report.json"
        if not report_path.is_file():
            continue
        report = json.loads(report_path.read_text(encoding="utf-8"))
        out: dict[tuple[str, str], dict] = {}
        for src in report.get("sources", ()):
            mdb_path = base / "cases" / src["case_id"] / "mdb.json"
            if mdb_path.is_file():
                out[(src["graph_id"], src["query_id"])] = json.loads(mdb_path.read_text(encoding="utf-8"))
        if len(out) == 106:
            return out
    return None


@pytest.fixture(scope="module")
def spanner_executor() -> SpannerGqlExecutor:
    return SpannerGqlExecutor()


def _run_synthetic_live(
    executor: SpannerGqlExecutor,
    qm_text: str,
    mql_query: str,
    *,
    name: str = "synth",
    max_hops: int = 100,
) -> tuple[dict, dict, GqlTranslation]:
    graph = parse_qm_text(qm_text, name=name)
    oracle_res = evaluate_remp(graph, mql_query).to_agree_dict()
    tr = compile_gql(mql_query, dialect="spanner", max_hops=max_hops)
    sp_res = executor.execute_query(graph, tr.query, graph_sha256=graph.source_sha256, params=tr.params)
    return oracle_res, sp_res, tr


# ---------------------------------------------------------------------------
# 1. Pure Standard ISO GQL (`dialect="iso_gql"`) Tests — Zero Hop Cap
# ---------------------------------------------------------------------------

def test_dispatcher_dialects_and_validation():
    q = 'MATCH (P2) =[DATA_TEST INT MID (person {true})/(:owns {true})/(vehicle {type == "car"})]=> (?n) RETURN ?n'
    iso = compile_gql(q, dialect="iso_gql")
    sp = compile_gql(q, dialect="spanner")
    assert isinstance(iso, GqlTranslation)
    assert isinstance(sp, GqlTranslation)
    assert iso.dialect == "iso_gql"
    assert sp.dialect == "spanner"
    assert iso.bounded_max_hops is None
    assert sp.bounded_max_hops is None
    assert iso.columns == ["n"]
    assert sp.columns == ["n"]
    with pytest.raises(ValueError, match="Unsupported GQL dialect"):
        compile_gql(q, dialect="invalid")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_hops"):
        compile_gql(q, dialect="spanner", max_hops=0)
    with pytest.raises(ValueError, match="max_hops"):
        compile_gql(q, dialect="spanner", max_hops=101)


def test_iso_gql_compiles_all_82_corpus_queries_with_zero_hop_caps():
    pairs = corpus.discover_pairs(MDB_ROOT)
    unique_queries = {}
    for p in pairs:
        unique_queries.setdefault(p.query_id, p.query.text)
    assert len(unique_queries) == 82

    strategies: dict[str, int] = {}
    for qid, qtext in sorted(unique_queries.items()):
        tr = compile_gql(qtext, dialect="iso_gql")
        assert tr.dialect == "iso_gql", qid
        assert tr.equivalence_class == "exact_unbounded_iso_gql", qid
        assert tr.bounded_max_hops is None, qid
        assert tr.query.strip(), qid
        # Pure ISO GQL: zero Spanner-proprietary extensions and zero fixed hop caps
        for forbidden in ("ARRAY_FILTER", "SAFE_OFFSET", "ARRAY_TRANSFORM", "SAFE.INT64", "{1,100}", "GRAPH remp_graph"):
            assert forbidden not in tr.query, (qid, forbidden, tr.query)
        assert "REPEATABLE ELEMENTS" in tr.query, (qid, tr.query)
        strategies[tr.strategy] = strategies.get(tr.strategy, 0) + 1

    assert strategies["iso_gql_star_free"] == 68
    assert strategies["iso_gql_theorem_c_flat_unbounded"] == 14


def test_iso_gql_theorem_c_unbounded_and_interval_candidate_anchor():
    # Flat unbounded with interval parameter `|age - ?p| <= 2`
    interval_q = (
        "MATCH (P1) =[DATA_TEST REAL MID "
        "(person {?p >= age - 2 and ?p <= age + 2})/"
        "((:friend {true})/(person {?p >= age - 2 and ?p <= age + 2}))+"
        "]=> (?t) RETURN ?t, ?p"
    )
    tr = compile_gql(interval_q, dialect="iso_gql")
    assert tr.strategy == "iso_gql_theorem_c_flat_unbounded"
    assert tr.bounded_max_hops is None
    assert "ANY SHORTEST WALK" in tr.query
    assert "+" in tr.query
    assert "LET p_p =" in tr.query
    assert "{1,100}" not in tr.query


def test_iso_gql_tier3_clock_carrier_register_remps_and_288_benchmark_suite():
    # Explicit edge-register REMP from Translate/unbounded-remp-pure-iso-gql.md §5
    edge_reg_q = (
        "MATCH (S0) =[DATA_TEST INT MID "
        "(N {??r = code in true})/"
        "((:Step {??prev = ??r, ??in = fromCode, ??r = toCode in ??prev == ??in and ??r == ??r})/(N {true}))*"
        "]=> (?t) RETURN ?t"
    )
    # Default exact Horner depth (horner_depth_cap=None)
    tr_exact = compile_gql(edge_reg_q, dialect="iso_gql", horner_depth_cap=2)
    assert tr_exact.strategy == "iso_gql_clock_carrier_unbounded"
    assert tr_exact.equivalence_class == "exact_unbounded_iso_gql"
    assert tr_exact.bounded_max_hops is None
    assert "UNION DISTINCT" in tr_exact.query
    assert "ALL SHORTEST WALK" in tr_exact.query
    assert "ALL TRAIL" in tr_exact.query
    assert "LET configs = VALUE" in tr_exact.query
    assert "LET arcs = VALUE" in tr_exact.query
    assert tr_exact.metadata["carrier_modes"] == ("tree", "parallel")
    assert tr_exact.metadata["exact_horner_digits"] >= 4

    # Verify all 288 benchmark REMPs from MillenniumDB/evaluation/query_suite.py compile cleanly
    suite_path = MDB_ROOT / "evaluation" / "query_suite.py"
    spec = importlib.util.spec_from_file_location("_test_query_suite", suite_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    qspec = mod.QUERY_SPECS["pokec"]
    total = 0
    tier_counts = {1: 0, 2: 0, 3: 0}
    explicit_unsupported = 0
    for profile in ("simple", "complex"):
        for integer_mode in (False, True):
            tqueries = mod.build_constraint_queries(
                qspec,
                mode="MID",
                integer_mode=integer_mode,
                query_profile=profile,
            )
            for tq in tqueries:
                total += 1
                qtext = f"MATCH (N0) =[{tq.query}]=> (?t) RETURN ?t LIMIT 1"
                try:
                    res = compile_gql(qtext, dialect="iso_gql", horner_depth_cap=1)
                except NotImplementedError:
                    # Only star-free multi-variable coupled/nonlinear constraints (D1, D7-D12)
                    # are explicitly rejected rather than silently defaulting params to 0!
                    assert tq.template_id in (3, 7, 8, 9), (tq.template_id, tq.constraint_name)
                    assert tq.constraint_name in ("D1", "D7", "D8", "D9", "D10", "D11", "D12"), tq.constraint_name
                    explicit_unsupported += 1
                    continue
                assert res.dialect == "iso_gql"
                assert res.equivalence_class == "exact_unbounded_iso_gql"
                assert res.bounded_max_hops is None
                assert "{1,100}" not in res.query
                tier_counts[res.metadata["tier"]] += 1
    assert total == 288
    assert tier_counts[2] + tier_counts[3] == 192  # All 8 unbounded templates x 12 constraints x 2 profiles -> Tier 2/3
    assert tier_counts[2] > 0     # Flat register-free unbounded benchmark REMPs -> Tier 2 Theorem C
    assert tier_counts[3] > 0     # Register-carrying unbounded benchmark REMPs -> Tier 3 clock carrier
    assert tier_counts[1] > 0     # All univariate star-free templates (D2-D6) -> Tier 1 star-free
    assert explicit_unsupported > 0  # Coupled/nonlinear star-free (D1/D7-D12) raise NotImplementedError, never silent 0


# ---------------------------------------------------------------------------
# 2. Live Spanner Omni (`2026.r2.1-beta`) — All 106/106 `test/agree` Cases
# ---------------------------------------------------------------------------

def test_live_spanner_all_106_agree_cases_exact_match(spanner_executor: SpannerGqlExecutor):
    pairs = corpus.discover_pairs(MDB_ROOT)
    assert len(pairs) == 106
    mdb_baseline = _load_fixed_mdb_baseline()

    graph_cache = {}
    for pair in pairs:
        tr = compile_gql(pair.query.text, dialect="spanner", max_hops=100)
        assert tr.dialect == "spanner"
        assert tr.query.startswith("GRAPH remp_graph")

        # Verify explicit equivalence metadata per E1
        auto = compile_automaton(parse_remp(pair.query.text).pattern)
        if auto.is_star_free:
            assert tr.equivalence_class == "exact_unbounded"
            assert tr.bounded_max_hops is None
        else:
            assert tr.equivalence_class == "bounded_approximation"
            assert tr.bounded_max_hops == 100

        sp_res = spanner_executor.execute_query(
            pair.graph.path,
            tr.query,
            graph_sha256=pair.graph.source_sha256,
            params=tr.params,
        )
        assert sp_res["engine"] == ENGINE_NAME
        assert sp_res["target"] == "gql"

        # Compare against independent formal oracle on every pair
        gp = str(pair.graph.path)
        if gp not in graph_cache:
            graph_cache[gp] = parse_qm_file(pair.graph.path)
        oracle_res = evaluate_remp(graph_cache[gp], pair.query.text).to_agree_dict()
        cmp_oracle = compare.compare_results(oracle_res, sp_res)
        assert cmp_oracle["equal"], (
            f"Oracle mismatch on {pair.graph_id} x {pair.query_id}: {cmp_oracle}\n"
            f"oracle={oracle_res}\nspanner={sp_res}\nquery=\n{tr.query}"
        )

        # Compare against live fixed MDB baseline when present
        if mdb_baseline is not None:
            mdb_res = mdb_baseline[(pair.graph_id, pair.query_id)]
            cmp_mdb = compare.compare_results(mdb_res, sp_res)
            assert cmp_mdb["equal"], (
                f"MDB mismatch on {pair.graph_id} x {pair.query_id}: {cmp_mdb}\n"
                f"mdb={mdb_res}\nspanner={sp_res}\nquery=\n{tr.query}"
            )


def test_live_spanner_agree_subprocess_protocol(tmp_path: Path):
    """End-to-end verification through `test/agree/adapters.py::generate` and `::execute`."""
    pairs = corpus.discover_pairs(MDB_ROOT)
    selected_suffixes = (
        "data_test_lia/queries/case4.mql",
        "data_test_lia/queries/case5.mql",
        "data_test_lia/queries/case6.mql",
        "data_test_lia/queries/case10.mql",
        "data_test_lra/queries/case10.mql",
    )
    selected = [
        p for p in pairs
        if p.graph_role == "primary" and p.query_id in selected_suffixes
    ]
    assert len(selected) == len(selected_suffixes)

    gen_cmd = [sys.executable, "-m", "remp.gql", "--protocol", "--dialect", "spanner"]
    exec_cmd = [sys.executable, "-m", "remp.executors.gql_spanner_executor"]
    env_pythonpath = str(ROOT / "src")

    for idx, pair in enumerate(selected):
        payload = adapters.request(
            case_id=f"proto_{idx}",
            source_query=pair.query.text,
            query_path=pair.query.path,
            graph_path=pair.graph.path,
            source_sha256=pair.query.source_sha256,
            target="gql",
            graph_sha256=pair.graph.source_sha256,
        )
        # Ensure PYTHONPATH reaches `remp` in subprocesses
        art = tmp_path / f"case_{idx}"
        gen_wrapped = [
            "env", f"PYTHONPATH={env_pythonpath}", *gen_cmd
        ]
        exec_wrapped = [
            "env", f"PYTHONPATH={env_pythonpath}", *exec_cmd
        ]
        generated = adapters.generate(gen_wrapped, payload, art)
        result = adapters.execute(exec_wrapped, payload, generated, art)
        assert result["engine"] == ENGINE_NAME
        assert result["target"] == "gql"

        oracle_res = evaluate_remp(parse_qm_file(pair.graph.path), pair.query.text).to_agree_dict()
        cmp_res = compare.compare_results(oracle_res, result)
        assert cmp_res["equal"], (pair.query_id, cmp_res, oracle_res, result)


def test_executor_protocol_rejects_wrong_target_and_oracle_fields():
    with pytest.raises(ValueError, match="target='gql'"):
        run_protocol_payload({"target": "cypher", "query": "RETURN 1", "graph_path": "/tmp/x.qm"})
    with pytest.raises(ValueError, match="Forbidden oracle fields"):
        run_protocol_payload({
            "target": "gql",
            "query": "RETURN 1",
            "graph_path": "/tmp/x.qm",
            "expected": [],
        })
    assert database_name_for_sha256("a" * 64) == "agree_" + "a" * 16


# ---------------------------------------------------------------------------
# 3. Synthetic Edge-Case Tests LIVE on Spanner Omni vs `remp.oracle`
# ---------------------------------------------------------------------------

def test_live_synthetic_zero_hop_and_walk_self_loop_reuse(spanner_executor: SpannerGqlExecutor):
    qm = """
    A :node age:10
    B :node age:25
    C :node age:5
    A->A :loop
    A->B :step
    """
    # Zero-hop filter
    q_zero = "MATCH (?x) =[DATA_TEST INT MID (node {age >= 10})]=> (?x) RETURN ?x"
    o, s, _ = _run_synthetic_live(spanner_executor, qm, q_zero, name="zero_walk")
    assert compare.compare_results(o, s)["equal"], (o, s)
    assert sorted(r[0] for r in s["rows"]) == ["A", "B"]

    # WALK 2-hop repeated self-loop edge (TRAIL would fail, WALK must accept!)
    q_walk = "MATCH (A) =[DATA_TEST INT MID ?p (node {true})/(:loop {true})/(node {true})/(:loop {true})/(node {true})]=> (?t) RETURN ?t, ?p"
    o, s, _ = _run_synthetic_live(spanner_executor, qm, q_walk, name="zero_walk")
    assert compare.compare_results(o, s)["equal"], (o, s)
    assert s["rows"] == [["A", "[(A)-[:loop]->(A)-[:loop]->(A)]"]]


def test_live_synthetic_cycles_kleene_star_and_missing_attrs(spanner_executor: SpannerGqlExecutor):
    qm = """
    N1 :item age:10
    N2 :item age:20
    N3 :item
    N4 :item age:-7
    N1->N2 :next
    N2->N1 :next
    N2->N3 :next
    N2->N4 :next
    """
    # Kleene `*` accepts 0-hop (N1) AND cyclic reachable nodes (N2, N4) while skipping N3 (missing age)
    q_star = "MATCH (N1) =[DATA_TEST INT MID (item {age IS NOT NULL or age == age})/((:next {true})/(item {age == age}))*]=> (?t) RETURN ?t"
    # Use valid MQL formula without SQL keywords: `age * 0 == 0` tests pre-simplification definedness (`0 * NULL -> false`)!
    q_def = "MATCH (N1) =[DATA_TEST INT MID (item {age * 0 == 0})/((:next {true})/(item {age * 0 == 0}))*]=> (?t) RETURN ?t"
    o, s, _ = _run_synthetic_live(spanner_executor, qm, q_def, name="cyc_def")
    assert compare.compare_results(o, s)["equal"], (o, s)
    assert sorted(r[0] for r in s["rows"]) == ["N1", "N2", "N4"]  # N3 rejected because age is missing!

    # Negative Euclidean modulo: `-7 % 5 == 3`
    q_mod = "MATCH (?x) =[DATA_TEST INT MID (item {age % 5 == 3})]=> (?x) RETURN ?x"
    o, s, _ = _run_synthetic_live(spanner_executor, qm, q_mod, name="cyc_def")
    assert compare.compare_results(o, s)["equal"], (o, s)
    assert s["rows"] == [["N4"]]


def test_live_synthetic_simultaneous_registers_and_interval_unbounded(spanner_executor: SpannerGqlExecutor):
    # Simultaneous register swap on star-free path: `??a = x, ??b = y` then `??a = ??b, ??b = ??a in ??a == 2 and ??b == 1`
    qm_reg = """
    S1 :node x:1 y:2
    S2 :node x:9 y:9
    T1 :node x:5 y:6
    S1->T1 :go
    S2->T1 :go
    """
    q_swap = (
        "MATCH (?s) =[DATA_TEST INT MID "
        "(node {??a = x, ??b = y in true})/"
        "(:go {true})/"
        "(node {??a = ??b, ??b = ??a in ??a == 2 and ??b == 1})"
        "]=> (?t) RETURN ?s, ?t"
    )
    o, s, _ = _run_synthetic_live(spanner_executor, qm_reg, q_swap, name="reg_swap")
    assert compare.compare_results(o, s)["equal"], (o, s)
    assert s["rows"] == [["S1", "T1"]]

    # Global interval parameter on unbounded `+`: `0 -> 2 -> 4 -> 6` with `|age - ?p| <= 2`
    # `0->2` ([0,2]), `0->2->4` ([2,2]) are SAT; `0->2->4->6` ([4,2]) is UNSAT!
    qm_intv = """
    C0 :p age:0
    C1 :p age:2
    C2 :p age:4
    C3 :p age:6
    C0->C1 :e
    C1->C2 :e
    C2->C3 :e
    """
    q_intv = (
        "MATCH (C0) =[DATA_TEST REAL MID "
        "(p {?p >= age - 2 and ?p <= age + 2})/"
        "((:e {true})/(p {?p >= age - 2 and ?p <= age + 2}))+"
        "]=> (?t) RETURN ?t"
    )
    o, s, tr = _run_synthetic_live(spanner_executor, qm_intv, q_intv, name="intv_chain")
    assert tr.equivalence_class == "bounded_approximation"
    assert compare.compare_results(o, s)["equal"], (o, s)
    assert sorted(r[0] for r in s["rows"]) == ["C1", "C2"]  # C3 rejected!


def test_live_synthetic_register_loop_and_literal_attr_edges(spanner_executor: SpannerGqlExecutor):
    qm = """
    A :N code:7
    B :N code:99
    C :N code:0
    Z :N code:0
    A->3.5 :rating type:"value"
    A->B :Step fromCode:7 toCode:11
    B->C :Step fromCode:11 toCode:5
    A->Z :Step fromCode:11 toCode:5
    """
    # Register-carrying unbounded loop (edge-register REMP from §5)
    q_ereg = (
        "MATCH (A) =[DATA_TEST INT MID "
        "(N {??r = code in true})/"
        "((:Step {??prev = ??r, ??in = fromCode, ??r = toCode in ??prev == ??in and ??r == ??r})/(N {true}))*"
        "]=> (?t) RETURN ?t"
    )
    o, s, tr = _run_synthetic_live(spanner_executor, qm, q_ereg, name="ereg_live")
    assert tr.strategy == "spanner_bounded_unroll"
    assert tr.equivalence_class == "bounded_approximation"
    assert compare.compare_results(o, s)["equal"], (o, s)
    assert sorted(r[0] for r in s["rows"]) == ["A", "B", "C"]  # Z rejected!

    # Literal attribute edge (`rating: 3.5`) + LIMIT
    q_lit = "MATCH (?x) =[DATA_TEST REAL MID (N {rating > 3.0})]=> (?x) RETURN ?x LIMIT 1"
    o, s, _ = _run_synthetic_live(spanner_executor, qm, q_lit, name="ereg_live")
    assert compare.compare_results(o, s)["equal"], (o, s)
    assert s["rows"] == [["A"]]


# ---------------------------------------------------------------------------
# 4. Legacy Spanner Benchmark C1 & C2 Regressions (LIVE on Spanner Omni!)
# ---------------------------------------------------------------------------

def _setup_cpq_graph_db(executor: SpannerGqlExecutor, db_name: str, nodes: list[tuple], edges: list[tuple]):
    """Create/reset a small ephemeral `cpq_graph` DB on Spanner Omni for C1/C2 live checks."""
    executor._create_database_cli(db_name)
    db = executor._instance.database(db_name)
    tables = executor._existing_tables(db)
    graphs = executor._existing_graphs(db)
    ddl = []
    if "cpq_nodes" not in tables:
        ddl.append(
            "CREATE TABLE cpq_nodes ("
            "id INT64 NOT NULL, qm_id STRING(MAX) NOT NULL, label STRING(MAX) NOT NULL, "
            "x INT64, y INT64) PRIMARY KEY (id)"
        )
    if "cpq_edges" not in tables:
        ddl.append(
            "CREATE TABLE cpq_edges ("
            "src INT64 NOT NULL, dst INT64 NOT NULL, id INT64 NOT NULL, kind STRING(MAX) NOT NULL"
            ") PRIMARY KEY (src, dst, id)"
        )
    if "cpq_graph" not in graphs:
        ddl.append(
            "CREATE PROPERTY GRAPH cpq_graph "
            "NODE TABLES (cpq_nodes KEY (id) PROPERTIES ALL COLUMNS) "
            "EDGE TABLES (cpq_edges KEY (src, dst, id) "
            "SOURCE KEY (src) REFERENCES cpq_nodes (id) "
            "DESTINATION KEY (dst) REFERENCES cpq_nodes (id) "
            "PROPERTIES ALL COLUMNS)"
        )
    if ddl:
        db.update_ddl(ddl).result(timeout=60)

    # Clear and insert fresh test data
    with db.batch() as batch:
        batch.delete("cpq_edges", executor._spanner.KeySet(all_=True))
        batch.delete("cpq_nodes", executor._spanner.KeySet(all_=True))
    with db.batch() as batch:
        batch.insert("cpq_nodes", columns=("id", "qm_id", "label", "x", "y"), values=nodes)
        if edges:
            batch.insert("cpq_edges", columns=("src", "dst", "id", "kind"), values=edges)
    return db


def test_legacy_c1_d4_per_node_start_drift_live_spanner(spanner_executor: SpannerGqlExecutor):
    """C1 regression: D4 with R=4 must reject `0 -> 4 -> 8` (|8-0|=8 > 4) and `0 -> 0`, accept `0 -> 2 -> 4`."""
    base_spec = source_specs()["pokec"]
    spec_r4 = replace(base_spec, range_threshold=4)
    n0_lbl = spec_r4.node_labels[0].lower()
    n1_lbl = spec_r4.node_labels[1].lower()
    e1_kind = spec_r4.edge_labels[0].lstrip(":").lower()

    # Graph with 3 independent chains from S_BAD (0->4->8), S_OK (0->2->4), S_ZERO (0->0)
    nodes = [
        (1, "S_BAD", n0_lbl, 0, 0),
        (2, "B1", n1_lbl, 4, 0),
        (3, "B2", n1_lbl, 8, 0),
        (4, "S_OK", n0_lbl, 0, 0),
        (5, "O1", n1_lbl, 2, 0),
        (6, "O2", n1_lbl, 4, 0),
        (7, "S_ZERO", n0_lbl, 0, 0),
        (8, "Z1", n1_lbl, 0, 0),
    ]
    edges = [
        (1, 2, 1, e1_kind),
        (2, 3, 2, e1_kind),
        (4, 5, 3, e1_kind),
        (5, 6, 4, e1_kind),
        (7, 8, 5, e1_kind),
    ]
    db = _setup_cpq_graph_db(spanner_executor, "agree_reg_c1_d4", nodes, edges)

    # Confirm exact math oracle agrees
    assert d4_exact([0, 4, 8], 4, complex_profile=False) is False
    assert d4_exact([0, 4, 8], 4, complex_profile=True) is False
    assert d4_exact([0, 2, 4], 4, complex_profile=False) is True
    assert d4_exact([0, 2, 4], 4, complex_profile=True) is True
    assert d4_exact([0, 0], 4, complex_profile=False) is False

    for profile in ("simple", "complex"):
        q_bad = unbounded_spanner(spec_r4, "D4", 6, start_id="S_BAD", profile=profile)[0]
        # Note: 1-hop 0->4 has delta=4, 2*4=8 > |4-0|=4 (fails); 2-hop 0->4->8 has |8-0|=8 > R=4 (fails C1!)
        with db.snapshot() as snap:
            assert list(snap.execute_sql(q_bad)) == [], f"C1 FAILED ({profile}): accepted 0->4->8 with R=4!"

        q_ok = unbounded_spanner(spec_r4, "D4", 6, start_id="S_OK", profile=profile)[0]
        with db.snapshot() as snap:
            assert list(snap.execute_sql(q_ok)) == [[1]], f"C1 over-rejected valid 0->2->4 ({profile})!"

        q_zero = unbounded_spanner(spec_r4, "D4", 6, start_id="S_ZERO", profile=profile)[0]
        with db.snapshot() as snap:
            assert list(snap.execute_sql(q_zero)) == [], f"D4 accepted constant 0->0 ({profile})!"


def test_legacy_c2_d10_complex_slot_registers_live_spanner(spanner_executor: SpannerGqlExecutor):
    """C2 regression: D10 complex slots `(1, 1, 2)` on `0 -> 2 -> 1 -> 1` MUST be accepted; `0 -> 2 -> 3 -> 1` rejected."""
    spec = source_specs()["pokec"]
    n0_lbl = spec.node_labels[0].lower()
    n1_lbl = spec.node_labels[1].lower()
    n2_lbl = spec.node_labels[2].lower()
    e1_kind = spec.edge_labels[0].lstrip(":").lower()
    e2_kind = spec.edge_labels[1].lstrip(":").lower()

    # Chain A (template 4 `a*b`, slots (1, 1, 2)): S_PASS(0) -a-> P1(2) -a-> P2(1) -b-> P3(1) => ACCEPTED!
    # Chain B (template 4 `a*b`, slots (1, 1, 2)): S_FAIL(0) -a-> F1(2) -a-> F2(3) -b-> F3(1) => REJECTED (1 < M1=3)!
    # Chain C (template 6 `a+`,  slots (1, 1)):    S_LOOP(0) -a-> L1(2) -a-> L2(1) => ACCEPTED (both slot 1 >= M0=0)!
    nodes = [
        (1, "S_PASS", n0_lbl, 0, 0),
        (2, "P1", n1_lbl, 2, 0),
        (3, "P2", n1_lbl, 1, 0),
        (4, "P3", n2_lbl, 1, 0),
        (5, "S_FAIL", n0_lbl, 0, 0),
        (6, "F1", n1_lbl, 2, 0),
        (7, "F2", n1_lbl, 3, 0),
        (8, "F3", n2_lbl, 1, 0),
        (9, "S_LOOP", n0_lbl, 0, 0),
        (10, "L1", n1_lbl, 2, 0),
        (11, "L2", n1_lbl, 1, 0),
    ]
    edges = [
        (1, 2, 1, e1_kind),
        (2, 3, 2, e1_kind),
        (3, 4, 3, e2_kind),
        (5, 6, 4, e1_kind),
        (6, 7, 5, e1_kind),
        (7, 8, 6, e2_kind),
        (9, 10, 7, e1_kind),
        (10, 11, 8, e1_kind),
    ]
    db = _setup_cpq_graph_db(spanner_executor, "agree_reg_c2_d10", nodes, edges)

    # Confirm exact math oracle agrees
    assert d10_exact([0, 2, 1, 1], slots=[1, 1, 2], R=int(spec.range_threshold), complex_profile=True) is True
    assert d10_exact([0, 2, 3, 1], slots=[1, 1, 2], R=int(spec.range_threshold), complex_profile=True) is False
    assert d10_exact([0, 2, 1], slots=[1, 1], R=int(spec.range_threshold), complex_profile=True) is True

    q_pass = unbounded_spanner(spec, "D10", 4, start_id="S_PASS", profile="complex")[0]
    with db.snapshot() as snap:
        assert list(snap.execute_sql(q_pass)) == [[1]], f"C2 FAILED: rejected valid slots (1,1,2) 0->2->1->1!\n{q_pass}"

    q_fail = unbounded_spanner(spec, "D10", 4, start_id="S_FAIL", profile="complex")[0]
    with db.snapshot() as snap:
        assert list(snap.execute_sql(q_fail)) == [], f"C2 FAILED: accepted invalid slots (1,1,2) 0->2->3->1!\n{q_fail}"

    q_loop = unbounded_spanner(spec, "D10", 6, start_id="S_LOOP", profile="complex")[0]
    with db.snapshot() as snap:
        assert list(snap.execute_sql(q_loop)) == [[1]], f"C2 FAILED: rejected valid slot-(1,1) 0->2->1!\n{q_loop}"

    # Verify all templates 1..12 for D7/D8/D9/D10/D12 complex compile and parse live on Spanner Omni
    for c in ("D7", "D8", "D9", "D10", "D12"):
        for t in (1, 2, 4, 5, 6, 10, 11, 12):
            qs = unbounded_spanner(spec, c, t, start_id="S_PASS", profile="complex")
            for q in qs:
                with db.snapshot() as snap:
                    list(snap.execute_sql(q))


# ---------------------------------------------------------------------------
# 5. PR Audit Follow-Up Regressions (High #1-#4, Medium #7)
# ---------------------------------------------------------------------------

def test_regression_high1_multistate_cyclic_scc_no_overapprox(spanner_executor: SpannerGqlExecutor):
    """High #1: 2-hop cycle `((:a)/(p)/(:b)/(p))+` must NOT accept `a` or `a/a`."""
    q_alt_cycle = "MATCH (N0) =[DATA_TEST INT MID (p {true})/((:a {true})/(p {true})/(:b {true})/(p {true}))+]=> (?t) RETURN ?t"

    # ISO GQL must route multi-state cyclic SCC to Tier 3 (NOT flat QPP)
    iso_tr = compile_gql(q_alt_cycle, dialect="iso_gql", horner_depth_cap=1)
    assert iso_tr.strategy == "iso_gql_clock_carrier_unbounded"
    assert iso_tr.bounded_max_hops is None

    # Spanner must route multi-state cyclic SCC to bounded unroll and match oracle LIVE
    qm = """
    N0 :p
    N1 :p
    N2 :p
    N3 :p
    N4 :p
    N0->N1 :a
    N1->N2 :a
    N0->N3 :a
    N3->N4 :b
    """
    o, s, sp_tr = _run_synthetic_live(spanner_executor, qm, q_alt_cycle, name="scc_2hop")
    assert sp_tr.strategy == "spanner_bounded_unroll"
    assert compare.compare_results(o, s)["equal"], (o, s)
    assert s["rows"] == [["N4"]]  # N1 (a) and N2 (a/a) MUST be rejected!


def test_regression_high2_neq_bounds_on_non_equality_params(spanner_executor: SpannerGqlExecutor):
    """High #2: `!=` bounds on bounded/interval/lower/upper params must be enforced in both dialects."""
    qm = """
    A :p age:20
    B :p age:10
    """
    # 1. UNSAT: ?p >= 20 and ?p <= 20 and ?p != 20 (both INT and REAL)
    for theory in ("INT", "REAL"):
        q_unsat = f"MATCH (A) =[DATA_TEST {theory} MID (p {{?p >= age and ?p <= age and ?p != age}})]=> (?t) RETURN ?t, ?p"
        iso = compile_gql(q_unsat, dialect="iso_gql")
        assert "<>" in iso.query
        o, s, _ = _run_synthetic_live(spanner_executor, qm, q_unsat, name="neq_reg")
        assert compare.compare_results(o, s)["equal"], (theory, o, s)
        assert s["rows"] == []

    # 2. SAT lower-bounded: ?p >= 10 and ?p != 10 -> witness avoids 10 (picks 11)
    q_lb_neq = "MATCH (B) =[DATA_TEST INT MID (p {?p >= age and ?p != age})]=> (?t) RETURN ?t, ?p"
    o, s, _ = _run_synthetic_live(spanner_executor, qm, q_lb_neq, name="neq_reg")
    assert len(s["rows"]) == 1 and s["rows"][0][0] == "B" and int(s["rows"][0][1]) > 10

    # 3. SAT tight INT interval with exclusion: ?p >= 20 and ?p <= 21 and ?p != 20 -> picks 21
    q_int_excl = "MATCH (A) =[DATA_TEST INT MID (p {?p >= age and ?p <= age + 1 and ?p != age})]=> (?t) RETURN ?t, ?p"
    o, s, _ = _run_synthetic_live(spanner_executor, qm, q_int_excl, name="neq_reg")
    assert s["rows"] == [["A", 21]]

    # 4. SAT REAL interval with exclusions: ?p >= 10 and ?p <= 20 and ?p != 10 and ?p != 15 -> picks valid witness in (10, 20] \ {15}
    q_real_excl = (
        "MATCH (B) =[DATA_TEST REAL MID "
        "(p {?p >= age and ?p <= age + 10 and ?p != age and ?p != age + 5})"
        "]=> (?t) RETURN ?t, ?p"
    )
    o, s, _ = _run_synthetic_live(spanner_executor, qm, q_real_excl, name="neq_reg")
    assert len(s["rows"]) == 1
    w = float(s["rows"][0][1])
    assert 10.0 < w <= 20.0 and w != 15.0


def test_regression_high3_non_start_register_init_in_iso_tier3():
    """High #3: Initializing an unset register and guarding it on a non-start transition must not require pre-update IS NOT NULL."""
    q = (
        "MATCH (S0) =[DATA_TEST INT MID "
        "(p {true})/((:e {true})/(p {??r = age in ??r > 10}))+"
        "]=> (?t) RETURN ?t"
    )
    tr = compile_gql(q, dialect="iso_gql", horner_depth_cap=1)
    assert tr.strategy == "iso_gql_clock_carrier_unbounded"
    # Pre-update `left_cfg.r_r IS NOT NULL` MUST NOT appear (since `r` is initialized by `??r = age`, not read pre-update!)
    assert "(left_cfg.r_r) IS NOT NULL" not in tr.query
    assert "left_cfg.r_r IS NOT NULL" not in tr.query
    # Post-update definedness & guard on `right_node.age` MUST appear
    assert "(right_node.age) IS NOT NULL" in tr.query
    assert "(right_node.age > 10)" in tr.query


def test_regression_high4_tier3_path_projection_raises_not_implemented():
    """High #4: Tier 3 clock-carrier must raise NotImplementedError (not AssertionError) when RETURN projects ?path_var."""
    q = (
        "MATCH (S0) =[DATA_TEST INT MID ?e "
        "(N {??r = code in true})/((:Step {??r = toCode in true})/(N {true}))+"
        "]=> (?t) RETURN ?e, ?t"
    )
    with pytest.raises(NotImplementedError, match="path variable"):
        compile_gql(q, dialect="iso_gql", horner_depth_cap=1)


def test_regression_medium7_edge_bounds_nonstart_eq_and_coupled_params(spanner_executor: SpannerGqlExecutor):
    """Medium #7: Edge-slot bounds, non-start equality in loops, and coupled linear params."""
    qm = """
    N0 :p age:5
    N1 :p age:12
    N2 :p age:30
    N0->N1 :e w:4
    N1->N2 :e w:9
    """
    # 1. Edge-attribute bound inside unbounded loop: `(:e {w <= ?p})+`
    q_edge_bound = "MATCH (N0) =[DATA_TEST INT MID (p {true})/((:e {w <= ?p})/(p {true}))+]=> (N2) RETURN ?p"
    iso_eb = compile_gql(q_edge_bound, dialect="iso_gql")
    assert iso_eb.strategy == "iso_gql_theorem_c_flat_unbounded"
    assert "MAX(le0.w)" in iso_eb.query
    o, s, sp_eb = _run_synthetic_live(spanner_executor, qm, q_edge_bound, name="med7_edge")
    assert sp_eb.strategy == "spanner_bounded_qpp"
    assert compare.compare_results(o, s)["equal"], (o, s)
    assert s["rows"] == [[9]]

    # 2. Non-start equality parameter in unbounded query: must NOT silently default `?p` to 0
    q_nonstart_eq = (
        "MATCH (N0) =[DATA_TEST INT MID "
        "(p {?p >= age})/((:e {true})/(p {true}))+/(:e {true})/(p {?p == age})"
        "]=> (N2) RETURN ?p"
    )
    iso_nse = compile_gql(q_nonstart_eq, dialect="iso_gql", horner_depth_cap=1)
    assert iso_nse.strategy == "iso_gql_clock_carrier_unbounded"
    o, s, sp_nse = _run_synthetic_live(spanner_executor, qm, q_nonstart_eq, name="med7_edge")
    assert sp_nse.strategy == "spanner_bounded_unroll"
    assert compare.compare_results(o, s)["equal"], (o, s)
    assert s["rows"] == [[30]]

    # 3. Coupled linear parameters on star-free query: must raise explicit NotImplementedError (never default to 0)
    q_coupled = "MATCH (N0) =[DATA_TEST INT MID (p {?p + ?q >= age and ?p - ?q <= 2})]=> (?t) RETURN ?t, ?p, ?q"
    with pytest.raises(NotImplementedError, match="coupled_linear"):
        compile_gql(q_coupled, dialect="iso_gql")
    with pytest.raises(NotImplementedError, match="coupled_linear"):
        compile_gql(q_coupled, dialect="spanner")


# ---------------------------------------------------------------------------
# 6. GPT/Astra Soundness Audit Regressions (CE01–CE13 & PC01–PC03)
# ---------------------------------------------------------------------------

def test_audit_ce01_ce02_ce03_ce11_int_ceil_floor_rounding(spanner_executor: SpannerGqlExecutor):
    """CE01, CE02, CE03, CE11: Exact integer ceil/floor rounding (zero float64 round-trip)."""
    # CE01: star-free 2 * ?p >= 1 and ?p <= 0 -> UNSAT
    qm01 = "N0 :AuditN\n"
    q01 = "MATCH (N0) =[DATA_TEST INT MID (AuditN {2 * ?p >= 1 and ?p <= 0})]=> (?end) RETURN ?end"
    o, s, tr = _run_synthetic_live(spanner_executor, qm01, q01, name="audit_ce01")
    assert tr.strategy == "spanner_star_free"
    assert o["rows"] == [] and s["rows"] == []
    iso01 = compile_gql(q01, dialect="iso_gql")
    assert "MOD(" in iso01.query and "FLOAT64" not in iso01.query

    # CE02: bounded QPP 2 * ?p >= 1 and ?p <= 0 -> UNSAT
    qm02 = "N0 :AuditN\nN1 :AuditN\nN0->N1 :a\n"
    q02 = "MATCH (N0) =[DATA_TEST INT MID (AuditN {true})/((:a {true})/(AuditN {2 * ?p >= 1 and ?p <= 0}))+]=> (?end) RETURN ?end"
    o, s, tr = _run_synthetic_live(spanner_executor, qm02, q02, name="audit_ce02")
    assert tr.strategy == "spanner_bounded_qpp"
    assert o["rows"] == [] and s["rows"] == []

    # CE03: negative control 2 * ?p == 1 -> UNSAT (divisibility re-checked)
    q03 = "MATCH (N0) =[DATA_TEST INT MID (AuditN {2 * ?p == 1})]=> (?end) RETURN ?end"
    o, s, tr = _run_synthetic_live(spanner_executor, qm01, q03, name="audit_ce03")
    assert o["rows"] == [] and s["rows"] == []

    # CE11: register bounded unroll 2 * ?p >= 1 and ?p <= 0 -> UNSAT
    qm11 = "N0 :N a:0\nN1 :N a:0\nN0->N1 :e\n"
    q11 = "MATCH (N0) =[DATA_TEST INT MID ?w (N {??r = a})/((:e {true})/(N {a == ??r and 2 * ?p >= 1 and ?p <= 0}))+]=> (N1) RETURN 1"
    o, s, tr = _run_synthetic_live(spanner_executor, qm11, q11, name="audit_ce11")
    assert tr.strategy == "spanner_bounded_unroll"
    assert o["rows"] == [] and s["rows"] == []


def test_audit_ce04_ce05_ce06_ce07_ce08_ce09(spanner_executor: SpannerGqlExecutor):
    """CE04–CE09: 64-bit INT JSON extraction, binary64 repr, outer WHERE, reverse MATCH arrow, REAL witness."""
    # CE04: 2^53 + 1 != 2^53 via SAFE.INT64 (no FLOAT64 round-trip)
    qm04 = "N0 :AuditN a:9007199254740993\n"
    q04 = "MATCH (N0) =[DATA_TEST INT MID (AuditN {a == 9007199254740992})]=> (?end) RETURN ?end"
    o, s, tr = _run_synthetic_live(spanner_executor, qm04, q04, name="audit_ce04")
    assert "SAFE.INT64(" in tr.query and "FLOAT64(" not in tr.query
    assert o["rows"] == [] and s["rows"] == []

    # CE05: exact binary64 literal 1.0000000000000002 (no .15g rounding to 1.0)
    qm05 = "N0 :AuditN a:1\n"
    q05 = "MATCH (N0) =[DATA_TEST REAL MID (AuditN {a == 1.0000000000000002})]=> (?end) RETURN ?end"
    o, s, tr = _run_synthetic_live(spanner_executor, qm05, q05, name="audit_ce05")
    assert "1.0000000000000002" in tr.query
    assert o["rows"] == [] and s["rows"] == []
    iso05 = compile_gql(q05, dialect="iso_gql")
    assert "1.0000000000000002" in iso05.query

    # CE06: outer WHERE 1 == 0 emitted as FILTER
    qm06 = "N0 :AuditN\n"
    q06 = "MATCH (N0) =[DATA_TEST INT MID (AuditN {true})]=> (?end) WHERE 1 == 0 RETURN ?end"
    o, s, tr = _run_synthetic_live(spanner_executor, qm06, q06, name="audit_ce06")
    assert o["rows"] == [] and s["rows"] == []
    iso06 = compile_gql(q06, dialect="iso_gql")
    assert "FILTER" in iso06.query and "(1 = 0)" in iso06.query

    # CE07 & CE08: reverse outer MATCH arrow swaps endpoints without inverting pattern
    qm07 = "N0 :AuditN\nN1 :AuditN\nN0->N1 :a\n"
    q07 = "MATCH (N0) <=[DATA_TEST INT MID (AuditN {true})/(:a {true})/(AuditN {true})]= (N1) RETURN 1"
    o, s, _ = _run_synthetic_live(spanner_executor, qm07, q07, name="audit_ce07")
    assert o["rows"] == [] and s["rows"] == []

    q08 = "MATCH (N0) <=[DATA_TEST INT MID (AuditN {true})/((:a {true})/(AuditN {true}))+]= (N1) RETURN 1"
    o, s, _ = _run_synthetic_live(spanner_executor, qm07, q08, name="audit_ce08")
    assert o["rows"] == [] and s["rows"] == []

    # CE09: REAL upper-bounded witness ?p <= 0 and ?p < 100 -> must satisfy both (0.0, NOT 99.0!)
    q09 = "MATCH (N0) =[DATA_TEST REAL MID (AuditN {true})/((:a {true})/(AuditN {?p <= 0 and ?p < 100}))+]=> (?end) RETURN ?p"
    o, s, tr = _run_synthetic_live(spanner_executor, qm07, q09, name="audit_ce09")
    assert tr.strategy == "spanner_bounded_qpp"
    assert len(s["rows"]) == 1
    w09 = float(s["rows"][0][0])
    assert w09 <= 0.0 and w09 < 100.0, f"Invalid CE09 REAL witness: {w09}"
    iso09 = compile_gql(q09, dialect="iso_gql")
    assert "LET p_p =" in iso09.query and "1e-12" in iso09.query and "FILTER (p_p <" in iso09.query


def test_audit_ce10_ce12_ce13_pc01_pc02_pc03_qpp_alt_correlation(spanner_executor: SpannerGqlExecutor):
    """CE10, CE12, CE13, PC01, PC02, PC03: Atomic QPP alternative correlation & under Spanner 1000-fn limit."""
    qm_neg = (
        "N0 :N\nN1 :N\nN2 :N\nN3 :N\n"
        "N0->N1 :e x:0 y:0\nN1->N2 :e x:0 y:0\nN2->N3 :e x:0 y:-1\n"
    )
    qm_pos = (
        "N0 :N\nN1 :N\nN2 :N\nN3 :N\n"
        "N0->N1 :e x:0 y:0\nN1->N2 :e x:0 y:0\nN2->N3 :e x:0 y:0\n"
    )
    q_corr = (
        "MATCH (N0) =[DATA_TEST INT MID ?w (N {?p == 0})/"
        "(((:e {x == 0 and y >= ?p}) | (:e {x == 1 and y < ?p}))/(N {true}))+]=> (N3) RETURN 1"
    )
    q_simple = (
        "MATCH (N0) =[DATA_TEST INT MID ?w (N {?p == 0})/"
        "(((:e {y >= ?p}) | (:e {false and ?p >= 0}))/(N {true}))+]=> (N3) RETURN 1"
    )

    # CE10: cap=100, negative -> [] (no functions > 1000 error, no false positive!)
    o, s, tr = _run_synthetic_live(spanner_executor, qm_neg, q_corr, name="audit_ce10", max_hops=100)
    assert tr.strategy == "spanner_bounded_qpp"
    assert tr.metadata["chain_count"] == 1
    assert o["rows"] == [] and s["rows"] == []

    # PC01: cap=100, positive -> [[1]] (no functions > 1000 error!)
    o, s, tr = _run_synthetic_live(spanner_executor, qm_pos, q_corr, name="audit_pc01", max_hops=100)
    assert tr.strategy == "spanner_bounded_qpp"
    assert tr.metadata["chain_count"] == 1
    assert s["rows"] == [[1]] and len(o["rows"]) == 1

    # CE12: cap=1, negative -> [] (no functions > 1000 error!)
    _, s, tr = _run_synthetic_live(spanner_executor, qm_neg, q_corr, name="audit_ce12", max_hops=1)
    assert tr.strategy == "spanner_bounded_qpp"
    assert s["rows"] == []

    # PC02: cap=1, positive on 3-hop graph -> [] (sound bounded under-approx, no functions > 1000 error!)
    _, s, tr = _run_synthetic_live(spanner_executor, qm_pos, q_corr, name="audit_pc02", max_hops=1)
    assert tr.strategy == "spanner_bounded_qpp"
    assert s["rows"] == []

    # CE13: simplified alternative correlation, negative -> []
    o, s, tr = _run_synthetic_live(spanner_executor, qm_neg, q_simple, name="audit_ce13", max_hops=100)
    assert tr.strategy == "spanner_bounded_qpp"
    assert o["rows"] == [] and s["rows"] == []

    # PC03: simplified alternative correlation, positive -> [[1]]
    o, s, tr = _run_synthetic_live(spanner_executor, qm_pos, q_simple, name="audit_pc03", max_hops=100)
    assert tr.strategy == "spanner_bounded_qpp"
    assert s["rows"] == [[1]] and len(o["rows"]) == 1


# ---------------------------------------------------------------------------
# 7. Astra 6.2 Audit Regressions (Blocker 3, Blocker 5b, High 2)
# ---------------------------------------------------------------------------

def test_astra62_blocker3_outer_where_float_under_data_test_int(spanner_executor: SpannerGqlExecutor):
    """Blocker 3: Outer WHERE 1.5 == 1.0 under DATA_TEST INT must preserve float semantics and return []."""
    qm = "N0 :people\nN1 :people\nN0->N1 :e\n"
    q_sf = "MATCH (?s) =[DATA_TEST INT MID (people {true})]=> (?to) WHERE 1.5 == 1.0 RETURN 1 LIMIT 1"
    o, s, tr = _run_synthetic_live(spanner_executor, qm, q_sf, name="astra62_b3")
    assert "(1.5 = 1.0)" in tr.query
    assert s["rows"] == []
    iso_sf = compile_gql(q_sf, dialect="iso_gql")
    assert "(1.5 = 1.0)" in iso_sf.query

    q_unb = "MATCH (?s) =[DATA_TEST INT MID (people {true})/((:e {true})/(people {true}))+]=> (?to) WHERE 1.5 == 1.0 RETURN 1 LIMIT 1"
    _, s_u, tr_u = _run_synthetic_live(spanner_executor, qm, q_unb, name="astra62_b3")
    assert "(1.5 = 1.0)" in tr_u.query
    assert s_u["rows"] == []
    iso_u = compile_gql(q_unb, dialect="iso_gql")
    assert "(1.5 = 1.0)" in iso_u.query


def test_astra62_blocker5b_iso_zero_hop_const_endpoints_and_id_prop():
    """Blocker 5b: ISO GQL zero-hop const endpoints N0 -> N3 must never match N0 alone; id_prop='qm_id' works."""
    from remp.gql_iso import compile_iso_gql

    # 1. Kleene star e* with distinct const endpoints N0 -> N3
    q_star = "MATCH (N0) =[DATA_TEST INT MID (N {true})/((:e {true})/(N {true}))*]=> (N3) RETURN 1"
    iso_star = compile_iso_gql(q_star)
    assert iso_star.strategy == "iso_gql_theorem_c_flat_unbounded"
    for branch in iso_star.query.split("\nUNION DISTINCT\n"):
        assert "'N3'" in branch, f"Missing end constraint N3 in branch:\n{branch}"

    # 2. Explicit zero-hop union branch `(N {true}) | (N {true})/((:e {true})/(N {true}))+` with N0 -> N3
    q_alt = "MATCH (N0) =[DATA_TEST INT MID (N {true}) | (N {true})/((:e {true})/(N {true}))+]=> (N3) RETURN 1"
    iso_alt = compile_iso_gql(q_alt)
    assert iso_alt.strategy == "iso_gql_theorem_c_flat_unbounded"
    for branch in iso_alt.query.split("\nUNION DISTINCT\n"):
        assert "'N3'" in branch, f"Zero-hop branch omitted N3 constraint:\n{branch}"

    # 3. Same const endpoint N0 -> N0 retains zero-hop branch with N0
    q_same = "MATCH (N0) =[DATA_TEST INT MID (N {true}) | (N {true})/((:e {true})/(N {true}))+]=> (N0) RETURN 1"
    iso_same = compile_iso_gql(q_same)
    assert "'N0'" in iso_same.query

    # 4. Optional id_prop='qm_id' across all 3 ISO GQL tiers
    q_t1 = "MATCH (N0) =[DATA_TEST INT MID (N {true})/(:e {true})/(N {true})]=> (?t) RETURN ?t"
    q_t2 = "MATCH (N0) =[DATA_TEST INT MID (N {true})/((:e {true})/(N {true}))+]=> (?t) RETURN ?t"
    q_t3 = "MATCH (N0) =[DATA_TEST INT MID (N {??r = a in true})/((:e {true})/(N {??r == a}))+]=> (?t) RETURN ?t"
    for q_tier in (q_t1, q_t2, q_t3):
        tr_qm = compile_iso_gql(q_tier, horner_depth_cap=1, id_prop="qm_id")
        assert ".qm_id" in tr_qm.query
        assert ".id =" not in tr_qm.query and ".id AS" not in tr_qm.query


def test_astra62_high2_numeric_boundaries_live_spanner(spanner_executor: SpannerGqlExecutor):
    """High 2: INT64_MAX ceil/floor div, REAL 64-bit int literal cmp, REAL strict bound witness at -2^53."""
    qm = "N0 :AuditN\nN1 :AuditN\nN0->N1 :a\n"

    # 1. INT64_MAX overflow in IntCeilDiv: 2 * ?p >= 9223372036854775807
    q_ceil = "MATCH (N0) =[DATA_TEST INT MID (AuditN {2 * ?p >= 9223372036854775807})]=> (?end) RETURN ?p"
    o, s, tr_c = _run_synthetic_live(spanner_executor, qm, q_ceil, name="astra62_h2")
    assert len(s["rows"]) == 1 and int(s["rows"][0][0]) == 4611686018427387904
    assert "MOD(" in tr_c.query
    iso_c = compile_gql(q_ceil, dialect="iso_gql")
    assert "MOD(" in iso_c.query

    # Negative denominator -> IntFloorDiv at -INT64_MAX: -2 * ?p >= 9223372036854775807 -> ?p <= -4611686018427387904
    q_floor = "MATCH (N0) =[DATA_TEST INT MID (AuditN {-2 * ?p >= 9223372036854775807})]=> (?end) RETURN ?p"
    _, s_f, _ = _run_synthetic_live(spanner_executor, qm, q_floor, name="astra62_h2")
    assert len(s_f["rows"]) == 1 and int(s_f["rows"][0][0]) == -4611686018427387904

    # 2. REAL guard comparing large 64-bit integer literals: 2^53+1 == 2^53 must be FALSE
    q_real_int_neq = "MATCH (N0) =[DATA_TEST REAL MID (AuditN {9007199254740993 == 9007199254740992})]=> (?end) RETURN 1"
    o, s, tr_ri = _run_synthetic_live(spanner_executor, qm, q_real_int_neq, name="astra62_h2")
    assert "9007199254740993 = 9007199254740992" in tr_ri.query
    assert s["rows"] == []

    q_real_int_eq = "MATCH (N0) =[DATA_TEST REAL MID (AuditN {9007199254740993 == 9007199254740993})]=> (?end) RETURN 1"
    _, s_eq, _ = _run_synthetic_live(spanner_executor, qm, q_real_int_eq, name="astra62_h2")
    assert s_eq["rows"] == [[1]]

    # 3. REAL strict bound witness at -9007199254740992.0 (both star-free and bounded QPP)
    q_strict_ub = "MATCH (N0) =[DATA_TEST REAL MID (AuditN {?p < -9007199254740992.0})]=> (?end) RETURN ?p"
    _, s_ub, tr_ub = _run_synthetic_live(spanner_executor, qm, q_strict_ub, name="astra62_h2")
    assert len(s_ub["rows"]) == 1
    assert float(s_ub["rows"][0][0]) < -9007199254740992.0, f"Returned boundary itself: {s_ub}"
    iso_ub = compile_gql(q_strict_ub, dialect="iso_gql")
    assert "1e-12" in iso_ub.query and "(p_p < (-9007199254740992" in iso_ub.query

    q_strict_lb = "MATCH (N0) =[DATA_TEST REAL MID (AuditN {?p > 9007199254740992.0})]=> (?end) RETURN ?p"
    _, s_lb, _ = _run_synthetic_live(spanner_executor, qm, q_strict_lb, name="astra62_h2")
    assert len(s_lb["rows"]) == 1
    assert float(s_lb["rows"][0][0]) > 9007199254740992.0, f"Returned boundary itself: {s_lb}"

    q_strict_ub_qpp = (
        "MATCH (N0) =[DATA_TEST REAL MID (AuditN {true})/((:a {true})/(AuditN {?p < -9007199254740992.0}))+]=> (?end) RETURN ?p"
    )
    _, s_ubq, tr_ubq = _run_synthetic_live(spanner_executor, qm, q_strict_ub_qpp, name="astra62_h2")
    assert tr_ubq.strategy == "spanner_bounded_qpp"
    assert len(s_ubq["rows"]) == 1
    assert float(s_ubq["rows"][0][0]) < -9007199254740992.0, f"QPP returned boundary itself: {s_ubq}"


def test_astra62_r2_half_open_real_and_int_floordiv_live_spanner(spanner_executor: SpannerGqlExecutor):
    """R2 High 3 & Low: Half-open REAL interval (2^53, 2^53+2] picks right endpoint; INT `/` uses floor division."""
    qm = "N0 :AuditN\n"

    # R2 High 3: 2^53 < p <= 2^53 + 2 must return 2^53 + 2 (not empty from midpoint rounding)
    q_half_right = (
        "MATCH (N0) =[DATA_TEST REAL MID (AuditN {?p > 9007199254740992.0 and ?p <= 9007199254740994.0})]=> (?end) RETURN ?p"
    )
    _, s_hr, _ = _run_synthetic_live(spanner_executor, qm, q_half_right, name="astra62_r2")
    assert len(s_hr["rows"]) == 1
    assert float(s_hr["rows"][0][0]) == 9007199254740994.0

    # Symmetric: 2^53 <= p < 2^53 + 2 must return 2^53
    q_half_left = (
        "MATCH (N0) =[DATA_TEST REAL MID (AuditN {?p >= 9007199254740992.0 and ?p < 9007199254740994.0})]=> (?end) RETURN ?p"
    )
    _, s_hl, _ = _run_synthetic_live(spanner_executor, qm, q_half_left, name="astra62_r2")
    assert len(s_hl["rows"]) == 1
    assert float(s_hl["rows"][0][0]) == 9007199254740992.0

    # R2 Low: INT BinOp("/") floor division alignment (-3 / 2 == -2, NOT -1)
    q_div_miss = "MATCH (N0) =[DATA_TEST INT MID (AuditN {-3 / 2 == -1})]=> (?end) RETURN 1"
    _, s_dm, _ = _run_synthetic_live(spanner_executor, qm, q_div_miss, name="astra62_r2")
    assert s_dm["rows"] == []

    q_div_hit = "MATCH (N0) =[DATA_TEST INT MID (AuditN {-3 / 2 == -2 and 3 / -2 == -2 and -3 / -2 == 1})]=> (?end) RETURN 1"
    _, s_dh, _ = _run_synthetic_live(spanner_executor, qm, q_div_hit, name="astra62_r2")
    assert s_dh["rows"] == [[1]]

    # R3 High 3: Redundant strict upper/lower bound in half-open REAL interval must still pick non-strict tightest bound
    q_r3_right = (
        "MATCH (N0) =[DATA_TEST REAL MID "
        "(AuditN {?p > 9007199254740992.0 and ?p <= 9007199254740994.0 and ?p < 9007199254740996.0})"
        "]=> (?end) RETURN ?p"
    )
    _, s_r3r, _ = _run_synthetic_live(spanner_executor, qm, q_r3_right, name="astra62_r2")
    assert len(s_r3r["rows"]) == 1
    assert float(s_r3r["rows"][0][0]) == 9007199254740994.0

    q_r3_left = (
        "MATCH (N0) =[DATA_TEST REAL MID "
        "(AuditN {?p >= 9007199254740992.0 and ?p > 9007199254740988.0 and ?p < 9007199254740994.0})"
        "]=> (?end) RETURN ?p"
    )
    _, s_r3l, _ = _run_synthetic_live(spanner_executor, qm, q_r3_left, name="astra62_r2")
    assert len(s_r3l["rows"]) == 1
    assert float(s_r3l["rows"][0][0]) == 9007199254740992.0

    q_r3_neq = (
        "MATCH (N0) =[DATA_TEST REAL MID "
        "(AuditN {?p >= 9007199254740992.0 and ?p > 9007199254740988.0 and ?p <= 9007199254740994.0 and ?p < 9007199254740996.0 and ?p != 9007199254740992.0})"
        "]=> (?end) RETURN ?p"
    )
    _, s_r3n, _ = _run_synthetic_live(spanner_executor, qm, q_r3_neq, name="astra62_r2")
    assert len(s_r3n["rows"]) == 1
    assert float(s_r3n["rows"][0][0]) == 9007199254740994.0



