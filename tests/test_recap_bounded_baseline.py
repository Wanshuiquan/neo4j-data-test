"""Unit and small-graph boundary tests for the ReCAP bounded-WALK baseline."""
from __future__ import annotations

import shutil
import subprocess
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest

EVAL_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = EVAL_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from recap_baseline import (  # noqa: E402
    DEFAULT_MILLENNIUM_ROOT,
    DEFAULT_SCRATCH_DIR,
    ensure_scratch_env,
)

SCRATCH = ensure_scratch_env(DEFAULT_SCRATCH_DIR)

from recap_baseline.compiler_bridge import (  # noqa: E402
    build_shared_edges_sql,
    build_start_lookup_sql,
    compile_recap_d1_for_start,
    compile_shape_automaton,
    import_upstream_recap,
    transitions_table_name,
    verify_upstream_commit,
)
from recap_baseline.mdb_bounded import (  # noqa: E402
    MdbServerClient,
    build_bounded_mdb_mql,
)
from recap_baseline.oracle import BoundedWalkOracle  # noqa: E402
from recap_baseline.recap_style_sql import compile_recap_style_bounded_sql  # noqa: E402


@dataclass(frozen=True)
class FakeSpec:
    name: str
    node_labels: tuple[str, str, str, str]
    edge_labels: tuple[str, str, str]
    attr1: str
    attr2: str
    two_d_threshold: float
    scalar_threshold: float = 1.0
    end_gap: float = 1.0
    range_threshold: float = 100.0
    linear_scalar_attr: str = "x"
    d3_radius: float = 1.0
    d3_gap: float = 1.0
    d3_drift: float = 1.0
    d4_limit: float = 1.0
    d4_min: float = 1.0
    d4_drift: float = 1.0
    d5_center_min: float = 0.0
    d5_center_max: float = 1.0
    d5_radius: float = 1.0
    d5_step: float = 1.0
    d5_gap: float = 1.0
    d6_target_max: float = 1.0
    d6_drift: float = 1.0
    d6_gap: float = 1.0


def _fixture_dir(name: str) -> Path:
    d = SCRATCH / "unit-fixtures" / name
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _build_fixture_duckdb_and_qm(
    name: str,
    nodes: list[tuple[int, str, str, float | None, float | None]],
    edges: list[tuple[int, int, str]],
) -> tuple[Path, Path]:
    """Create both a DuckDB snapshot and a MillenniumDB .qm file from the same graph."""
    fdir = _fixture_dir(name)
    db_path = fdir / f"{name}.duckdb"
    qm_path = fdir / f"{name}.qm"

    with duckdb.connect(
        str(db_path),
        config={"temp_directory": str(fdir / "duckdb-tmp")},
    ) as con:
        con.execute(
            "CREATE TABLE cpq_nodes(id BIGINT PRIMARY KEY, qm_id VARCHAR UNIQUE, "
            "labels VARCHAR, x DOUBLE, y DOUBLE)"
        )
        con.execute(
            "CREATE TABLE cpq_edges(id BIGINT PRIMARY KEY, src BIGINT, dst BIGINT, kind VARCHAR)"
        )
        con.executemany("INSERT INTO cpq_nodes VALUES (?, ?, ?, ?, ?)", nodes)
        con.executemany(
            "INSERT INTO cpq_edges VALUES (?, ?, ?, ?)",
            [(i, s, d, k) for i, (s, d, k) in enumerate(edges)],
        )

    lines: list[str] = []
    for _nid, qm_id, raw_labels, x, y in nodes:
        lbl_tokens = [tok for tok in raw_labels.strip("|").split(":") if tok]
        lbl_part = " ".join(f":{tok}" for tok in lbl_tokens)
        props = []
        if x is not None:
            props.append(f"x:{x}")
        if y is not None:
            props.append(f"y:{y}")
        prop_part = (" " + " ".join(props)) if props else ""
        lines.append(f"{qm_id} {lbl_part}{prop_part}")
    id_to_qm = {nid: qm_id for nid, qm_id, _l, _x, _y in nodes}
    for s, d, k in edges:
        lines.append(f"{id_to_qm[s]}->{id_to_qm[d]} :{k}")
    qm_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return db_path, qm_path


