"""ReCAP-style bounded SQL compiler reusing existing src/remp read-only.

Correspondence to upstream ReCAP (commit 225f94b643a6dbba9f582d9d21eb1b3091daaee5):
  - `compiler/src/recap_compiler/optimizer.py` emits a `WITH RECURSIVE paths AS (...)`
    CTE using `UNION ALL`, a flat tuple of dictionary bound columns, and an integer
    `path_length` column bounded by `WHERE path_length < length_bound`.
  - Here we reuse `neo4j-evaluation/src/remp/{parser,automaton,benchmark}.py` without
    modifying them, adding a `depth` column with `WHERE w.depth < hop_bound`, using
    either `UNION ALL` (`recap_style_sql`) or `UNION` (`remp_bounded_union_sql` control),
    and wrapping the output in `SELECT EXISTS (...) AS hit`.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any, Literal

from . import EVAL_ROOT, shape_to_template_id

UnionMode = Literal["UNION ALL", "UNION"]
RealTypeMode = Literal["decimal", "double"]


def _ensure_remp_importable() -> None:
    src_dir = str(EVAL_ROOT / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)


@dataclass(frozen=True)
class RecapStyleQuery:
    sql: str
    cte_sql: str
    union_mode: UnionMode
    hop_bound: int
    real_type: RealTypeMode
    numeric_contract: str
    engine_label: str


def compile_recap_style_bounded_sql(
    *,
    spec: Any,
    shape: str,
    hop_bound: int,
    start_id: str,
    constraint: str = "D1",
    profile: str = "simple",
    union_mode: UnionMode = "UNION ALL",
    real_type: RealTypeMode = "decimal",
    snap_schema: str = "snap",
    mql_source: str | None = None,
) -> RecapStyleQuery:
    """Compile a bounded WALK DuckDB SQL query from the authoritative REMP AST."""
    if hop_bound < 0:
        raise ValueError(f"hop_bound must be >= 0, got {hop_bound}")
    if union_mode not in ("UNION ALL", "UNION"):
        raise ValueError(f"Unsupported union_mode {union_mode!r}")

    _ensure_remp_importable()
    from remp.ast import Expr
    from remp.automaton import compile_automaton
    from remp.benchmark import (
        _GuardExtraction,
        _analyze_automaton_semantics,
        _canonicalize_regs,
        _double_col_to_decimal38_15_sql,
        _expr_safe_for_decimal38_15,
        _extract_guard,
        _render_expr_sql,
        _sql_greatest,
        _sql_least,
        _sql_literal,
        _sql_merge_bound,
        _validate_supported_benchmark_automaton,
        build_source_remp,
    )
    from remp.parser import parse_remp

    if mql_source is None:
        mql_source = build_source_remp(
            spec,
            constraint,
            shape_to_template_id(shape),
            profile=profile,
            start_node=start_id,
        )

    ast = parse_remp(mql_source)
    auto = compile_automaton(ast.pattern)
    _validate_supported_benchmark_automaton(auto)
    sem = _analyze_automaton_semantics(ast, auto, spec=spec)

    labels_sql = "replace(n.labels, ':', '|')"
    start_exts = [_extract_guard(st.pre_guard, sem) for st in auto.start_transitions]
    step_exts = [_extract_guard(step.node.pre_guard, sem) for step in auto.step_transitions]

    def _ext_exprs(ext: _GuardExtraction):
        return (
            *ext.non_param_guards,
            *ext.p_lowers,
            *ext.p_uppers,
            *ext.u_lowers,
            *ext.u_uppers,
            *ext.v_lowers,
            *ext.v_uppers,
        )

    use_decimal_real = False
    if not sem.is_int and real_type == "decimal":
        all_real_exprs: list[Expr] = []
        for st, ext in zip(auto.start_transitions, start_exts):
            all_real_exprs.extend(_ext_exprs(ext))
            all_real_exprs.extend(u.expr for u in st.updates)
        for step, ext in zip(auto.step_transitions, step_exts):
            all_real_exprs.extend(_ext_exprs(ext))
            all_real_exprs.extend(u.expr for u in step.node.updates)
        use_decimal_real = all(_expr_safe_for_decimal38_15(e) for e in all_real_exprs)

    typ = "HUGEINT" if sem.is_int else ("DECIMAL(38, 15)" if use_decimal_real else "DOUBLE")
    real_typ = typ if not sem.is_int else "DOUBLE"
    nodes_table = f"{snap_schema}.cpq_nodes" if snap_schema else "cpq_nodes"
    edges_table = f"{snap_schema}.cpq_edges" if snap_schema else "cpq_edges"

    def attr_sql(name: str) -> str:
        col = sem.attr_to_col[name]
        if typ == "DECIMAL(38, 15)":
            return f"(CASE WHEN n.{col} IS NULL THEN NULL ELSE {_double_col_to_decimal38_15_sql(f'n.{col}')} END)"
        return f"CAST(n.{col} AS {typ})"

    def reg_sql(name: str) -> str:
        canon = sem.reg_alias.get(name, name)
        return f"w.r_{canon}"

    def render_sql(e: Expr) -> str:
        return _render_expr_sql(e, attr_fn=attr_sql, reg_fn=reg_sql, is_int=sem.is_int, real_typ=real_typ)

    def defined_guards(props: frozenset[str]) -> list[str]:
        out: list[str] = []
        for a in sorted(props):
            col = sem.attr_to_col[a]
            out.append(f"n.{col} IS NOT NULL")
            if sem.is_int:
                out.append(f"n.{col} = trunc(n.{col})")
        return out

    start_lit = _sql_literal(str(start_id))
    reg_cols = [f"r_{r}" for r in sem.live_regs]
    bound_cols: list[str] = []
    if sem.param_mode == "interval_1d":
        bound_cols = ["p_lo", "p_hi"]
    elif sem.param_mode == "box_2d":
        bound_cols = ["u_lo", "u_hi", "v_lo", "v_hi"]
    all_cols = ["node_id", "state"] + reg_cols + bound_cols + ["depth"]

    base_selects: list[str] = []
    for st, ext in zip(auto.start_transitions, start_exts):
        upd_map = {sem.reg_alias.get(u.reg, u.reg): u.expr for u in st.updates}
        reg_vals = [
            render_sql(upd_map[r]) if r in upd_map else f"NULL::{typ}"
            for r in sem.live_regs
        ]
        where_terms = [f"n.qm_id = {start_lit}"]
        if st.label:
            where_terms.append(f"strpos({labels_sql}, {_sql_literal('|' + st.label + '|')}) > 0")
        where_terms.extend(defined_guards(st.required_properties))
        where_terms.extend(render_sql(g) for g in ext.non_param_guards)

        bound_vals: list[str] = []
        if sem.param_mode == "interval_1d":
            lo_e = [render_sql(e) for e in ext.p_lowers]
            hi_e = [render_sql(e) for e in ext.p_uppers]
            lo_s = _sql_greatest(lo_e) if lo_e else f"NULL::{typ}"
            hi_s = _sql_least(hi_e) if hi_e else f"NULL::{typ}"
            bound_vals = [lo_s, hi_s]
            if lo_e and hi_e:
                where_terms.append(f"({lo_s}) <= ({hi_s})")
        elif sem.param_mode == "box_2d":
            ulo = [render_sql(e) for e in ext.u_lowers]
            uhi = [render_sql(e) for e in ext.u_uppers]
            vlo = [render_sql(e) for e in ext.v_lowers]
            vhi = [render_sql(e) for e in ext.v_uppers]
            ulo_s = _sql_greatest(ulo) if ulo else f"NULL::{typ}"
            uhi_s = _sql_least(uhi) if uhi else f"NULL::{typ}"
            vlo_s = _sql_greatest(vlo) if vlo else f"NULL::{typ}"
            vhi_s = _sql_least(vhi) if vhi else f"NULL::{typ}"
            bound_vals = [ulo_s, uhi_s, vlo_s, vhi_s]
            if ulo and uhi:
                where_terms.append(f"({ulo_s}) <= ({uhi_s})")
            if vlo and vhi:
                where_terms.append(f"({vlo_s}) <= ({vhi_s})")

        sel_items = ["n.id", f"{st.dst}::INTEGER"] + reg_vals + bound_vals + ["0::INTEGER"]
        base_selects.append(
            f"    SELECT {', '.join(sel_items)}\n"
            f"    FROM {nodes_table} n\n"
            f"    WHERE {' AND '.join(where_terms)}"
        )

    tclass_map: dict[tuple, int] = {}
    tclass_defs: list[tuple[frozenset[str], _GuardExtraction, dict[str, Expr]]] = []
    auto_rows: list[str] = []
    for step, ext in zip(auto.step_transitions, step_exts):
        upd_map = {
            sem.reg_alias.get(u.reg, u.reg): _canonicalize_regs(u.expr, sem.reg_alias)
            for u in step.node.updates
            if sem.reg_alias.get(u.reg, u.reg) in sem.live_regs
        }
        sig = (step.node.required_properties, ext, tuple(sorted(upd_map.items())))
        if sig not in tclass_map:
            tclass_map[sig] = len(tclass_defs)
            tclass_defs.append((step.node.required_properties, ext, upd_map))
        cid = tclass_map[sig]
        edge_kind = step.edge.label.lstrip(":")
        target_label = f"|{step.node.label}|" if step.node.label else ""
        inverse = "TRUE" if step.edge.direction == "in" else "FALSE"
        auto_rows.append(
            f"({step.src}, {step.dst}, {_sql_literal(edge_kind)}, {_sql_literal(target_label)}, {cid}, {inverse})"
        )

    accept_list = ", ".join(str(s) for s in sorted(auto.accept_states))
    directions = {step.edge.direction for step in auto.step_transitions}
    links_queries = []
    if "out" in directions:
        links_queries.append(f"SELECT src, dst, kind, FALSE AS inverse FROM {edges_table}")
    if "in" in directions:
        links_queries.append(f"SELECT dst AS src, src AS dst, kind, TRUE AS inverse FROM {edges_table}")
    links_sql = " UNION ALL ".join(links_queries)

    def _case_by_class(per_class: list[str]) -> str:
        if len(set(per_class)) == 1:
            return per_class[0]
        branches = " ".join(f"WHEN {i} THEN ({v})" for i, v in enumerate(per_class))
        return f"(CASE a.tclass {branches} END)"

    next_reg_exprs = [
        _case_by_class([render_sql(u[r]) if r in u else f"w.r_{r}" for _p, _e, u in tclass_defs])
        for r in sem.live_regs
    ]
    next_bound_exprs: list[str] = []
    step_where_per_class: list[str] = []

    if sem.param_mode == "interval_1d":
        p_lo_c, p_hi_c = [], []
        for props, ext, _u in tclass_defs:
            nlo = _sql_merge_bound("w.p_lo", [render_sql(e) for e in ext.p_lowers], is_lower=True)
            nhi = _sql_merge_bound("w.p_hi", [render_sql(e) for e in ext.p_uppers], is_lower=False)
            p_lo_c.append(nlo)
            p_hi_c.append(nhi)
            terms = defined_guards(props) + [render_sql(g) for g in ext.non_param_guards]
            terms.append(f"(({nlo}) IS NULL OR ({nhi}) IS NULL OR ({nlo}) <= ({nhi}))")
            step_where_per_class.append(" AND ".join(terms))
        next_bound_exprs = [_case_by_class(p_lo_c), _case_by_class(p_hi_c)]
    elif sem.param_mode == "box_2d":
        ulo_c, uhi_c, vlo_c, vhi_c = [], [], [], []
        for props, ext, _u in tclass_defs:
            nulo = _sql_merge_bound("w.u_lo", [render_sql(e) for e in ext.u_lowers], is_lower=True)
            nuhi = _sql_merge_bound("w.u_hi", [render_sql(e) for e in ext.u_uppers], is_lower=False)
            nvlo = _sql_merge_bound("w.v_lo", [render_sql(e) for e in ext.v_lowers], is_lower=True)
            nvhi = _sql_merge_bound("w.v_hi", [render_sql(e) for e in ext.v_uppers], is_lower=False)
            ulo_c.append(nulo)
            uhi_c.append(nuhi)
            vlo_c.append(nvlo)
            vhi_c.append(nvhi)
            terms = defined_guards(props) + [render_sql(g) for g in ext.non_param_guards]
            terms.append(f"(({nulo}) IS NULL OR ({nuhi}) IS NULL OR ({nulo}) <= ({nuhi}))")
            terms.append(f"(({nvlo}) IS NULL OR ({nvhi}) IS NULL OR ({nvlo}) <= ({nvhi}))")
            step_where_per_class.append(" AND ".join(terms))
        next_bound_exprs = [
            _case_by_class(ulo_c),
            _case_by_class(uhi_c),
            _case_by_class(vlo_c),
            _case_by_class(vhi_c),
        ]
    else:
        for props, ext, _u in tclass_defs:
            terms = defined_guards(props) + [render_sql(g) for g in ext.non_param_guards]
            step_where_per_class.append(" AND ".join(terms) if terms else "TRUE")

    class_guard_sql = (
        step_where_per_class[0]
        if len(step_where_per_class) == 1
        else "(" + " OR ".join(f"(a.tclass = {i} AND ({c}))" for i, c in enumerate(step_where_per_class)) + ")"
    )
    next_items = ["n.id", "a.target_state"] + next_reg_exprs + next_bound_exprs + ["w.depth + 1"]

    cte_sql = (
        f"walk({', '.join(all_cols)}) AS (\n"
        + f"\n    {union_mode}\n".join(base_selects)
        + f"\n    {union_mode}\n"
        + f"    SELECT {', '.join(next_items)}\n"
        + "    FROM walk w\n"
        + "    JOIN automaton a ON a.source_state = w.state\n"
        + "    JOIN links e ON e.src = w.node_id AND e.kind = a.kind AND e.inverse = a.inverse\n"
        + f"    JOIN {nodes_table} n ON n.id = e.dst\n"
        + f"    WHERE w.depth < {int(hop_bound)}\n"
        + f"      AND (a.target_label = '' OR strpos({labels_sql}, a.target_label) > 0)\n"
        + f"      AND ({class_guard_sql})\n"
        + ")"
    )
    inner_sql = (
        "WITH RECURSIVE\n"
        "automaton(source_state, target_state, kind, target_label, tclass, inverse) AS (VALUES\n"
        f"    {',\n    '.join(auto_rows)}\n"
        "),\n"
        f"links AS ({links_sql}),\n"
        f"{cte_sql}\n"
        "SELECT 1 AS hit FROM walk\n"
        f"WHERE state IN ({accept_list})"
    )
    full_sql = f"SELECT EXISTS (\n{inner_sql}\n) AS hit"

    contract = "exact_int128" if sem.is_int else ("exact_decimal38_15" if use_decimal_real else "ieee754_float64")
    engine_label = "recap_style_sql" if union_mode == "UNION ALL" else "remp_bounded_union_sql"
    return RecapStyleQuery(
        sql=full_sql,
        cte_sql=cte_sql,
        union_mode=union_mode,
        hop_bound=int(hop_bound),
        real_type=real_type,
        numeric_contract=contract,
        engine_label=engine_label,
    )
