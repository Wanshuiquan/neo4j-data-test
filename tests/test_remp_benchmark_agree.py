"""Live 4-Engine 864/864 Consistency Suite for the Unified Source-REMP Benchmark Compiler.

Verifies that ALL 288 authoritative `MillenniumDB/evaluation/query_suite.py` MQL queries
(12 constraints D1-D12 x 12 templates Q1-Q12 x 2 profiles simple/complex) compiled purely
from parsed MQL AST/Automaton via `remp.benchmark.compile_benchmark_remp(...)` achieve
exact hit/no-hit agreement against live MillenniumDB across ALL THREE live target engines:

  1. Live MillenniumDB (`MillenniumDB/build/Release/bin/mdb`) — authoritative source oracle
  2. Live DuckDB 1.4.4 + DuckPGQ (`sqlpgq` with `GRAPH_TABLE` + `WITH RECURSIVE`) — 288/288
  3. Live Neo4j 5.26 (`cypher`) — 288/288
  4. Live Spanner Omni 2026.r2.1-beta (`spanner`) — 288/288
  Total live agreement checks: 288 x 3 = 864/864!

Also verifies:
  - Pure ISO/IEC 39075 GQL (`iso_gql`) compilation on all 288 Pokec MQLs (0 errors, 0 hop caps)
  - 6-dataset (`pokec`, `ldbc01`, `ldbc10`, `icij-leak`, `paradise`, `telecom`) compilation
  - `--translator remp` export & metadata (`translator: "remp"`, `source_sha256`) in
    `benchmark_millennium_queries.py`.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from typing import Any

import duckdb
import pytest

EVAL_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = EVAL_ROOT.parent
SRC_DIR = EVAL_ROOT / "src"
AGREE_DIR = EVAL_ROOT / "test" / "agree"
MDB_BIN = REPO_ROOT / "MillenniumDB" / "build" / "Release" / "bin" / "mdb"
DUCKPGQ_EXT = Path(
    os.environ.get(
        "AGREE_DUCKPGQ_EXTENSION",
        str(Path.home() / ".duckdb" / "extensions" / "v1.4.4" / "linux_amd64" / "duckpgq.duckdb_extension"),
    )
)

for _p in (str(SRC_DIR), str(AGREE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import benchmark_millennium_queries
from benchmark_millennium_queries import export_work, parse_args, workload_files, workload_fingerprint
from convert_qm_to_csv import parse_qm_line
from millennium_queries import PROPERTY_GRAPH_DDL, source_specs
from native import Millennium
from prepare_millennium_duckdb import prepare as prepare_duckdb
from remp import BenchmarkTranslation, build_source_remp, compile_benchmark_remp


# ---------------------------------------------------------------------------
# Compact, Rich Pokec-Schema Benchmark Graph (.qm)
# ---------------------------------------------------------------------------
# Contains:
#   - N0..N4: main rich connected component with Follow/Favorite/FollowAnonymously,
#     increasing AGE/completion_percentage, cycle (N1->N0), self-loop (N2->N2),
#     and both hitting & non-hitting paths for D1-D12.
#   - N5..N7: C1/C2 counterexample subgraph (non-monotone steps, small endpoint gap,
#     slot-register reset test).
#   - N8..N11: negative & zero-value subgraph (AGE=0, completion_percentage=0,
#     negative completion_percentage for D8/D9/D12 sign/zero checks).
#   - N12..N14: missing-attribute (NULL) subgraph (C5/C6 definedness checks:
#     N13 lacks completion_percentage; N14 lacks AGE).
#   - N15: isolated zero-hop start node (AGE:50 completion_percentage:0, no outgoing edges;
#     exercises zero-hop acceptance on Q2/Q5/Q7/Q11 and misses on non-zero-hop templates).
#   - N16: isolated zero-hop D5-hitting start node (AGE:10 completion_percentage:10, d=0).
BENCHMARK_POKEC_QM = """\
N0:people AGE:10 completion_percentage:10
N1:people AGE:15 completion_percentage:12
N2:people AGE:20 completion_percentage:14
N3:people AGE:30 completion_percentage:16
N4:people AGE:10 completion_percentage:10
N5:people AGE:10 completion_percentage:10
N6:people AGE:16 completion_percentage:10
N7:people AGE:13 completion_percentage:10
N8:people AGE:0 completion_percentage:0
N9:people AGE:5 completion_percentage:5
N10:people AGE:5 completion_percentage:-5
N11:people AGE:0 completion_percentage:10
N12:people AGE:20 completion_percentage:20
N13:people AGE:25
N14:people completion_percentage:30
N15:people AGE:50 completion_percentage:0
N16:people AGE:10 completion_percentage:10
N17:people AGE:150 completion_percentage:150
N0->N1 :Follow
N1->N2 :Favorite
N2->N3 :FollowAnonymously
N1->N0 :Follow
N2->N2 :FollowAnonymously
N0->N4 :Follow
N4->N4 :Favorite
N4->N4 :FollowAnonymously
N5->N6 :Follow
N6->N7 :Favorite
N7->N5 :FollowAnonymously
N8->N9 :Follow
N8->N10 :Favorite
N9->N10 :FollowAnonymously
N11->N12 :Follow
N12->N13 :Follow
N13->N14 :Favorite
N12->N17 :FollowAnonymously
N16->N16 :Favorite
"""

CONSTRAINTS: tuple[str, ...] = tuple(f"D{i}" for i in range(1, 13))
PROFILES: tuple[str, ...] = ("simple", "complex")
TEMPLATES: tuple[int, ...] = tuple(range(1, 13))


def _start_node_for_case(constraint: str, template: int, profile: str) -> str:
    """Deterministically assign start nodes across the 288 cases to exercise:
      - rich hits & misses across every D1-D12 family,
      - zero-hop nodes (N15, N16),
      - C1/C2 counterexample subgraph (N5),
      - zero/negative subgraph (N8, N11),
      - missing-attribute NULL subgraph (N12).
    """
    # Use N15 (isolated dead-end, d=50) on T3/T6/T8/T9/T10/T12 for select cases to guarantee
    # misses even for D1/D2/D7/D10/D11, and N5/N8/N12 on specific templates to stress C1-C6.
    if template == 3 and profile == "complex" and constraint in ("D1", "D2", "D3", "D5", "D7", "D8", "D9", "D10", "D11", "D12"):
        return "N15"
    if template == 6 and profile == "simple" and constraint in ("D8", "D9", "D12"):
        return "N8"
    if template == 8 and profile == "complex" and constraint in ("D4", "D5", "D6"):
        return "N5"
    if template == 9 and profile == "simple" and constraint in ("D1", "D2", "D7", "D8", "D9", "D10", "D11", "D12"):
        return "N12"
    if template == 11 and profile == "simple" and constraint == "D5":
        return "N0"
    if template == 2 and profile == "complex" and constraint in ("D4", "D5", "D6"):
        return "N15"
    if template == 4 and profile == "simple" and constraint == "D4":
        return "N5"
    return "N0"


def _build_all_288_cases() -> list[tuple[str, int, str, str, str]]:
    """Return all 288 `(constraint, template, profile, start_node, mql_source)` cases for Pokec."""
    spec = source_specs()["pokec"]
    cases: list[tuple[str, int, str, str, str]] = []
    for constraint in CONSTRAINTS:
        for profile in PROFILES:
            for template in TEMPLATES:
                start_node = _start_node_for_case(constraint, template, profile)
                mql = build_source_remp(
                    spec,
                    constraint,
                    template,
                    profile=profile,
                    mode="mid",
                    start_node=start_node,
                )
                cases.append((constraint, template, profile, start_node, mql))
    assert len(cases) == 288
    return cases


# ---------------------------------------------------------------------------
# Session Fixtures: Isolated Live MDB, Neo4j, Spanner Omni, DuckPGQ
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def pokec_spec():
    return source_specs()["pokec"]


@pytest.fixture(scope="module")
def all_288_cases():
    return _build_all_288_cases()


@pytest.fixture(scope="module")
def qm_file(tmp_path_factory) -> Path:
    d = tmp_path_factory.mktemp("remp_bench_qm")
    p = d / "pokec_bench.qm"
    p.write_text(BENCHMARK_POKEC_QM, encoding="utf-8")
    return p


@pytest.fixture(scope="module")
def mdb_results(qm_file: Path, all_288_cases) -> dict[tuple[str, int, str], int]:
    """Execute all 288 authoritative `query_suite.py` MQLs on live MillenniumDB."""
    if not MDB_BIN.is_file():
        pytest.skip(f"MillenniumDB binary not found at {MDB_BIN}")
    results: dict[tuple[str, int, str], int] = {}
    with tempfile.TemporaryDirectory(prefix="cpq-remp-mdb-") as tmpdir:
        with Millennium(MDB_BIN, qm_file, Path(tmpdir) / "mdb", timeout=30) as mdb:
            for constraint, template, profile, _start, mql in all_288_cases:
                res = mdb.query(mql)
                results[(constraint, template, profile)] = 1 if res["rows"] else 0
    return results


def _neo4j_config() -> tuple[str, str, str]:
    uri = os.environ.get("AGREE_NEO4J_URI", "bolt://127.0.0.1:17687")
    user = os.environ.get("AGREE_NEO4J_USER", "neo4j")
    password = os.environ.get("AGREE_NEO4J_PASSWORD", "agree_test_pass")
    return uri, user, password


def _parse_benchmark_qm(qm_text: str) -> tuple[list[tuple[str, tuple[str, ...], dict[str, Any]]], list[tuple[str, str, str]]]:
    """Parse `.qm` using the exact same `parse_qm_line` used by `prepare_millennium_duckdb`."""
    nodes: list[tuple[str, tuple[str, ...], dict[str, Any]]] = []
    edges: list[tuple[str, str, str]] = []
    for lineno, raw in enumerate(qm_text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        rec = parse_qm_line(line, Path("<memory>"), lineno)
        if rec is None:
            continue
        if rec[0] == "node":
            _, label, props, _types, _orig, nid, _ = rec
            parsed_props: dict[str, Any] = {}
            for k, v in props.items():
                try:
                    parsed_props[k] = int(v)
                except (ValueError, TypeError):
                    try:
                        parsed_props[k] = float(v)
                    except (ValueError, TypeError):
                        parsed_props[k] = v
            nodes.append((nid, (label,), parsed_props))
        elif rec[0] == "edge":
            _, kind, _props, _types, _orig, src, dst = rec
            edges.append((src, dst, kind))
    return nodes, edges


def _load_pokec_into_neo4j(driver: Any, qm_text: str) -> None:
    nodes, edges = _parse_benchmark_qm(qm_text)
    with driver.session() as session:
        session.run("MATCH (n) DETACH DELETE n").consume()
        for nid, node_labels, node_props in nodes:
            labels = ":".join(f"`{lbl}`" for lbl in node_labels)
            props: dict[str, Any] = {"qm_id": nid}
            for k, v in node_props.items():
                props[k] = v
            session.run(f"CREATE (n:{labels}) SET n = $props", props=props).consume()
        for src, dst, kind in edges:
            etype = f"`{kind}`"
            session.run(
                f"MATCH (s {{qm_id: $src}}), (t {{qm_id: $dst}}) CREATE (s)-[:{etype}]->(t)",
                src=src,
                dst=dst,
            ).consume()


def _load_pokec_into_spanner(endpoint: str, qm_text: str, *, integer_mode: bool, db_name: str):
    from google.cloud import spanner

    client = spanner.Client(
        project="default",
        experimental_host=endpoint,
        use_plain_text=True,
        instance_type="omni",
    )
    inst = client.instance("default")
    db = inst.database(db_name)
    if db.exists():
        db.drop()

    num_type = "INT64" if integer_mode else "FLOAT64"
    ddl = [
        f"""CREATE TABLE cpq_nodes (
          id INT64 NOT NULL,
          qm_id STRING(MAX) NOT NULL,
          label STRING(MAX) NOT NULL,
          x {num_type},
          y {num_type}
        ) PRIMARY KEY (id)""",
        """CREATE TABLE cpq_edges (
          edge_id INT64 NOT NULL,
          src INT64 NOT NULL,
          dst INT64 NOT NULL,
          kind STRING(MAX) NOT NULL,
          CONSTRAINT cpq_edges_src_fk FOREIGN KEY (src) REFERENCES cpq_nodes (id),
          CONSTRAINT cpq_edges_dst_fk FOREIGN KEY (dst) REFERENCES cpq_nodes (id)
        ) PRIMARY KEY (src, dst, edge_id)""",
        """CREATE PROPERTY GRAPH cpq_graph
          NODE TABLES (cpq_nodes PROPERTIES ALL COLUMNS DYNAMIC LABEL (label))
          EDGE TABLES (
            cpq_edges
              SOURCE KEY (src) REFERENCES cpq_nodes (id)
              DESTINATION KEY (dst) REFERENCES cpq_nodes (id)
              PROPERTIES ALL COLUMNS DYNAMIC LABEL (kind)
          )""",
    ]
    db = inst.database(db_name, ddl_statements=ddl)
    db.create().result(timeout=60)

    nodes, edges = _parse_benchmark_qm(qm_text)
    id_map: dict[str, int] = {}
    node_rows = []
    for idx, (nid, node_labels, node_props) in enumerate(nodes):
        id_map[nid] = idx
        lbl = node_labels[0].lower() if node_labels else ""
        x_val = node_props.get("AGE")
        y_val = node_props.get("completion_percentage")
        if integer_mode:
            x_val = int(x_val) if x_val is not None else None
            y_val = int(y_val) if y_val is not None else None
        else:
            x_val = float(x_val) if x_val is not None else None
            y_val = float(y_val) if y_val is not None else None
        node_rows.append((idx, nid, lbl, x_val, y_val))

    edge_rows = []
    for eidx, (src, dst, kind) in enumerate(edges):
        edge_rows.append((eidx, id_map[src], id_map[dst], kind.lower()))

    with db.batch() as batch:
        batch.insert("cpq_nodes", ["id", "qm_id", "label", "x", "y"], node_rows)
        batch.insert("cpq_edges", ["edge_id", "src", "dst", "kind"], edge_rows)

    return client, db


# ---------------------------------------------------------------------------
# 1. Non-Trivial Hit/Miss Coverage & Compilation Sanity Tests
# ---------------------------------------------------------------------------

def test_mdb_oracle_has_hits_and_misses_for_every_constraint(mdb_results):
    assert len(mdb_results) == 288
    total_hits = sum(mdb_results.values())
    total_misses = 288 - total_hits
    assert total_hits > 0 and total_misses > 0
    for c in CONSTRAINTS:
        vals = [v for (con, _t, _p), v in mdb_results.items() if con == c]
        assert len(vals) == 24
        hits = sum(vals)
        misses = 24 - hits
        assert hits > 0, f"Constraint {c} had 0 MDB hits across 24 cases"
        assert misses > 0, f"Constraint {c} had 0 MDB misses across 24 cases"


def test_iso_gql_compilation_all_288_no_hop_caps(pokec_spec, all_288_cases):
    for constraint, template, profile, _start, mql in all_288_cases:
        tr = compile_benchmark_remp(mql, "iso_gql", spec=pokec_spec)
        assert isinstance(tr, BenchmarkTranslation)
        assert tr.target == "iso_gql"
        assert tr.bounded_max_hops is None, f"Unexpected hop cap on {constraint} T{template} {profile}"
        assert tr.queries
        combined = "\n".join(tr.queries)
        for q in tr.queries:
            assert q.strip()
            assert "{1,100}" not in q and "{0,100}" not in q
        # Verify full data predicates are preserved (never stripped to structural-only!)
        assert "AGE" in combined, f"Missing attribute predicate on {constraint} T{template} {profile}"
        if constraint in ("D1", "D2", "D3", "D4", "D5", "D6"):
            assert any(op in combined for op in ("<=", ">=", "<>")), (
                f"Missing comparison predicate in iso_gql for {constraint} T{template} {profile}"
            )


def test_benchmark_compiler_rejects_unsupported_edge_cases(tmp_path):
    # High #2: --translator remp must reject explicit --max-depth
    specs = source_specs()
    args = SimpleNamespace(
        engine="duckpgq",
        datasets=["pokec"],
        arith="lra",
        query_profile="complex",
        constraint="D1",
        template=3,
        max_depth=3,
        register_semantics="intended",
        start_ids=["N0"],
        spanner_max_hops=100,
        export_dir=tmp_path / "bad_export",
        translator="remp",
    )
    with pytest.raises(ValueError, match="unbounded mode"):
        export_work(args, specs, "sqlpgq")

    # Medium #3: strict REAL parameter inequality raises NotImplementedError
    strict_real_mql = (
        "MATCH (N0) =[DATA_TEST REAL MID ?e "
        "(people {AGE < ?x})/((:Follow {true})/(people {AGE > ?x}))"
        "]=> (?to) RETURN 1 LIMIT 1"
    )
    with pytest.raises(NotImplementedError, match="Strict REAL"):
        compile_benchmark_remp(strict_real_mql, "sqlpgq")

    # Edge predicates require separate support from node predicates.
    edge_guard_mql = (
        "MATCH (N0) =[DATA_TEST REAL MID ?e "
        "(people {AGE >= 0})/((:Follow {w >= 5})/(people {AGE >= 0}))"
        "]=> (?to) RETURN 1 LIMIT 1"
    )
    with pytest.raises(NotImplementedError, match="edge guards"):
        compile_benchmark_remp(edge_guard_mql, "cypher")


def test_reverse_walk_can_reuse_the_same_relationship_in_distinct_steps():
    mql = (
        "MATCH (N0) =[DATA_TEST INT MID ?e "
        "(person {true})/(:linked {true})/(tag {true})/(^:linked {true})/(person {true})"
        "]=> (N0) RETURN 1 LIMIT 1"
    )
    cypher, = compile_benchmark_remp(mql, "cypher").queries
    assert "MATCH (n0)-[:`linked`]->(n1:`tag`)\nMATCH (n1)<-[:`linked`]-(n2:`person`)" in cypher
    spanner, = compile_benchmark_remp(mql, "spanner").queries
    assert "(s)-[e0]->(m1)<-[e1]-(t)" in spanner
    translation = compile_benchmark_remp(mql, "sql")
    with duckdb.connect(":memory:") as con:
        con.execute("CREATE TABLE cpq_nodes(id INT, qm_id VARCHAR, labels VARCHAR)")
        con.execute("INSERT INTO cpq_nodes VALUES (0,'N0','|person|'), (1,'N1','|tag|')")
        con.execute("CREATE TABLE cpq_edges AS SELECT 0 AS src, 1 AS dst, 'linked' AS kind")
        assert con.execute(translation.queries[0]).fetchall() == [(1,)]


def test_mixed_direction_repeat_matches_direction_and_target_label_together():
    pattern = (
        "(person {true})/"
        "(((:linked {true})/(person {true}))|((^:linked {true})/(tag {true})))+"
    )

    def query(target):
        return f"MATCH (N0) =[DATA_TEST INT MID ?e {pattern}]=> ({target}) RETURN 1 LIMIT 1"

    cypher, = compile_benchmark_remp(query("N2"), "cypher").queries
    assert "MATCH p0=(n0)-[:`linked`*1..]-(end1)" in cypher
    assert "'person' IN labels(nodes(p0)[j]) AND endNode(relationships(p0)[j - 1]) = nodes(p0)[j]" in cypher
    assert "'tag' IN labels(nodes(p0)[j]) AND startNode(relationships(p0)[j - 1]) = nodes(p0)[j]" in cypher
    spanner, = compile_benchmark_remp(query("N2"), "spanner").queries
    assert "((u0)-[e0]-(v0)){1,100}" in spanner
    assert "v0[SAFE_OFFSET(i)].label = 'person' AND e0[SAFE_OFFSET(i)].dst = v0[SAFE_OFFSET(i)].id" in spanner
    assert "v0[SAFE_OFFSET(i)].label = 'tag' AND e0[SAFE_OFFSET(i)].src = v0[SAFE_OFFSET(i)].id" in spanner
    with duckdb.connect(":memory:") as con:
        con.execute("CREATE TABLE cpq_nodes(id INT, qm_id VARCHAR, labels VARCHAR)")
        con.execute("INSERT INTO cpq_nodes VALUES (0,'N0','|person|'), (1,'N1','|person|'), (2,'N2','|tag|'), (3,'N3','|tag|')")
        con.execute("CREATE TABLE cpq_edges AS SELECT * FROM (VALUES (0,1,'linked'), (2,1,'linked'), (1,3,'linked')) t(src,dst,kind)")
        assert con.execute(compile_benchmark_remp(query("N2"), "sql").queries[0]).fetchall() == [(1,)]
        assert con.execute(compile_benchmark_remp(query("N3"), "sql").queries[0]).fetchall() == []


def test_leaks_packed_labels_match_whole_label_tokens():
    spec = source_specs()["icij-leak"]
    mql = "MATCH (N0) =[DATA_TEST INT MID ?e (Entity {true})/(^:officer_of {true})/(Officer {true})]=> ({end}) RETURN 1 LIMIT 1"
    spanner, = compile_benchmark_remp(mql.replace("{end}", "N1"), "spanner", spec=spec).queries
    cypher, = compile_benchmark_remp(mql.replace("{end}", "N1"), "cypher", spec=spec).queries
    assert "STRPOS(CONCAT(':', t.label, ':'), ':officer:') > 0" in spanner
    assert "(n1:`Officer`)" in cypher
    with duckdb.connect(":memory:") as con:
        con.execute("CREATE TABLE cpq_nodes(id INT, qm_id VARCHAR, labels VARCHAR)")
        con.execute("INSERT INTO cpq_nodes VALUES (0,'N0','|Entity|'), (1,'N1','|Intermediary:Officer|'), (2,'N2','|Intermediary:OfficerSuffix|'), (3,'N3','|Officer|')")
        con.execute("CREATE TABLE cpq_edges AS SELECT * FROM (VALUES (1,0,'officer_of'), (2,0,'officer_of'), (3,0,'officer_of')) t(src,dst,kind)")
        for end, expected in (("N1", [(1,)]), ("N2", []), ("N3", [(1,)])):
            query, = compile_benchmark_remp(mql.replace("{end}", end), "sql", spec=spec).queries
            assert con.execute(query).fetchall() == expected


def test_six_datasets_compile_cleanly_all_4_targets():
    specs = source_specs()
    for ds_name in ("pokec", "ldbc01", "ldbc10", "icij-leak", "paradise", "telecom"):
        spec = specs[ds_name]
        for constraint in CONSTRAINTS:
            for template in (1, 3, 7, 12):
                mql = build_source_remp(spec, constraint, template, profile="complex")
                for target in ("cypher", "sqlpgq", "spanner", "iso_gql"):
                    tr = compile_benchmark_remp(mql, target, spec=spec)
                    assert tr.queries
                    assert tr.source_sha256 == hashlib.sha256(mql.encode("utf-8")).hexdigest()


def test_benchmark_runner_translator_remp_export(tmp_path):
    specs = source_specs()
    export_dir = tmp_path / "remp_export"
    args = SimpleNamespace(
        engine="duckpgq",
        datasets=["pokec"],
        arith="lra",
        query_profile="complex",
        constraint="D1",
        template=3,
        max_depth=None,
        register_semantics="intended",
        start_ids=["N0"],
        spanner_max_hops=100,
        export_dir=export_dir,
        translator="remp",
    )
    count = export_work(args, specs, "sqlpgq")
    assert count == 1
    manifests = list(export_dir.glob("*.json"))
    assert len(manifests) == 1
    data = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert data["translator"] == "remp"
    assert isinstance(data["source_sha256"], str) and len(data["source_sha256"]) == 64
    assert data["status"] == "ready"
    sql_text = (export_dir / data["query_file"]).read_text(encoding="utf-8")
    assert "GRAPH_TABLE" in sql_text
    assert "WITH RECURSIVE" in sql_text


# ---------------------------------------------------------------------------
# 2. Live Neo4j 5.26: 288/288 Exact Agreement with Live MillenniumDB
# ---------------------------------------------------------------------------

def test_live_neo4j_288_agreement(pokec_spec, all_288_cases, mdb_results):
    try:
        from neo4j import GraphDatabase
    except ImportError as exc:
        pytest.skip(f"neo4j driver not installed in this venv: {exc}")

    uri, user, password = _neo4j_config()
    driver = GraphDatabase.driver(uri, auth=(user, password))
    try:
        with driver.session() as s:
            s.run("RETURN 1").single()
    except Exception as exc:
        driver.close()
        pytest.skip(f"Live Neo4j unavailable at {uri}: {exc}")

    try:
        _load_pokec_into_neo4j(driver, BENCHMARK_POKEC_QM)
        mismatches: list[str] = []
        hits = 0
        with driver.session() as session:
            for constraint, template, profile, _start, mql in all_288_cases:
                tr = compile_benchmark_remp(
                    mql,
                    "cypher",
                    spec=pokec_spec,
                    register_semantics="intended",
                )
                actual = 0
                for q in tr.queries:
                    rec = session.run(q).single()
                    if rec is not None:
                        actual = 1
                        break
                expected = mdb_results[(constraint, template, profile)]
                hits += actual
                if actual != expected:
                    mismatches.append(
                        f"{constraint} T{template:02d} {profile}: cypher={actual} != mdb={expected}"
                    )
        assert not mismatches, f"Neo4j Cypher mismatches ({len(mismatches)}/288):\n" + "\n".join(mismatches[:20])
        assert hits == sum(mdb_results.values())
    finally:
        driver.close()


# ---------------------------------------------------------------------------
# 3. Live Spanner Omni 2026.r2.1-beta: 288/288 Exact Agreement with Live MDB
# ---------------------------------------------------------------------------

def test_live_spanner_288_agreement(pokec_spec, all_288_cases, mdb_results):
    try:
        from google.cloud import spanner as _spanner_mod  # noqa: F401
    except ImportError as exc:
        pytest.skip(f"google-cloud-spanner not installed in this venv: {exc}")

    endpoint = os.environ.get("AGREE_SPANNER_ENDPOINT", "127.0.0.1:15000")
    tag = hashlib.sha256(BENCHMARK_POKEC_QM.encode("utf-8")).hexdigest()[:10]
    real_db_name = f"remp_bench_real_{tag}"
    int_db_name = f"remp_bench_int_{tag}"

    client_r, db_real = _load_pokec_into_spanner(endpoint, BENCHMARK_POKEC_QM, integer_mode=False, db_name=real_db_name)
    client_i, db_int = _load_pokec_into_spanner(endpoint, BENCHMARK_POKEC_QM, integer_mode=True, db_name=int_db_name)

    try:
        mismatches: list[str] = []
        hits = 0
        with db_real.snapshot(multi_use=True) as snap_real, db_int.snapshot(multi_use=True) as snap_int:
            for constraint, template, profile, _start, mql in all_288_cases:
                tr = compile_benchmark_remp(
                    mql,
                    "spanner",
                    spec=pokec_spec,
                    spanner_max_hops=6,
                    register_semantics="intended",
                )
                snap = snap_int if tr.numeric_mode == "INT" else snap_real
                actual = 0
                for q in tr.queries:
                    rows = list(snap.execute_sql(q))
                    if rows:
                        actual = 1
                        break
                expected = mdb_results[(constraint, template, profile)]
                hits += actual
                if actual != expected:
                    mismatches.append(
                        f"{constraint} T{template:02d} {profile}: spanner={actual} != mdb={expected}"
                    )
        assert not mismatches, f"Spanner GQL mismatches ({len(mismatches)}/288):\n" + "\n".join(mismatches[:20])
        assert hits == sum(mdb_results.values())
    finally:
        for db in (db_real, db_int):
            try:
                db.drop()
            except Exception:
                pass
        for client in (client_r, client_i):
            if callable(getattr(client, "close", None)):
                client.close()


# ---------------------------------------------------------------------------
# 4. Live DuckDB 1.4.4 + DuckPGQ: 288/288 Exact Agreement with Live MDB
# ---------------------------------------------------------------------------

@pytest.mark.skipif(
    duckdb.__version__ != "1.4.4" or not DUCKPGQ_EXT.is_file(),
    reason="Requires DuckDB 1.4.4 with local duckpgq.duckdb_extension (.venv-duckpgq144)",
)
def test_live_duckpgq_288_agreement(qm_file: Path, pokec_spec, all_288_cases, mdb_results, tmp_path):
    db_real_path = tmp_path / "pokec_real.duckdb"
    db_int_path = tmp_path / "pokec_int.duckdb"
    prepare_duckdb(qm_file, db_real_path, "pokec", "lra")
    prepare_duckdb(qm_file, db_int_path, "pokec", "lia")

    def _open_pgq(db_path: Path):
        con = duckdb.connect(str(db_path), config={"allow_unsigned_extensions": "true"})
        con.execute(f"LOAD '{DUCKPGQ_EXT}'")
        con.execute(PROPERTY_GRAPH_DDL)
        return con

    con_real = _open_pgq(db_real_path)
    con_int = _open_pgq(db_int_path)
    try:
        mismatches: list[str] = []
        hits = 0
        setup_done_real = False
        setup_done_int = False
        for constraint, template, profile, _start, mql in all_288_cases:
            tr = compile_benchmark_remp(
                mql,
                "sqlpgq",
                spec=pokec_spec,
                register_semantics="intended",
            )
            assert tr.setup_sql is not None
            if tr.numeric_mode == "INT":
                con = con_int
                if not setup_done_int:
                    con.execute(tr.setup_sql)
                    setup_done_int = True
            else:
                con = con_real
                if not setup_done_real:
                    con.execute(tr.setup_sql)
                    setup_done_real = True

            actual = 0
            for q in tr.queries:
                rows = con.execute(q).fetchall()
                if rows:
                    actual = 1
                    break
            expected = mdb_results[(constraint, template, profile)]
            hits += actual
            if actual != expected:
                mismatches.append(
                    f"{constraint} T{template:02d} {profile}: sqlpgq={actual} != mdb={expected}"
                )
        assert not mismatches, f"DuckPGQ SQL/PGQ mismatches ({len(mismatches)}/288):\n" + "\n".join(mismatches[:20])
        assert hits == sum(mdb_results.values())
    finally:
        con_real.close()
        con_int.close()


# ---------------------------------------------------------------------------
# 5. Astra 6.2 Regression Tests
# ---------------------------------------------------------------------------

def _run_in_memory_duckdb_sql(
    nodes: list[tuple[int, str, str, float | None, float | None]],
    edges: list[tuple[int, int, str]],
    sql: str,
) -> list[tuple[Any, ...]]:
    con = duckdb.connect(":memory:")
    try:
        con.execute("CREATE TABLE cpq_nodes (id BIGINT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
        con.execute("CREATE TABLE cpq_edges (src BIGINT, dst BIGINT, kind VARCHAR)")
        con.executemany("INSERT INTO cpq_nodes VALUES (?, ?, ?, ?, ?)", nodes)
        con.executemany("INSERT INTO cpq_edges VALUES (?, ?, ?)", edges)
        return con.execute(sql).fetchall()
    finally:
        con.close()


def test_astra62_blocker1_cli_default_intended_and_d2_q6_fractional_age(monkeypatch):
    # CLI default register_semantics must be 'intended'
    monkeypatch.setattr(sys, "argv", ["benchmark_millennium_queries.py", "--translator", "remp"])
    parsed = parse_args()
    assert parsed.register_semantics == "intended"

    monkeypatch.setattr(sys, "argv", ["benchmark_millennium_queries.py"])
    parsed_default = parse_args()
    assert parsed_default.register_semantics == "intended"

    # Pokec D2/Q6/simple: two people connected by Follow, both (AGE=0.75, cp=0)
    # Source requires end AGE != start AGE -> must be empty!
    spec = source_specs()["pokec"]
    mql = build_source_remp(spec, "D2", 6, profile="simple", start_node="N0")
    tr_intended = compile_benchmark_remp(mql, "sql", spec=spec)
    rows_intended = _run_in_memory_duckdb_sql(
        [(0, "N0", "|people|", 0.75, 0.0), (1, "N1", "|people|", 0.75, 0.0)],
        [(0, 1, "Follow")],
        tr_intended.queries[0],
    )
    assert rows_intended == []

    # Opt-in 'source' mode must record an explicit caveat about REAL register truncation
    tr_source = compile_benchmark_remp(mql, "sql", spec=spec, register_semantics="source")
    assert any("register_semantics='source'" in c for c in tr_source.caveats)


def test_astra62_blocker2_decimal38_15_exact_linear_real_and_float64_contracts():
    spec = source_specs()["pokec"]

    # Counterexample A: Pokec D1/Q6/simple (0, 1024) vs (200.00000000000003, 1024)
    # Two Manhattan balls of radius 100 are disjoint -> must be empty on DuckDB/SQL!
    mql_d1 = build_source_remp(spec, "D1", 6, profile="simple", start_node="N0")
    tr_d1_sql = compile_benchmark_remp(mql_d1, "sql", spec=spec)
    assert tr_d1_sql.equivalence_class == "exact_unbounded_decimal38_15"
    assert tr_d1_sql.numeric_contract == "exact_decimal38_15"
    assert "DECIMAL(38, 15)" in tr_d1_sql.queries[0]
    rows_d1 = _run_in_memory_duckdb_sql(
        [(0, "N0", "|people|", 0.0, 1024.0), (1, "N1", "|people|", 200.00000000000003, 1024.0)],
        [(0, 1, "Follow")],
        tr_d1_sql.queries[0],
    )
    assert rows_d1 == []

    # A standalone 3-hop counterexample tests precision independently of the workload thresholds.
    # The final node requires AGE - p <= 15 and AGE - p >= 100.
    mql_d3 = (
        "MATCH (N0) =[DATA_TEST REAL MID ?e "
        "(people {true})/(:Follow {true})/(people {true})/(:Favorite {true})/(people {true})/"
        "(:FollowAnonymously {true})/(people {AGE - ?p <= 15 and AGE - ?p >= 100})"
        "]=> (?to) RETURN 1 LIMIT 1"
    )
    tr_d3_sql = compile_benchmark_remp(mql_d3, "sql", spec=spec)
    assert tr_d3_sql.equivalence_class == "exact_unbounded_decimal38_15"
    v_2_61 = float(2**61)
    rows_d3 = _run_in_memory_duckdb_sql(
        [
            (0, "N0", "|people|", v_2_61, 0.0),
            (1, "N1", "|people|", v_2_61, 0.0),
            (2, "N2", "|people|", v_2_61, 0.0),
            (3, "N3", "|people|", v_2_61, 0.0),
        ],
        [(0, 1, "Follow"), (1, 2, "Favorite"), (2, 3, "FollowAnonymously")],
        tr_d3_sql.queries[0],
    )
    assert rows_d3 == []

    # Float64 backends must NEVER claim unqualified 'exact_unbounded' in REAL mode
    tr_cypher_sf = compile_benchmark_remp(mql_d3, "cypher", spec=spec)
    assert tr_cypher_sf.equivalence_class == "exact_unbounded_float64"
    assert tr_cypher_sf.numeric_contract == "ieee754_float64"

    tr_spanner_sf = compile_benchmark_remp(mql_d3, "spanner", spec=spec)
    assert tr_spanner_sf.equivalence_class == "exact_unbounded_float64"
    assert tr_spanner_sf.numeric_contract == "ieee754_float64"

    mql_d1_q1 = build_source_remp(spec, "D1", 1, profile="simple", start_node="N0")
    tr_cypher_unb = compile_benchmark_remp(mql_d1_q1, "cypher", spec=spec)
    assert tr_cypher_unb.equivalence_class == "conditional_unbounded_float64"
    tr_spanner_unb = compile_benchmark_remp(mql_d1_q1, "spanner", spec=spec)
    assert tr_spanner_unb.equivalence_class == "bounded_approximation_float64"


def test_astra62_blocker5_iso_gql_no_cartesian_edge_node_mix_and_qm_id_consistent():
    ldbc_spec = source_specs()["ldbc01"]
    # ldbc01 D10/Q1/simple has heterogeneous (knows->person | hasInterest->tag | hasType->tagclass)
    mql_d10 = build_source_remp(ldbc_spec, "D10", 1, profile="simple", start_node="N0")
    tr_d10 = compile_benchmark_remp(mql_d10, "iso_gql", spec=ldbc_spec)
    combined = "\n".join(tr_d10.queries)
    assert "knows|hasInterest|hasType" not in combined
    assert "person|tag|tagclass" not in combined
    assert ":knows]->(v0:person)" in combined
    assert ":hasInterest]->(v0:tag)" in combined
    assert ":hasType]->(v0:tagclass)" in combined
    assert ".qm_id" in combined
    assert ".id =" not in combined

    # Star-free ldbc01 D3/Q3/simple must also use .qm_id consistently (never .id =)
    mql_d3 = build_source_remp(ldbc_spec, "D3", 3, profile="simple", start_node="N0")
    tr_d3 = compile_benchmark_remp(mql_d3, "iso_gql", spec=ldbc_spec)
    combined_d3 = "\n".join(tr_d3.queries)
    assert ".qm_id" in combined_d3
    assert ".id =" not in combined_d3


def test_astra62_high1_conflicting_symbolic_params_and_outer_where_rejected():
    # Conflicting symbolic parameter constraints: ?g * ??r >= 1 and ?g * ??r <= 0
    conflict_mql = (
        "MATCH (N0) =[DATA_TEST INT MID ?e "
        "(people {??r = AGE})/((:Follow {true})/(people {?g * ??r >= 1 and ?g * ??r <= 0}))"
        "]=> (?to) RETURN 1 LIMIT 1"
    )
    for target in ("sqlpgq", "cypher", "spanner", "iso_gql"):
        with pytest.raises(NotImplementedError, match="Conflicting or sign-ambiguous"):
            compile_benchmark_remp(conflict_mql, target)

    # Outer WHERE clause must be explicitly rejected (never silently ignored)
    outer_where_mql = (
        "MATCH (N0) =[DATA_TEST INT MID ?e "
        "(people {AGE >= 0})/((:Follow {true})/(people {AGE >= 0}))"
        "]=> (?to) WHERE 1 == 0 RETURN 1 LIMIT 1"
    )
    for target in ("sqlpgq", "cypher", "spanner", "iso_gql"):
        with pytest.raises(NotImplementedError, match="outer WHERE"):
            compile_benchmark_remp(outer_where_mql, target)


def test_astra62_medium_workload_fingerprint_tracks_remp_compiler(monkeypatch):
    workload_fingerprint.cache_clear()
    fp_legacy = workload_fingerprint("legacy")
    fp_remp = workload_fingerprint("remp")
    assert fp_legacy != fp_remp

    # Changing remp/benchmark.py content must change workload_fingerprint("remp")
    orig_read_bytes = Path.read_bytes
    target_path = (SRC_DIR / "remp" / "benchmark.py").resolve()

    def fake_read_bytes(self: Path) -> bytes:
        data = orig_read_bytes(self)
        if self.resolve() == target_path:
            return data + b"\n# fingerprint-change-probe\n"
        return data

    monkeypatch.setattr(Path, "read_bytes", fake_read_bytes)
    workload_fingerprint.cache_clear()
    fp_remp_modified = workload_fingerprint("remp")
    assert fp_remp_modified != fp_remp
    workload_fingerprint.cache_clear()


def test_workload_fingerprint_stable_across_checkout_paths(tmp_path, monkeypatch):
    workload_fingerprint.cache_clear()
    try:
        original = workload_fingerprint()
        relocated = {}
        for canonical, source in workload_files("remp").items():
            path = tmp_path / "different-root" / canonical
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(source.read_bytes())
            relocated[canonical] = path
        monkeypatch.setattr(benchmark_millennium_queries, "workload_files", lambda translator: relocated)
        workload_fingerprint.cache_clear()
        assert workload_fingerprint() == original
    finally:
        workload_fingerprint.cache_clear()


def test_astra62_r2_blocker_a_decimal38_15_2_pow_55():
    """R2 Blocker A: DuckDB DOUBLE->VARCHAR->DECIMAL(38, 15) must avoid 2^55 cast drift."""
    spec = source_specs()["pokec"]
    mql_d1 = build_source_remp(spec, "D1", 6, profile="simple", start_node="N0")
    tr_d1_sql = compile_benchmark_remp(mql_d1, "sql", spec=spec)
    assert tr_d1_sql.equivalence_class == "exact_unbounded_decimal38_15"
    assert tr_d1_sql.numeric_contract == "exact_decimal38_15"
    assert "AS VARCHAR) AS DECIMAL(38, 15)" in tr_d1_sql.queries[0]

    # Manhattan distance = |2^55+200 - 2^55| + |1 - 0| = 201 > 200 -> disjoint -> []
    v_2_55 = float(2**55)
    rows_unsat = _run_in_memory_duckdb_sql(
        [(0, "N0", "|people|", v_2_55, 0.0), (1, "N1", "|people|", v_2_55 + 200.0, 1.0)],
        [(0, 1, "Follow")],
        tr_d1_sql.queries[0],
    )
    assert rows_unsat == []

    # Positive control: Manhattan distance = 200 <= 200 -> hit
    rows_sat = _run_in_memory_duckdb_sql(
        [(0, "N0", "|people|", v_2_55, 0.0), (1, "N1", "|people|", v_2_55 + 200.0, 0.0)],
        [(0, 1, "Follow")],
        tr_d1_sql.queries[0],
    )
    assert rows_sat == [(1,)]


def test_astra62_r2_high1_zero_symbolic_coeff_strict_ineq():
    """R2 High 1: Zero symbolic coeff with strict `>`/`<` must evaluate to FALSE (0 > 0 is FALSE)."""
    q_gt = (
        "MATCH (N0) =[DATA_TEST INT MID ?e "
        "(people {??r = AGE})/((:Follow {true})/(people {?g * ??r > 0}))"
        "]=> (?to) RETURN 1 LIMIT 1"
    )
    q_lt = (
        "MATCH (N0) =[DATA_TEST INT MID ?e "
        "(people {??r = AGE})/((:Follow {true})/(people {?g * ??r < 0}))"
        "]=> (?to) RETURN 1 LIMIT 1"
    )
    q_ge = (
        "MATCH (N0) =[DATA_TEST INT MID ?e "
        "(people {??r = AGE})/((:Follow {true})/(people {?g * ??r >= 0}))"
        "]=> (?to) RETURN 1 LIMIT 1"
    )
    spec = source_specs()["pokec"]
    nodes_zero = [(0, "N0", "|people|", 0.0, 0.0), (1, "N1", "|people|", 0.0, 0.0)]
    nodes_one = [(0, "N0", "|people|", 1.0, 0.0), (1, "N1", "|people|", 0.0, 0.0)]
    edges = [(0, 1, "Follow")]

    tr_gt = compile_benchmark_remp(q_gt, "sql", spec=spec)
    assert _run_in_memory_duckdb_sql(nodes_zero, edges, tr_gt.queries[0]) == []
    assert _run_in_memory_duckdb_sql(nodes_one, edges, tr_gt.queries[0]) == [(1,)]

    tr_lt = compile_benchmark_remp(q_lt, "sql", spec=spec)
    assert _run_in_memory_duckdb_sql(nodes_zero, edges, tr_lt.queries[0]) == []
    assert _run_in_memory_duckdb_sql(nodes_one, edges, tr_lt.queries[0]) == [(1,)]

    tr_ge = compile_benchmark_remp(q_ge, "sql", spec=spec)
    assert _run_in_memory_duckdb_sql(nodes_zero, edges, tr_ge.queries[0]) == [(1,)]


def test_astra62_r2_high2_benchmark_sql_const_end_node():
    """R2 High 2: Benchmark SQL/PGQ must enforce constant end node on both multi-hop and 0-hop."""
    spec = source_specs()["pokec"]
    nodes = [(0, "N0", "|people|", 10.0, 0.0), (1, "N1", "|people|", 10.0, 0.0)]
    edges = [(0, 1, "Follow")]

    q_1hop_miss = (
        "MATCH (N0) =[DATA_TEST INT MID ?e "
        "(people {true})/(:Follow {true})/(people {true})"
        "]=> (N3) RETURN 1 LIMIT 1"
    )
    tr_1hop_miss = compile_benchmark_remp(q_1hop_miss, "sql", spec=spec)
    assert _run_in_memory_duckdb_sql(nodes, edges, tr_1hop_miss.queries[0]) == []

    q_1hop_hit = (
        "MATCH (N0) =[DATA_TEST INT MID ?e "
        "(people {true})/(:Follow {true})/(people {true})"
        "]=> (N1) RETURN 1 LIMIT 1"
    )
    tr_1hop_hit = compile_benchmark_remp(q_1hop_hit, "sql", spec=spec)
    assert _run_in_memory_duckdb_sql(nodes, edges, tr_1hop_hit.queries[0]) == [(1,)]

    q_0hop_miss = (
        "MATCH (N0) =[DATA_TEST INT MID ?e (people {true})]=> (N3) RETURN 1 LIMIT 1"
    )
    tr_0hop_miss = compile_benchmark_remp(q_0hop_miss, "sql", spec=spec)
    assert _run_in_memory_duckdb_sql(nodes, edges, tr_0hop_miss.queries[0]) == []

    q_0hop_hit = (
        "MATCH (N0) =[DATA_TEST INT MID ?e (people {true})]=> (N0) RETURN 1 LIMIT 1"
    )
    tr_0hop_hit = compile_benchmark_remp(q_0hop_hit, "sql", spec=spec)
    assert _run_in_memory_duckdb_sql(nodes, edges, tr_0hop_hit.queries[0]) == [(1,)]


def test_astra62_r2_medium_runner_propagates_contract_metadata(tmp_path, monkeypatch):
    """R2 Medium: export_work & execute_work must propagate equivalence_class and numeric_contract."""
    import argparse
    import json
    import benchmark_millennium_queries as bmq

    specs = source_specs()
    export_dir = tmp_path / "exp"
    args_exp = argparse.Namespace(
        export_dir=export_dir,
        datasets=["pokec"],
        arith="lra",
        query_profile="simple",
        constraint="D1",
        template=6,
        engine="neo4j",
        max_depth=None,
        spanner_max_hops=6,
        translator="remp",
        register_semantics="intended",
        start_ids=["N0"],
    )
    n_exp = bmq.export_work(args_exp, specs, "cypher")
    assert n_exp == 1
    manifest_files = list(export_dir.glob("*.json"))
    assert len(manifest_files) == 1
    manifest = json.loads(manifest_files[0].read_text(encoding="utf-8"))
    assert manifest["status"] == "ready"
    assert manifest["translator"] == "remp"
    assert manifest["equivalence_class"] == "conditional_unbounded_float64"
    assert manifest["numeric_contract"] == "ieee754_float64"

    # Also verify execute_work populates metadata with equivalence_class & numeric_contract
    captured_cases = []

    class DummyAdapter:
        def close(self):
            pass

    monkeypatch.setattr(bmq, "_build_adapter", lambda *a, **kw: DummyAdapter())
    monkeypatch.setattr(bmq, "run_query_cases", lambda adapter, cases, **kw: captured_cases.extend(cases) or [])
    args_exec = argparse.Namespace(
        datasets=["pokec"],
        arith="lra",
        query_profile="simple",
        constraint="D1",
        template=6,
        engine="neo4j",
        max_depth=None,
        spanner_max_hops=6,
        translator="remp",
        register_semantics="intended",
        start_ids=["N0"],
        timeout_seconds=10.0,
        sample_size=1,
        seed=42,
        execution_protocol="legacy",
        progress_every=0,
        concurrency=1,
    )
    bmq.execute_work(args_exec, specs, "cypher")
    assert len(captured_cases) == 1
    md = captured_cases[0].metadata
    assert md["translator"] == "remp"
    assert md["equivalence_class"] == "conditional_unbounded_float64"
    assert md["numeric_contract"] == "ieee754_float64"


def test_astra62_r3_blocker1_exact_double_to_decimal_split_2_pow_55():
    """R3 Blocker 1: Exact DOUBLE->DECIMAL(38, 15) split avoids Ryu rounding at 2^55."""
    spec = source_specs()["pokec"]
    mql_d1 = build_source_remp(spec, "D1", 6, profile="simple", start_node="N0")
    tr_d1_sql = compile_benchmark_remp(mql_d1, "sql", spec=spec)
    assert "AS HUGEINT) AS DECIMAL(38, 15)" in tr_d1_sql.queries[0]

    a = float(2**55)
    # (a, 0) -> (a + 8, 193): Manhattan distance = 8 + 193 = 201 > 200 -> disjoint -> []
    rows_disjoint = _run_in_memory_duckdb_sql(
        [(0, "N0", "|people|", a, 0.0), (1, "N1", "|people|", a + 8.0, 193.0)],
        [(0, 1, "Follow")],
        tr_d1_sql.queries[0],
    )
    assert rows_disjoint == []

    # Reverse control: (a + 16, 0) -> (a + 24, 192): Manhattan distance = 8 + 192 = 200 <= 200 -> [(1,)]
    rows_touch = _run_in_memory_duckdb_sql(
        [(0, "N0", "|people|", a + 16.0, 0.0), (1, "N1", "|people|", a + 24.0, 192.0)],
        [(0, 1, "Follow")],
        tr_d1_sql.queries[0],
    )
    assert rows_touch == [(1,)]


def test_astra62_r3_high4_benchmark_cypher_and_spanner_const_end_node():
    """R3 High 4: Benchmark Cypher & Spanner must enforce constant end node on 1-hop, 0-hop, and unbounded queries."""
    spec = source_specs()["pokec"]
    q_1hop_n2 = (
        "MATCH (N0) =[DATA_TEST INT MID ?e "
        "(people {true})/(:Follow {true})/(people {true})"
        "]=> (N2) RETURN 1 LIMIT 1"
    )
    q_1hop_n1 = (
        "MATCH (N0) =[DATA_TEST INT MID ?e "
        "(people {true})/(:Follow {true})/(people {true})"
        "]=> (N1) RETURN 1 LIMIT 1"
    )
    q_0hop_n2 = (
        "MATCH (N0) =[DATA_TEST INT MID ?e (people {true})]=> (N2) RETURN 1 LIMIT 1"
    )
    q_0hop_self = (
        "MATCH (N0) =[DATA_TEST INT MID ?e (people {true})]=> (N0) RETURN 1 LIMIT 1"
    )
    q_unb_n2 = (
        "MATCH (N0) =[DATA_TEST INT MID ?e "
        "(people {true})/((:Follow {true})/(people {true}))+"
        "]=> (N2) RETURN 1 LIMIT 1"
    )
    q_unb_miss = (
        "MATCH (N0) =[DATA_TEST INT MID ?e "
        "(people {true})/((:Follow {true})/(people {true}))+"
        "]=> (N99) RETURN 1 LIMIT 1"
    )

    # Compiled output must differ for distinct constant end nodes on both Cypher & Spanner
    tr_c_n2 = compile_benchmark_remp(q_1hop_n2, "cypher", spec=spec)
    tr_c_n1 = compile_benchmark_remp(q_1hop_n1, "cypher", spec=spec)
    assert tr_c_n2.queries != tr_c_n1.queries
    assert "n1.qm_id = 'N2'" in tr_c_n2.queries[0]
    assert "n1.qm_id = 'N1'" in tr_c_n1.queries[0]

    tr_s_n2 = compile_benchmark_remp(q_1hop_n2, "spanner", spec=spec)
    tr_s_n1 = compile_benchmark_remp(q_1hop_n1, "spanner", spec=spec)
    assert tr_s_n2.queries != tr_s_n1.queries
    assert "t.qm_id = 'N2'" in tr_s_n2.queries[0]
    assert "t.qm_id = 'N1'" in tr_s_n1.queries[0]

    qm_chain = (
        "N0:people AGE:10 completion_percentage:0\n"
        "N1:people AGE:10 completion_percentage:0\n"
        "N2:people AGE:10 completion_percentage:0\n"
        "N0->N1 :Follow\n"
        "N1->N2 :Follow\n"
    )
    cases = (
        (q_1hop_n2, 0),
        (q_1hop_n1, 1),
        (q_0hop_n2, 0),
        (q_0hop_self, 1),
        (q_unb_n2, 1),
        (q_unb_miss, 0),
    )

    # Live Neo4j 5.26 verification if available
    try:
        from neo4j import GraphDatabase
    except ImportError:
        GraphDatabase = None

    if GraphDatabase is not None:
        uri, user, password = _neo4j_config()
        driver = GraphDatabase.driver(uri, auth=(user, password))
        try:
            with driver.session() as s:
                s.run("RETURN 1").single()
            _load_pokec_into_neo4j(driver, qm_chain)
            with driver.session() as session:
                for q_mql, exp in cases:
                    tr = compile_benchmark_remp(q_mql, "cypher", spec=spec)
                    got = 1 if any(session.run(q).single() is not None for q in tr.queries) else 0
                    assert got == exp, (q_mql, got, exp, tr.queries)
        finally:
            driver.close()

    # Live Spanner Omni verification if available
    try:
        from google.cloud import spanner as _spanner_mod  # noqa: F401
        has_spanner = True
    except ImportError:
        has_spanner = False

    if has_spanner:
        endpoint = os.environ.get("AGREE_SPANNER_ENDPOINT", "127.0.0.1:15000")
        client, db = _load_pokec_into_spanner(endpoint, qm_chain, integer_mode=True, db_name="remp_bench_r3_end")
        try:
            with db.snapshot(multi_use=True) as snap:
                for q_mql, exp in cases:
                    tr = compile_benchmark_remp(q_mql, "spanner", spec=spec, spanner_max_hops=4)
                    got = 1 if any(list(snap.execute_sql(q)) for q in tr.queries) else 0
                    assert got == exp, (q_mql, got, exp, tr.queries)
        finally:
            try:
                db.drop()
            except Exception:
                pass
            if callable(getattr(client, "close", None)):
                client.close()