def _eval_recap_official(
    db_path: Path,
    spec: FakeSpec,
    start_id: str,
    shape: str,
    hop_bound: int,
    *,
    real_type: str = "decimal",
) -> tuple[bool, str]:
    rc = import_upstream_recap()
    _pat, rel, warn = compile_shape_automaton(shape)
    with duckdb.connect(
        ":memory:",
        config={"temp_directory": str(SCRATCH / "unit-duckdb")},
    ) as con:
        escaped = str(db_path.resolve()).replace("'", "''")
        con.execute(f"ATTACH '{escaped}' AS snap (READ_ONLY)")
        slots = (1, 2, 3) if shape == "Q3" else (1, 2)
        con.execute(
            build_shared_edges_sql(
                spec,
                real_type=real_type,
                snap_schema="snap",
                edges_table="edges",
                slots=slots,
            )
        )
        edge_cols = {r[0] for r in con.execute("DESCRIBE edges").fetchall()}
        t_table = transitions_table_name(shape)
        rc["materialize_transitions"](con, rel, table_name=t_table)
        row = con.execute(
            build_start_lookup_sql(spec, real_type=real_type, snap_schema="snap"),
            [start_id],
        ).fetchone()
        if row is None:
            return False, ""
        vid, x0, y0 = row
        compiled = compile_recap_d1_for_start(
            start_vid=int(vid),
            x0=x0,
            y0=y0,
            threshold_c=spec.two_d_threshold,
            shape=shape,
            hop_bound=hop_bound,
            relation=rel,
            real_type=real_type,
            edge_columns=edge_cols,
            edges_table="edges",
            transitions_table=t_table,
            validate=True,
            ambiguity_warning=warn,
        )
        assert compiled.boolean_sql.startswith("SELECT EXISTS (")
        hit = bool(con.execute(compiled.boolean_sql).fetchone()[0])
        return hit, compiled.boolean_sql


def _eval_recap_style(
    db_path: Path,
    spec: FakeSpec,
    start_id: str,
    shape: str,
    hop_bound: int,
    *,
    union_mode: str = "UNION ALL",
    real_type: str = "decimal",
) -> bool:
    from recap_baseline import load_query_suite

    qs = load_query_suite()

    tqs = qs.build_constraint_queries(
        spec,
        mode="MID",
        integer_mode=False,
        constraint_names=("D1",),
        scale=1,
        query_profile="simple",
    )
    tid = 3 if shape == "Q3" else 4
    tq = next(t for t in tqs if t.template_id == tid)
    mql_source = f"MATCH ({start_id}) =[{tq.query}]=> (?to) RETURN 1 LIMIT 1"

    compiled = compile_recap_style_bounded_sql(
        spec=spec,
        shape=shape,
        hop_bound=hop_bound,
        start_id=start_id,
        union_mode=union_mode,
        real_type=real_type,
        snap_schema="snap",
        mql_source=mql_source,
    )
    with duckdb.connect(
        ":memory:",
        config={"temp_directory": str(SCRATCH / "unit-duckdb")},
    ) as con:
        escaped = str(db_path.resolve()).replace("'", "''")
        con.execute(f"ATTACH '{escaped}' AS snap (READ_ONLY)")
        return bool(con.execute(compiled.sql).fetchone()[0])


def _mdb_available() -> bool:
    return (DEFAULT_MILLENNIUM_ROOT / "build" / "Release" / "bin" / "mdb").is_file()


def _import_mdb_db(qm_path: Path) -> Path:
    db_dir = qm_path.parent / "mdb_db"
    mdb_bin = DEFAULT_MILLENNIUM_ROOT / "build" / "Release" / "bin" / "mdb"
    subprocess.run([str(mdb_bin), "import", str(qm_path), str(db_dir)], check=True, capture_output=True)
    return db_dir


def test_upstream_recap_pinned_commit() -> None:
    repo_dir = SCRATCH / "upstream-ReCAP"
    if not (repo_dir / ".git").exists():
        pytest.skip("upstream ReCAP checkout not present in scratch dir")
    verify_upstream_commit(repo_dir)


def test_q4_hop_boundaries_and_sql_shape() -> None:
    spec = FakeSpec(
        name="toy_q4",
        node_labels=("person", "person", "tag", "tagclass"),
        edge_labels=(":knows", ":hasInterest", ":hasType"),
        attr1="x",
        attr2="y",
        two_d_threshold=10.0,
    )
    nodes = [
        # Zero a1 + a2 -> 1 hop
        (0, "N0", "|person|", 0.0, 0.0),
        (1, "N1", "|tag|", 1.0, 1.0),
        # Exact 3 hops: N10 -> N11 -> N12 -> N13(tag)
        (10, "N10", "|person|", 0.0, 0.0),
        (11, "N11", "|person|", 1.0, 0.0),
        (12, "N12", "|person|", 2.0, 0.0),
        (13, "N13", "|tag|", 3.0, 0.0),
        # Shortest witness H+1 = 4 hops: N20 -> N21 -> N22 -> N23 -> N24(tag)
        (20, "N20", "|person|", 0.0, 0.0),
        (21, "N21", "|person|", 1.0, 0.0),
        (22, "N22", "|person|", 2.0, 0.0),
        (23, "N23", "|person|", 3.0, 0.0),
        (24, "N24", "|tag|", 4.0, 0.0),
        # a1-only prefix (never reaches tag)
        (30, "N30", "|person|", 0.0, 0.0),
        (31, "N31", "|person|", 1.0, 0.0),
        # Missing attributes on start, intermediate a1, and final a2
        (40, "N40", "|person|", None, 0.0),
        (41, "N41", "|tag|", 0.0, 0.0),
        (50, "N50", "|person|", 0.0, 0.0),
        (51, "N51", "|person|", None, 0.0),
        (52, "N52", "|tag|", 0.0, 0.0),
        (60, "N60", "|person|", 0.0, 0.0),
        (61, "N61", "|tag|", 0.0, None),
        # WALK edge reuse: N70 --a1--> N71 --a1--> N70 --a1--> N71 --a2--> N72 (4 hops, wait: N71->N72 is 2 hops;
        # use an alternating D1-free? No, D1 is order-independent. To force 2-cycle edge reuse > H=2,
        # require an extra hop via N70 -> N71 -> N70 -> N73(tag) = 3 hops reusing nothing, or N70 -> N71 -> N70 -> N71 -> N72 = 4 hops.)
        # With exact-hop check: N70 -> N71 -> N70 has length 2; N70 -> N72(tag) missing, N71 -> N72(tag) exists.
        # In WALK, reusing edge N70->N71 gives 4-hop witness N70->N71->N70->N71->N72 (and 2-hop N70->N71->N72).
        # To verify edge reuse in Q3 specifically (3 hops): N80 --a1--> N81 --a2--> N80 --a3--> N81 with same kind!
    ]
    edges = [
        (0, 1, "hasInterest"),
        (10, 11, "knows"),
        (11, 12, "knows"),
        (12, 13, "hasInterest"),
        (20, 21, "knows"),
        (21, 22, "knows"),
        (22, 23, "knows"),
        (23, 24, "hasInterest"),
        (30, 31, "knows"),
        (31, 30, "knows"),
        (40, 41, "hasInterest"),
        (50, 51, "knows"),
        (51, 52, "hasInterest"),
        (60, 61, "hasInterest"),
    ]
    db_path, qm_path = _build_fixture_duckdb_and_qm("q4_bounds", nodes, edges)
    oracle = BoundedWalkOracle.from_duckdb(db_path, spec, scratch_dir=SCRATCH)

    cases = [
        ("N0", 1, True),
        ("N0", 3, True),
        ("N10", 2, False),
        ("N10", 3, True),
        ("N20", 3, False),
        ("N20", 4, True),
        ("N30", 1, False),
        ("N30", 6, False),
        ("N40", 3, False),
        ("N50", 3, False),
        ("N60", 3, False),
    ]

    for sid, hb, expected in cases:
        o_ans = oracle.solve_start(sid, "Q4", hb)
        assert o_ans.hit is expected, (sid, hb, o_ans)
        recap_hit, recap_sql = _eval_recap_official(db_path, spec, sid, "Q4", hb, real_type="decimal")
        assert recap_hit is expected, (sid, hb, recap_sql)
        if recap_sql:
            assert "SELECT EXISTS (" in recap_sql
            assert f"p.path_length < {hb}" in recap_sql
            assert "UNION ALL" in recap_sql
        recap_dbl_hit, _ = _eval_recap_official(db_path, spec, sid, "Q4", hb, real_type="double")
        assert recap_dbl_hit is expected, (sid, hb, "double")
        style_all = _eval_recap_style(db_path, spec, sid, "Q4", hb, union_mode="UNION ALL")
        style_uni = _eval_recap_style(db_path, spec, sid, "Q4", hb, union_mode="UNION")
        assert style_all is expected and style_uni is expected, (sid, hb, style_all, style_uni)

    if _mdb_available():
        mdb_db = _import_mdb_db(qm_path)
        client = MdbServerClient(db_dir=mdb_db, timeout_seconds=10.0, port=18181, scratch_dir=SCRATCH)
        try:
            client.start()
            for sid, hb, expected in cases:
                mql = build_bounded_mdb_mql(spec, shape="Q4", hop_bound=hb, start_id=sid)
                if hb >= 2:
                    assert f"{{0,{hb - 1}}}/" in mql
                res = client.execute(mql)
                assert res.status == "ok", (sid, hb, res)
                assert res.hit is expected, (sid, hb, res, mql)
        finally:
            client.close()


def test_d1_equality_boundary_and_decimal_precision() -> None:
    spec = FakeSpec(
        name="toy_d1_eq",
        node_labels=("person", "person", "tag", "tagclass"),
        edge_labels=(":knows", ":hasInterest", ":hasType"),
        attr1="x",
        attr2="y",
        two_d_threshold=5.0,
    )
    nodes = [
        # Start (0,0) -> (5,5): u in [-5,5] cap [5,15] = {5}, v in [-5,5] cap [-5,5] = [-5,5] -> EQUALITY HIT
        (0, "N0", "|person|", 0.0, 0.0),
        (1, "N1", "|tag|", 5.0, 5.0),
        # Start (0,0) -> (5,5.001): u_lo = 5.001 > u_hi = 5.0 -> MISS
        (2, "N2", "|person|", 0.0, 0.0),
        (3, "N3", "|tag|", 5.0, 5.001),
        # Exact dyadic fractional test with c = 0.5: (0.0, 0.0) -> (0.25, 0.25) -> (0.5, 0.5)
        # (Exact in both DECIMAL(38,15) and IEEE-754 float32 used by MDB .qm storage.)
        (10, "N10", "|person|", 0.0, 0.0),
        (11, "N11", "|person|", 0.25, 0.25),
        (12, "N12", "|tag|", 0.5, 0.5),
        # Non-dyadic decimal test for DECIMAL(38, 15) exactness vs float32 rounding (c = 0.3):
        (20, "N20", "|person|", 0.0, 0.0),
        (21, "N21", "|person|", 0.1, 0.2),
        (22, "N22", "|tag|", 0.3, 0.3),
    ]
    edges = [
        (0, 1, "hasInterest"),
        (2, 3, "hasInterest"),
        (10, 11, "knows"),
        (11, 12, "hasInterest"),
        (20, 21, "knows"),
        (21, 22, "hasInterest"),
    ]
    db_path, qm_path = _build_fixture_duckdb_and_qm("d1_eq", nodes, edges)
    oracle = BoundedWalkOracle.from_duckdb(db_path, spec, scratch_dir=SCRATCH)

    for sid, hb, expected in [("N0", 1, True), ("N2", 1, False)]:
        assert oracle.solve_start(sid, "Q4", hb).hit is expected
        hit_dec, _ = _eval_recap_official(db_path, spec, sid, "Q4", hb, real_type="decimal")
        assert hit_dec is expected
        assert _eval_recap_style(db_path, spec, sid, "Q4", hb, union_mode="UNION ALL") is expected

    # Exact dyadic fractional spec (c = 0.5) across oracle, ReCAP, style SQL, and MDB
    dyadic_spec = FakeSpec(
        name="toy_d1_dyadic",
        node_labels=("person", "person", "tag", "tagclass"),
        edge_labels=(":knows", ":hasInterest", ":hasType"),
        attr1="x",
        attr2="y",
        two_d_threshold=0.5,
    )
    assert BoundedWalkOracle.from_duckdb(db_path, dyadic_spec, scratch_dir=SCRATCH).solve_start("N10", "Q4", 2).hit is True
    hit_dyadic, _ = _eval_recap_official(db_path, dyadic_spec, "N10", "Q4", 2, real_type="decimal")
    assert hit_dyadic is True
    assert _eval_recap_style(db_path, dyadic_spec, "N10", "Q4", 2, union_mode="UNION ALL") is True

    # Non-dyadic decimal precision spec (c = 0.3) verified on exact oracle + DECIMAL(38,15) ReCAP
    frac_spec = FakeSpec(
        name="toy_d1_frac",
        node_labels=("person", "person", "tag", "tagclass"),
        edge_labels=(":knows", ":hasInterest", ":hasType"),
        attr1="x",
        attr2="y",
        two_d_threshold=0.3,
    )
    frac_oracle = BoundedWalkOracle.from_duckdb(db_path, frac_spec, scratch_dir=SCRATCH)
    assert frac_oracle.solve_start("N20", "Q4", 2).hit is True
    hit_frac, _ = _eval_recap_official(db_path, frac_spec, "N20", "Q4", 2, real_type="decimal")
    assert hit_frac is True
    assert _eval_recap_style(db_path, frac_spec, "N20", "Q4", 2, union_mode="UNION ALL") is True

    if _mdb_available():
        mdb_db = _import_mdb_db(qm_path)
        client = MdbServerClient(db_dir=mdb_db, timeout_seconds=10.0, port=18182, scratch_dir=SCRATCH)
        try:
            client.start()
            for sp, sid, hb, expected in [
                (spec, "N0", 1, True),
                (spec, "N2", 1, False),
                (dyadic_spec, "N10", 2, True),
            ]:
                res = client.execute(build_bounded_mdb_mql(sp, shape="Q4", hop_bound=hb, start_id=sid))
                assert res.status == "ok" and res.hit is expected, (sid, hb, res)
        finally:
            client.close()


def test_walk_edge_reuse_and_reverse_edge_label_stage_c() -> None:
    # Paradise-like schema where a3 is ^:REGISTERED_ADDRESS -> Officer.
    # For Q3, edge 1: N0 --OFFICER_OF--> N1(Entity)
    #         edge 2: N1 --REGISTERED_ADDRESS--> N2(Address)
    #         edge 3: N3 --REGISTERED_ADDRESS--> N2  (reverse into N3)
    # Test both valid Officer destination (N3) AND invalid Entity destination (N4),
    # AND test WALK edge reuse where N10 -> N11 -> N12 -> N11 reuses the same undirected
    # REGISTERED_ADDRESS edge (N11 --REGISTERED_ADDRESS--> N12 then ^:REGISTERED_ADDRESS back to N11)!
    spec = FakeSpec(
        name="toy_paradise",
        node_labels=("Officer", "Entity", "Address", "Officer"),
        edge_labels=(":OFFICER_OF", ":REGISTERED_ADDRESS", "^:REGISTERED_ADDRESS"),
        attr1="x",
        attr2="y",
        two_d_threshold=10.0,
    )
    nodes = [
        # Valid reverse edge target (:Officer), distinct node N3
        (0, "N0", "|Officer|", 0.0, 0.0),
        (1, "N1", "|Entity|", 1.0, 0.0),
        (2, "N2", "|Address|", 2.0, 0.0),
        (3, "N3", "|Officer|", 3.0, 0.0),
        # Invalid reverse edge target (:Entity instead of :Officer)
        (10, "N10", "|Officer|", 0.0, 0.0),
        (11, "N11", "|Entity|", 1.0, 0.0),
        (12, "N12", "|Address|", 2.0, 0.0),
        (13, "N13", "|Entity|", 3.0, 0.0),
        # Multi-label node N23 carrying :Entity:Officer (valid) AND reusing edge N21->N22 in reverse!
        (20, "N20", "|Officer|", 0.0, 0.0),
        (21, "N21", "|Entity:Officer|", 1.0, 0.0),
        (22, "N22", "|Address|", 2.0, 0.0),
    ]
    edges = [
        (0, 1, "OFFICER_OF"),
        (1, 2, "REGISTERED_ADDRESS"),
        (3, 2, "REGISTERED_ADDRESS"),
        (10, 11, "OFFICER_OF"),
        (11, 12, "REGISTERED_ADDRESS"),
        (13, 12, "REGISTERED_ADDRESS"),
        (20, 21, "OFFICER_OF"),
        (21, 22, "REGISTERED_ADDRESS"),  # traversed forward on a2, reversed on a3 (WALK edge reuse!)
    ]
    db_path, qm_path = _build_fixture_duckdb_and_qm("stage_c_rev", nodes, edges)
    oracle = BoundedWalkOracle.from_duckdb(db_path, spec, scratch_dir=SCRATCH)

    cases = [
        ("N0", 3, True),
        ("N10", 3, False),
        ("N20", 3, True),  # strictly requires reusing (N21, N22) edge in reverse
    ]
    for sid, hb, expected in cases:
        o_ans = oracle.solve_start(sid, "Q3", hb)
        assert o_ans.hit is expected, (sid, o_ans)
        hit_rc, sql_rc = _eval_recap_official(db_path, spec, sid, "Q3", hb, real_type="decimal")
        assert hit_rc is expected, (sid, sql_rc)
        assert _eval_recap_style(db_path, spec, sid, "Q3", hb, union_mode="UNION ALL") is expected
        assert _eval_recap_style(db_path, spec, sid, "Q3", hb, union_mode="UNION") is expected

    # Confirm N20 witness literally reused N21
    ans_reuse = oracle.solve_start("N20", "Q3", 3)
    assert ans_reuse.witness_nodes == ("N20", "N21", "N22", "N21")

    if _mdb_available():
        mdb_db = _import_mdb_db(qm_path)
        client = MdbServerClient(db_dir=mdb_db, timeout_seconds=10.0, port=18183, scratch_dir=SCRATCH)
        try:
            client.start()
            for sid, hb, expected in cases:
                res = client.execute(build_bounded_mdb_mql(spec, shape="Q3", hop_bound=hb, start_id=sid))
                assert res.status == "ok" and res.hit is expected, (sid, res)
        finally:
            client.close()
