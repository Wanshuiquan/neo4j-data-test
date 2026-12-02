"""Spanner Omni GQL (2026.r2.1-beta) REMP Compiler.

Compiles any parsed `RempQuery` / `Automaton` / `ParamPlan` into native Spanner
Property Graph GQL (`GRAPH remp_graph MATCH ...`) runnable verbatim on live
Spanner Omni `2026.r2.1-beta`.

Zero case-name matching, zero oracle/CSV access.

Generic Property Graph Schema (`remp_graph`):
  - `RempNode AS Node`:
      `node_id STRING(MAX)`, `labels_pipe STRING(MAX)` (`|lbl1|lbl2|` or `|`),
      `is_literal BOOL`, `props JSON` (resolved inline + `type:"value"` literal
      attribute edges).
  - `RempDirEdge AS DirEdge`:
      `src_id STRING(MAX)`, `dst_id STRING(MAX)`, `edge_id INT64`,
      `dir STRING(8)` (`'out'` or `'in'`), `edge_label STRING(MAX)`,
      `is_literal_attr_edge BOOL`, `props JSON`.

Compilation tiers & equivalence classes (per `review/Experiment.md` E1):
  - Star-free REMPs (`spanner_star_free`):
      `equivalence_class = "exact_unbounded"`, `bounded_max_hops = None`.
      Exact WALK matching (Spanner default), symbolic register propagation,
      compile-time parameter elimination & tight witness computation, exact MDB
      path formatting, canonical single-witness per `(start, end)` via `NEXT` +
      `GROUP BY`.
  - Unbounded `+`/`*` REMPs (`spanner_bounded_qpp` / `spanner_bounded_unroll`):
      `equivalence_class = "bounded_approximation"`, `bounded_max_hops = max_hops`.
      Native Spanner bounded quantified path patterns `{1, max_hops}` inside
      `MATCH p = ANY SHORTEST (... WHERE ...)` (all data constraints evaluated
      BEFORE path selection!), exact witness extraction via `ARRAY_MAX`/`ARRAY_MIN`
      over `ARRAY_TRANSFORM`, exact MDB path formatting via `EDGES(p)`, and
      canonical deduplication per `(start, end)`.
"""
from __future__ import annotations

import re
from typing import Any, Literal, Mapping, Sequence

from .ast import (
    AttrRef,
    BinOp,
    BoolLit,
    Cmp,
    Expr,
    FloatLit,
    IntCeilDiv,
    IntFloorDiv,
    IntLit,
    LogicOp,
    ParamRef,
    RegRef,
    RempQuery,
    StrLit,
    UnaryOp,
    collect_attrs,
    collect_params,
    collect_regs,
    conjuncts,
    substitute_expr,
)
from .automaton import (
    Automaton,
    EdgeTransition,
    NodeTransition,
    StepTransition,
    UnrolledBranch,
    compile_automaton,
    unroll_bounded_branches,
    unroll_star_free_branches,
)
from .gql_iso import (
    GqlTranslation,
    _FlatSegment,
    _can_use_flat_unbounded,
    _decompose_flat_automaton,
    _qualify_attrs,
)
from .parser import parse_remp
from .qe import BoundSpec, ParamPlan, analyze_guard_list, analyze_parameters


_SPANNER_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SPANNER_RESERVED = frozenset({
    "ALL", "AND", "ANY", "ARRAY", "AS", "ASC", "ASSERT_ROWS_MODIFIED", "AT",
    "BETWEEN", "BY", "CASE", "CAST", "COLLATE", "CONTAINS", "CREATE", "CROSS",
    "CUBE", "CURRENT", "DEFAULT", "DEFINE", "DESC", "DISTINCT", "ELSE", "END",
    "ENUM", "ESCAPE", "EXCEPT", "EXCLUDE", "EXISTS", "EXTRACT", "FALSE",
    "FETCH", "FILTER", "FOLLOWING", "FOR", "FROM", "FULL", "GRAPH", "GROUP",
    "GROUPING", "GROUPS", "HASH", "HAVING", "IF", "IGNORE", "IN", "INNER",
    "INTERSECT", "INTERVAL", "INTO", "IS", "JOIN", "LATERAL", "LEFT", "LET",
    "LIKE", "LIMIT", "LOOKUP", "MATCH", "MERGE", "NATURAL", "NEW", "NEXT",
    "NO", "NOT", "NULL", "NULLS", "OF", "ON", "OR", "ORDER", "OUTER", "OVER",
    "PARTITION", "PRECEDING", "PROTO", "RANGE", "RECURSIVE", "RESPECT",
    "RETURN", "RIGHT", "ROLLUP", "ROWS", "SELECT", "SET", "SOME", "STRUCT",
    "TABLESAMPLE", "THEN", "TO", "TREAT", "TRUE", "UNBOUNDED", "UNION",
    "UNNEST", "USING", "WHEN", "WHERE", "WINDOW", "WITH", "WITHIN",
})
AttrKind = Literal["int", "float", "str", "bool"]


def _sp_ident(name: str) -> str:
    if _SPANNER_IDENT_RE.fullmatch(name) and name.upper() not in _SPANNER_RESERVED:
        return name
    return "`" + name.replace("`", "``") + "`"


def _sp_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _sp_label_pred(var: str, label: str) -> str | None:
    if not label:
        return None
    return f"STRPOS({var}.labels_pipe, {_sp_str('|' + label + '|')}) > 0"


def _sp_prop_extract(elem_var: str, attr_name: str, kind: AttrKind) -> str:
    """Extract a typed scalar from Spanner `JSON` property bag `elem.props`."""
    raw = f"{elem_var}.props[{_sp_str(attr_name)}]"
    if kind == "str":
        return f"SAFE.STRING({raw})"
    if kind == "bool":
        return f"SAFE.BOOL({raw})"
    if kind == "int":
        # Exact 64-bit integer extraction without float64 rounding (preserves 2^53+1 and INT64_MAX; NULL for non-ints).
        return f"SAFE.INT64({raw})"
    return f"SAFE.FLOAT64({raw})"


def _infer_attr_kinds(expr: Expr, theory: Literal["INT", "REAL"]) -> dict[str, AttrKind]:
    """Infer expected scalar type (`str`, `bool`, `int`, `float`) for each `AttrRef` in `expr`."""
    default_num: AttrKind = "int" if theory == "INT" else "float"
    kinds: dict[str, AttrKind] = {}

    def _walk(e: Expr) -> None:
        if isinstance(e, Cmp):
            if isinstance(e.left, AttrRef) and isinstance(e.right, StrLit):
                kinds[e.left.name] = "str"
            elif isinstance(e.right, AttrRef) and isinstance(e.left, StrLit):
                kinds[e.right.name] = "str"
            elif isinstance(e.left, AttrRef) and isinstance(e.right, BoolLit):
                kinds[e.left.name] = "bool"
            elif isinstance(e.right, AttrRef) and isinstance(e.left, BoolLit):
                kinds[e.right.name] = "bool"
            _walk(e.left)
            _walk(e.right)
        elif isinstance(e, BinOp):
            _walk(e.left)
            _walk(e.right)
        elif isinstance(e, (IntCeilDiv, IntFloorDiv)):
            _walk(e.num)
            _walk(e.den)
        elif isinstance(e, UnaryOp):
            _walk(e.operand)
        elif isinstance(e, LogicOp):
            for o in e.operands:
                _walk(o)
        elif isinstance(e, AttrRef):
            kinds.setdefault(e.name, default_num)

    _walk(expr)
    return kinds


_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1


def _sp_float_lit(value: int | float) -> str:
    text = repr(float(value))
    if "." not in text and "e" not in text and "E" not in text:
        text += ".0"
    return text


def _sp_num_lit(value: int | float, theory: Literal["INT", "REAL"]) -> str:
    if theory == "INT":
        return str(int(value))
    return _sp_float_lit(value)


def _sp_real_step_up(val_expr: str) -> str:
    return f"(({val_expr}) + GREATEST(1.0, ABS(CAST({val_expr} AS FLOAT64)) * 1e-12))"


def _sp_real_step_down(val_expr: str) -> str:
    return f"(({val_expr}) - GREATEST(1.0, ABS(CAST({val_expr} AS FLOAT64)) * 1e-12))"


def _sp_expr(
    expr: Expr,
    *,
    theory: Literal["INT", "REAL"],
    default_elem: str | None = None,
    attr_kinds: Mapping[str, AttrKind] | None = None,
    param_map: Mapping[str, str] | None = None,
) -> str:
    """Render an expression AST into valid Spanner Omni GoogleSQL/GQL syntax."""
    default_num: AttrKind = "int" if theory == "INT" else "float"

    if isinstance(expr, BoolLit):
        return "TRUE" if expr.value else "FALSE"
    if isinstance(expr, IntLit):
        if _INT64_MIN <= expr.value <= _INT64_MAX:
            return str(int(expr.value))
        return _sp_float_lit(expr.value)
    if isinstance(expr, FloatLit):
        return _sp_float_lit(expr.value)
    if isinstance(expr, StrLit):
        return _sp_str(expr.value)
    if isinstance(expr, AttrRef):
        if "." in expr.name:
            elem, attr = expr.name.split(".", 1)
            kind = (attr_kinds or {}).get(expr.name, (attr_kinds or {}).get(attr, default_num))
            return _sp_prop_extract(elem, attr, kind)
        assert default_elem is not None, f"Unqualified AttrRef {expr.name!r} without default_elem"
        kind = (attr_kinds or {}).get(expr.name, default_num)
        return _sp_prop_extract(default_elem, expr.name, kind)
    if isinstance(expr, ParamRef):
        if param_map and expr.name in param_map:
            return param_map[expr.name]
        return f"__p_{_sp_ident(expr.name)}"
    if isinstance(expr, RegRef):
        raise ValueError(f"Unresolved RegRef ??{expr.name} reached Spanner expression emitter")
    if isinstance(expr, UnaryOp):
        inner = _sp_expr(expr.operand, theory=theory, default_elem=default_elem, attr_kinds=attr_kinds, param_map=param_map)
        if expr.op == "not":
            return f"(NOT ({inner}))"
        return f"({expr.op}({inner}))"
    if isinstance(expr, BinOp):
        l = _sp_expr(expr.left, theory=theory, default_elem=default_elem, attr_kinds=attr_kinds, param_map=param_map)
        r = _sp_expr(expr.right, theory=theory, default_elem=default_elem, attr_kinds=attr_kinds, param_map=param_map)
        if expr.op == "%":
            return f"IF(({r}) = 0, NULL, MOD(MOD({l}, {r}) + ABS({r}), ABS({r})))"
        if expr.op == "/":
            if theory == "INT":
                return (
                    f"IF(({r}) = 0, NULL, DIV({l}, {r}) - "
                    f"IF(MOD({l}, {r}) <> 0 AND (({l}) < 0) <> (({r}) < 0), 1, 0))"
                )
            return f"IF(({r}) = 0.0, NULL, ({l} / {r}))"
        return f"({l} {expr.op} {r})"
    if isinstance(expr, IntFloorDiv):
        n = _sp_expr(expr.num, theory="INT", default_elem=default_elem, attr_kinds=attr_kinds, param_map=param_map)
        d = _sp_expr(expr.den, theory="INT", default_elem=default_elem, attr_kinds=attr_kinds, param_map=param_map)
        return f"IF(({d}) = 0, NULL, DIV({n}, {d}) - IF(MOD({n}, {d}) < 0, 1, 0))"
    if isinstance(expr, IntCeilDiv):
        n = _sp_expr(expr.num, theory="INT", default_elem=default_elem, attr_kinds=attr_kinds, param_map=param_map)
        d = _sp_expr(expr.den, theory="INT", default_elem=default_elem, attr_kinds=attr_kinds, param_map=param_map)
        return f"IF(({d}) = 0, NULL, DIV({n}, {d}) + IF(MOD({n}, {d}) > 0, 1, 0))"
    if isinstance(expr, Cmp):
        l = _sp_expr(expr.left, theory=theory, default_elem=default_elem, attr_kinds=attr_kinds, param_map=param_map)
        r = _sp_expr(expr.right, theory=theory, default_elem=default_elem, attr_kinds=attr_kinds, param_map=param_map)
        op = {"==": "=", "!=": "<>"}.get(expr.op, expr.op)
        return f"({l} {op} {r})"
    if isinstance(expr, LogicOp):
        sep = " AND " if expr.op == "and" else " OR "
        parts = [
            _sp_expr(o, theory=theory, default_elem=default_elem, attr_kinds=attr_kinds, param_map=param_map)
            for o in expr.operands
        ]
        return "(" + sep.join(parts) + ")"
    raise TypeError(f"Unsupported Expr: {type(expr).__name__}")


def _sp_greatest(items: Sequence[str]) -> str:
    unique = list(dict.fromkeys(items))
    assert unique
    if len(unique) == 1:
        return unique[0]
    return "GREATEST(" + ", ".join(unique) + ")"


def _sp_least(items: Sequence[str]) -> str:
    unique = list(dict.fromkeys(items))
    assert unique
    if len(unique) == 1:
        return unique[0]
    return "LEAST(" + ", ".join(unique) + ")"


def _sp_bound_expr(
    b: BoundSpec,
    *,
    is_lower: bool,
    theory: Literal["INT", "REAL"],
    attr_kinds: Mapping[str, AttrKind],
    param_map: Mapping[str, str],
) -> str:
    base = _sp_expr(b.expr, theory=theory, attr_kinds=attr_kinds, param_map=param_map)
    if not b.strict:
        return base
    if theory == "INT":
        return f"(({base}) + 1)" if is_lower else f"(({base}) - 1)"
    return base


def _sp_param_plan_clauses(
    plan: ParamPlan,
    theory: Literal["INT", "REAL"],
    attr_kinds: Mapping[str, AttrKind],
) -> tuple[list[str], dict[str, str], list[str]]:
    """Build Spanner `FILTER` conditions and `LET` tight witness bindings for a `ParamPlan`."""
    filters: list[str] = []
    param_map: dict[str, str] = {}
    lets: list[str] = []

    for pname in plan.elimination_order:
        spec = plan.params[pname]
        var = f"__p_{_sp_ident(pname)}"
        if spec.kind == "equality" and spec.equality_expr is not None:
            eq_sql = _sp_expr(spec.equality_expr, theory=theory, attr_kinds=attr_kinds, param_map=param_map)
            lets.append(f"LET {var} = {eq_sql}")
            param_map[pname] = var
            for extra_eq in spec.extra_equalities:
                filters.append(f"({var} = {_sp_expr(extra_eq, theory=theory, attr_kinds=attr_kinds, param_map=param_map)})")
            for lb in spec.lower_bounds:
                op = ">" if lb.strict else ">="
                filters.append(f"({var} {op} {_sp_expr(lb.expr, theory=theory, attr_kinds=attr_kinds, param_map=param_map)})")
            for ub in spec.upper_bounds:
                op = "<" if ub.strict else "<="
                filters.append(f"({var} {op} {_sp_expr(ub.expr, theory=theory, attr_kinds=attr_kinds, param_map=param_map)})")
            for neq in spec.neq_bounds:
                filters.append(f"({var} <> {_sp_expr(neq, theory=theory, attr_kinds=attr_kinds, param_map=param_map)})")
            continue

        if spec.kind in ("coupled_linear", "nonlinear") or spec.witness_rule == "solver_required":
            raise NotImplementedError(
                f"Parameter ?{pname} (kind={spec.kind!r}) requires multi-variable or nonlinear QE "
                "not supported inline in Spanner GQL branch elimination."
            )

        lbs = spec.lower_bounds
        ubs = spec.upper_bounds
        neq_sqls = [_sp_expr(neq, theory=theory, attr_kinds=attr_kinds, param_map=param_map) for neq in spec.neq_bounds]

        for lb in lbs:
            l_sql = _sp_expr(lb.expr, theory=theory, attr_kinds=attr_kinds, param_map=param_map)
            for ub in ubs:
                u_sql = _sp_expr(ub.expr, theory=theory, attr_kinds=attr_kinds, param_map=param_map)
                if theory == "INT":
                    eff_l = f"(({l_sql}) + 1)" if lb.strict else l_sql
                    eff_u = f"(({u_sql}) - 1)" if ub.strict else u_sql
                    filters.append(f"({eff_l} <= {eff_u})")
                else:
                    op = "<" if (lb.strict or ub.strict) else "<="
                    filters.append(f"({l_sql} {op} {u_sql})")

        if lbs and not ubs:
            if theory == "INT":
                eff_ls = [_sp_bound_expr(b, is_lower=True, theory="INT", attr_kinds=attr_kinds, param_map=param_map) for b in lbs]
                base_w = _sp_greatest(eff_ls)
                if neq_sqls:
                    hit_cond = " OR ".join(f"(({base_w}) = ({nv}))" for nv in neq_sqls)
                    jump_w = f"({_sp_greatest([base_w, *neq_sqls])} + 1)"
                    w_expr = f"IF({hit_cond}, {jump_w}, {base_w})"
                else:
                    w_expr = base_w
            else:
                non_strict = [_sp_expr(b.expr, theory="REAL", attr_kinds=attr_kinds, param_map=param_map) for b in lbs if not b.strict]
                strict_ls = [_sp_expr(b.expr, theory="REAL", attr_kinds=attr_kinds, param_map=param_map) for b in lbs if b.strict]
                if non_strict and not strict_ls:
                    base_w = _sp_greatest(non_strict)
                elif strict_ls and not non_strict:
                    base_w = _sp_real_step_up(_sp_greatest(strict_ls))
                else:
                    ns_m = _sp_greatest(non_strict)
                    st_m = _sp_greatest(strict_ls)
                    base_w = f"IF(({ns_m}) > ({st_m}), ({ns_m}), {_sp_real_step_up(st_m)})"
                if neq_sqls:
                    hit_cond = " OR ".join(f"(({base_w}) = ({nv}))" for nv in neq_sqls)
                    jump_w = _sp_real_step_up(_sp_greatest([base_w, *neq_sqls]))
                    w_expr = f"IF({hit_cond}, {jump_w}, {base_w})"
                else:
                    w_expr = base_w
            lets.append(f"LET {var} = {w_expr}")
        elif ubs and not lbs:
            if theory == "INT":
                eff_us = [_sp_bound_expr(b, is_lower=False, theory="INT", attr_kinds=attr_kinds, param_map=param_map) for b in ubs]
                base_w = _sp_least(eff_us)
                if neq_sqls:
                    hit_cond = " OR ".join(f"(({base_w}) = ({nv}))" for nv in neq_sqls)
                    jump_w = f"({_sp_least([base_w, *neq_sqls])} - 1)"
                    w_expr = f"IF({hit_cond}, {jump_w}, {base_w})"
                else:
                    w_expr = base_w
            else:
                non_strict = [_sp_expr(b.expr, theory="REAL", attr_kinds=attr_kinds, param_map=param_map) for b in ubs if not b.strict]
                strict_us = [_sp_expr(b.expr, theory="REAL", attr_kinds=attr_kinds, param_map=param_map) for b in ubs if b.strict]
                if non_strict and not strict_us:
                    base_w = _sp_least(non_strict)
                elif strict_us and not non_strict:
                    base_w = _sp_real_step_down(_sp_least(strict_us))
                else:
                    ns_m = _sp_least(non_strict)
                    st_m = _sp_least(strict_us)
                    base_w = f"IF(({ns_m}) < ({st_m}), ({ns_m}), {_sp_real_step_down(st_m)})"
                if neq_sqls:
                    hit_cond = " OR ".join(f"(({base_w}) = ({nv}))" for nv in neq_sqls)
                    jump_w = _sp_real_step_down(_sp_least([base_w, *neq_sqls]))
                    w_expr = f"IF({hit_cond}, {jump_w}, {base_w})"
                else:
                    w_expr = base_w
            lets.append(f"LET {var} = {w_expr}")
        elif lbs and ubs:
            if theory == "INT":
                eff_ls = [_sp_bound_expr(b, is_lower=True, theory="INT", attr_kinds=attr_kinds, param_map=param_map) for b in lbs]
                eff_us = [_sp_bound_expr(b, is_lower=False, theory="INT", attr_kinds=attr_kinds, param_map=param_map) for b in ubs]
                max_l = _sp_greatest(eff_ls)
                min_u = _sp_least(eff_us)
                if neq_sqls:
                    when_clauses: list[str] = []
                    for k in range(len(neq_sqls) + 1):
                        cand = max_l if k == 0 else f"(({max_l}) + {k})"
                        checks = [f"(({cand}) <= ({min_u}))"] + [
                            f"(({cand}) <> ({nv}))" for nv in neq_sqls
                        ]
                        when_clauses.append(f"WHEN {' AND '.join(checks)} THEN {cand}")
                    lets.append(f"LET {var} = (CASE {' '.join(when_clauses)} ELSE CAST(NULL AS INT64) END)")
                    filters.append(f"({var} IS NOT NULL)")
                else:
                    lets.append(f"LET {var} = {max_l}")
            else:
                ns_ls = [_sp_expr(b.expr, theory="REAL", attr_kinds=attr_kinds, param_map=param_map) for b in lbs if not b.strict]
                s_ls = [_sp_expr(b.expr, theory="REAL", attr_kinds=attr_kinds, param_map=param_map) for b in lbs if b.strict]
                ns_us = [_sp_expr(b.expr, theory="REAL", attr_kinds=attr_kinds, param_map=param_map) for b in ubs if not b.strict]
                s_us = [_sp_expr(b.expr, theory="REAL", attr_kinds=attr_kinds, param_map=param_map) for b in ubs if b.strict]
                all_ls = ns_ls + s_ls
                all_us = ns_us + s_us
                max_l = _sp_greatest(all_ls)
                min_u = _sp_least(all_us)
                if neq_sqls:
                    caps = [min_u] + [
                        f"IF(({nv}) > ({max_l}), ({nv}), ({min_u}))" for nv in neq_sqls
                    ]
                    u_first = _sp_least(caps)
                    mid_safe = f"((({max_l}) + ({u_first})) / 2.0)"
                    when_parts: list[str] = []
                    if ns_ls:
                        m_ns_l = _sp_greatest(ns_ls)
                        conds_l = [f"(({m_ns_l}) <> ({nv}))" for nv in neq_sqls]
                        if s_ls:
                            m_s_l = _sp_greatest(s_ls)
                            conds_l.insert(0, f"(({m_ns_l}) > ({m_s_l}))")
                        when_parts.append(f"WHEN {' AND '.join(conds_l)} THEN ({m_ns_l})")
                    if ns_us:
                        m_ns_u = _sp_least(ns_us)
                        conds_u = [f"(({m_ns_u}) <> ({nv}))" for nv in neq_sqls]
                        if s_us:
                            m_s_u = _sp_least(s_us)
                            conds_u.insert(0, f"(({m_ns_u}) < ({m_s_u}))")
                        when_parts.append(f"WHEN {' AND '.join(conds_u)} THEN ({m_ns_u})")
                    when_parts.append(f"WHEN ({max_l}) < ({min_u}) THEN {mid_safe}")
                    w_expr = f"(CASE {' '.join(when_parts)} ELSE CAST(NULL AS FLOAT64) END)"
                    lets.append(f"LET {var} = {w_expr}")
                    filters.append(f"({var} IS NOT NULL)")
                elif not s_ls:
                    lets.append(f"LET {var} = {max_l}")
                elif not s_us:
                    lets.append(f"LET {var} = {min_u}")
                elif not ns_ls and not ns_us:
                    lets.append(f"LET {var} = ((({max_l}) + ({min_u})) / 2.0)")
                else:
                    when_parts = []
                    if ns_ls:
                        m_ns_l = _sp_greatest(ns_ls)
                        m_s_l = _sp_greatest(s_ls)
                        when_parts.append(f"WHEN ({m_ns_l}) > ({m_s_l}) THEN ({m_ns_l})")
                    if ns_us:
                        m_ns_u = _sp_least(ns_us)
                        m_s_u = _sp_least(s_us)
                        when_parts.append(f"WHEN ({m_ns_u}) < ({m_s_u}) THEN ({m_ns_u})")
                    lets.append(f"LET {var} = (CASE {' '.join(when_parts)} ELSE ((({max_l}) + ({min_u})) / 2.0) END)")
        else:
            zero = _sp_num_lit(0, theory)
            if neq_sqls:
                hit_cond = " OR ".join(f"({zero} = ({nv}))" for nv in neq_sqls)
                if theory == "INT":
                    jump_w = f"({_sp_greatest([zero, *neq_sqls])} + 1)"
                else:
                    jump_w = _sp_real_step_up(_sp_greatest([zero, *neq_sqls]))
                lets.append(f"LET {var} = IF({hit_cond}, {jump_w}, {zero})")
            else:
                lets.append(f"LET {var} = {zero}")
        if theory == "REAL":
            for lb in lbs:
                if lb.strict:
                    l_sql = _sp_expr(lb.expr, theory="REAL", attr_kinds=attr_kinds, param_map=param_map)
                    filters.append(f"({var} > ({l_sql}))")
            for ub in ubs:
                if ub.strict:
                    u_sql = _sp_expr(ub.expr, theory="REAL", attr_kinds=attr_kinds, param_map=param_map)
                    filters.append(f"({var} < ({u_sql}))")
            for nv in neq_sqls:
                filters.append(f"({var} <> ({nv}))")
        param_map[pname] = var

    for res in plan.residual_constraints:
        if isinstance(res, BoolLit) and res.value:
            continue
        if isinstance(res, Cmp) and res.op == "==" and res.left == res.right:
            continue
        filters.append(_sp_expr(res, theory=theory, attr_kinds=attr_kinds, param_map=param_map))

    return filters, param_map, lets


def _sp_wrap_dedup_and_project(
    query: RempQuery,
    branch_blocks: Sequence[str],
) -> tuple[str, list[str]]:
    """Wrap one or more Spanner GQL branch blocks with canonical `(start, end)` deduplication.

    Each branch block MUST return:
      `__remp_s`, `__remp_t`, `__remp_hops`, `__remp_prio`, `__remp_path`,
      and `__c0`, `__c1`, ... matching `query.return_items`.
    """
    cols = [item.alias for item in query.return_items]
    struct_fields = ", ".join(f"__c{i}" for i in range(len(cols)))
    final_proj = ", ".join(
        f"__remp_best.__c{i} AS {_sp_ident(alias)}" for i, alias in enumerate(cols)
    )

    body = "\nUNION ALL\n".join(branch_blocks)
    lines = [
        "GRAPH remp_graph",
        body,
        "NEXT",
        f"RETURN ARRAY_AGG(STRUCT({struct_fields}) ORDER BY __remp_hops ASC, __remp_prio ASC, __remp_path ASC LIMIT 1)[OFFSET(0)] AS __remp_best",
        "GROUP BY __remp_s, __remp_t",
        "NEXT",
        f"RETURN {final_proj}",
    ]
    if query.limit is not None:
        lines.append(f"LIMIT {query.limit}")
    return "\n".join(lines), cols


def _sp_outer_where_expr(
    query: RempQuery,
    *,
    start_var: str,
    end_var: str,
    param_map: Mapping[str, str],
) -> str | None:
    if query.outer_where is None:
        return None
    env = dict(param_map)
    if query.start.kind == "var":
        env[query.start.name] = f"{start_var}.node_id"
    if query.end.kind == "var":
        env[query.end.name] = f"{end_var}.node_id"
    ow_kinds = _infer_attr_kinds(query.outer_where, "REAL")
    return _sp_expr(query.outer_where, theory="REAL", attr_kinds=ow_kinds, param_map=env)


def _sp_branch_return_exprs(
    query: RempQuery,
    *,
    start_var: str,
    end_var: str,
    path_expr: str,
    hops_expr: str,
    prio: int,
    param_map: Mapping[str, str],
) -> str:
    """Emit the standardized branch `RETURN` clause for `_sp_wrap_dedup_and_project`."""
    ret_items = [
        f"{start_var}.node_id AS __remp_s",
        f"{end_var}.node_id AS __remp_t",
        f"{hops_expr} AS __remp_hops",
        f"{prio} AS __remp_prio",
        f"{path_expr} AS __remp_path",
    ]
    for i, item in enumerate(query.return_items):
        if item.is_literal:
            ret_items.append(f"{item.var_name} AS __c{i}")
        elif query.start.kind == "var" and item.var_name == query.start.name:
            ret_items.append(f"{start_var}.node_id AS __c{i}")
        elif query.end.kind == "var" and item.var_name == query.end.name:
            ret_items.append(f"{end_var}.node_id AS __c{i}")
        elif query.path_var is not None and item.var_name == query.path_var:
            ret_items.append(f"{path_expr} AS __c{i}")
        elif item.var_name in param_map:
            ret_items.append(f"{param_map[item.var_name]} AS __c{i}")
        else:
            ret_items.append(f"__p_{_sp_ident(item.var_name)} AS __c{i}")
    return "RETURN " + ", ".join(ret_items)


# ---------------------------------------------------------------------------
# Star-Free / Fixed-Branch Spanner GQL Compiler
# ---------------------------------------------------------------------------

def _compile_spanner_fixed_branch(
    query: RempQuery,
    branch: UnrolledBranch,
    prio: int,
) -> str:
    """Compile one finite `UnrolledBranch` into a native Spanner GQL `MATCH` block."""
    node_vars = [f"n{i}" for i in range(branch.num_hops + 1)]
    edge_vars = [f"e{i}" for i in range(1, branch.num_hops + 1)]

    # Build MATCH pattern using `Node` and `DirEdge`
    pat_parts: list[str] = []
    n0_conds: list[str] = []
    if query.start.kind == "const":
        n0_conds.append(f"{node_vars[0]}.node_id = {_sp_str(query.start.name)}")
    lp0 = _sp_label_pred(node_vars[0], branch.start_node.label)
    if lp0:
        n0_conds.append(lp0)
    n0_w = f" WHERE {' AND '.join(n0_conds)}" if n0_conds else ""
    pat_parts.append(f"({node_vars[0]}:Node{n0_w})")

    for idx, step in enumerate(branch.steps, 1):
        ev = edge_vars[idx - 1]
        nv = node_vars[idx]
        e_conds = [
            f"{ev}.dir = {_sp_str(step.edge.direction)}",
            f"{ev}.edge_label = {_sp_str(step.edge.label)}",
        ]
        n_conds: list[str] = []
        lp = _sp_label_pred(nv, step.node.label)
        if lp:
            n_conds.append(lp)
        if idx == branch.num_hops and query.end.kind == "const":
            n_conds.append(f"{nv}.node_id = {_sp_str(query.end.name)}")
        e_w = f" WHERE {' AND '.join(e_conds)}"
        n_w = f" WHERE {' AND '.join(n_conds)}" if n_conds else ""
        pat_parts.append(f"-[{ev}:DirEdge{e_w}]->({nv}:Node{n_w})")

    # Zero-hop const end check if start was var and end was const
    filters: list[str] = []
    if branch.num_hops == 0 and query.end.kind == "const":
        filters.append(f"{node_vars[0]}.node_id = {_sp_str(query.end.name)}")
    if query.is_same_var_endpoints and branch.num_hops > 0:
        filters.append(f"{node_vars[0]}.node_id = {node_vars[-1]}.node_id")

    # Symbolic register propagation + attribute kind inference + definedness checks
    reg_env: dict[str, Expr] = {}
    branch_guards: list[tuple[int, Expr]] = []
    attr_kinds: dict[str, AttrKind] = {}
    unsat = False

    def _process(trans: NodeTransition | EdgeTransition, elem_var: str) -> None:
        nonlocal reg_env, unsat
        # Infer attribute types on this transition before substitution
        t_kinds = _infer_attr_kinds(trans.guard, query.theory)
        for upd in trans.updates:
            t_kinds.update(_infer_attr_kinds(upd.expr, query.theory))
        for prop in sorted(trans.required_properties):
            qname = f"{elem_var}.{prop}"
            kind = t_kinds.get(prop, "int" if query.theory == "INT" else "float")
            attr_kinds[qname] = kind
            filters.append(f"{_sp_prop_extract(elem_var, prop, kind)} IS NOT NULL")

        next_regs = dict(reg_env)
        for upd in trans.updates:
            for r in collect_regs(upd.expr):
                if r not in reg_env:
                    unsat = True
                    return
            q_rhs = _qualify_attrs(upd.expr, elem_var)
            next_regs[upd.reg] = substitute_expr(q_rhs, regs=reg_env)
        reg_env = next_regs

        for r in collect_regs(trans.guard):
            if r not in reg_env:
                unsat = True
                return
        q_guard = _qualify_attrs(trans.guard, elem_var)
        inst_guard = substitute_expr(q_guard, regs=reg_env)
        attr_kinds.update(_infer_attr_kinds(inst_guard, query.theory))
        if not (isinstance(inst_guard, BoolLit) and inst_guard.value):
            branch_guards.append((0, inst_guard))

    _process(branch.start_node, node_vars[0])
    for idx, step in enumerate(branch.steps, 1):
        if unsat:
            break
        _process(step.edge, edge_vars[idx - 1])
        if unsat:
            break
        _process(step.node, node_vars[idx])

    if unsat:
        filters.append("FALSE")
        param_map: dict[str, str] = {p: _sp_num_lit(0, query.theory) for p in sorted(query.params)}
        lets: list[str] = []
    else:
        plan = analyze_guard_list(branch_guards, query.theory)
        p_filters, param_map, lets = _sp_param_plan_clauses(plan, query.theory, attr_kinds)
        filters.extend(p_filters)

    ow_expr = _sp_outer_where_expr(query, start_var=node_vars[0], end_var=node_vars[-1], param_map=param_map)
    if ow_expr is not None:
        filters.append(ow_expr)

    # Exact MDB path string
    if branch.num_hops == 0:
        path_expr = f"CONCAT('[(', {node_vars[0]}.node_id, ')]')"
    else:
        pieces = ["'[(', ", f"{node_vars[0]}.node_id, ')'"]
        for idx, step in enumerate(branch.steps, 1):
            ev = edge_vars[idx - 1]
            nv = node_vars[idx]
            if step.edge.direction == "out":
                pieces.append(f", '-[:', {ev}.edge_label, ']->(', {nv}.node_id, ')'")
            else:
                pieces.append(f", '<-[:', {ev}.edge_label, ']-(', {nv}.node_id, ')'")
        pieces.append(", ']'")
        path_expr = "CONCAT(" + "".join(pieces) + ")"

    lines = ["MATCH " + "".join(pat_parts)]
    if lets:
        lines.extend(lets)
    if filters:
        lines.append("FILTER " + " AND ".join(dict.fromkeys(filters)))
    lines.append(
        _sp_branch_return_exprs(
            query,
            start_var=node_vars[0],
            end_var=node_vars[-1],
            path_expr=path_expr,
            hops_expr=str(branch.num_hops),
            prio=prio,
            param_map=param_map,
        )
    )
    return "\n".join(lines)


def _compile_spanner_star_free(query: RempQuery, automaton: Automaton) -> GqlTranslation:
    branches = unroll_star_free_branches(automaton)
    cols = [item.alias for item in query.return_items]
    if not branches:
        empty_proj = ", ".join(f"CAST(NULL AS STRING) AS {_sp_ident(c)}" for c in cols)
        return GqlTranslation(
            query=f"GRAPH remp_graph\nMATCH (n0:Node WHERE FALSE)\nRETURN {empty_proj}",
            dialect="spanner",
            params={},
            columns=cols,
            strategy="spanner_star_free",
            equivalence_class="exact_unbounded",
            bounded_max_hops=None,
            metadata={"branch_count": 0, "theory": query.theory},
        )

    blocks = [_compile_spanner_fixed_branch(query, br, idx) for idx, br in enumerate(branches)]
    full_query, cols = _sp_wrap_dedup_and_project(query, blocks)
    return GqlTranslation(
        query=full_query,
        dialect="spanner",
        params={},
        columns=cols,
        strategy="spanner_star_free",
        equivalence_class="exact_unbounded",
        bounded_max_hops=None,
        caveats=(),
        metadata={
            "branch_count": len(branches),
            "theory": query.theory,
            "is_star_free": True,
            "uses_registers": automaton.uses_registers,
            "uses_parameters": automaton.uses_parameters,
        },
    )


# ---------------------------------------------------------------------------
# Flat Unbounded (`+`/`*`) Spanner Bounded QPP Compiler (`{1, max_hops}`)
# ---------------------------------------------------------------------------

def _expand_zero_rep_chains(
    chains: list[tuple[NodeTransition, tuple[_FlatSegment, ...]]],
) -> list[tuple[NodeTransition, tuple[_FlatSegment, ...]]]:
    """Split any `min_reps == 0` (`*`) loop segment into 0-rep + `>= 1`-rep (`{1,K}`) chains.

    Spanner Omni requires non-empty quantified ranges `{1, K}` so group arrays `v`/`e`
    are guaranteed non-empty for `ARRAY_MAX`/`ARRAY_MIN`/`ARRAY_FILTER`.
    """
    out: list[tuple[NodeTransition, tuple[_FlatSegment, ...]]] = []
    for snt, segs in chains:
        queue: list[tuple[_FlatSegment, ...]] = [segs]
        for _ in range(len(segs)):
            nxt_q: list[tuple[_FlatSegment, ...]] = []
            for cur in queue:
                zero_idx = next((i for i, sg in enumerate(cur) if sg.kind == "loop" and sg.min_reps == 0), None)
                if zero_idx is None:
                    nxt_q.append(cur)
                else:
                    # 0 iterations: omit this segment
                    nxt_q.append(cur[:zero_idx] + cur[zero_idx + 1:])
                    # >= 1 iterations: upgrade to min_reps=1
                    upgraded = _FlatSegment(kind="loop", steps=cur[zero_idx].steps, min_reps=1)
                    nxt_q.append(cur[:zero_idx] + (upgraded,) + cur[zero_idx + 1:])
            queue = nxt_q
        for q_segs in queue:
            out.append((snt, q_segs))
    return out


def _compile_spanner_flat_unbounded(
    query: RempQuery,
    automaton: Automaton,
    plan: ParamPlan,
    *,
    max_hops: int,
) -> GqlTranslation:
    """Compile flat localizable unbounded REMPs to native Spanner `{1, max_hops}` QPP."""
    raw_chains = _decompose_flat_automaton(automaton)
    chains = _expand_zero_rep_chains(raw_chains)

    # Identify start-bound equality parameters (e.g. `case5`: `?p == age` on start node)
    start_eq_params = {
        p: spec for p, spec in plan.params.items()
        if spec.kind == "equality" and spec.equality_expr is not None and (
            spec.equality_on_start or not collect_attrs(spec.equality_expr)
        )
    }

    blocks: list[str] = []
    for cidx, (start_nt, segs) in enumerate(chains):
        # If a chain has NO loop segments (e.g. zero-hop or finite split from `*`),
        # delegate directly to the exact fixed-branch compiler!
        if all(sg.kind == "step" for sg in segs):
            fixed_br = UnrolledBranch(
                start_node=start_nt,
                steps=tuple(sg.steps[0] for sg in segs),
            )
            blocks.append(_compile_spanner_fixed_branch(query, fixed_br, cidx))
            continue

        start_var = "s"
        end_var = "t"

        # Infer attribute kinds across all transitions in this chain
        all_kinds: dict[str, AttrKind] = _infer_attr_kinds(start_nt.guard, query.theory)
        for seg in segs:
            for st in seg.steps:
                all_kinds.update(_infer_attr_kinds(st.edge.guard, query.theory))
                all_kinds.update(_infer_attr_kinds(st.node.guard, query.theory))

        # Start equality expressions (inlined directly on `s` so they work inside `MATCH ANY SHORTEST (... WHERE ...)`)
        start_param_exprs: dict[str, str] = {}
        for p, spec in start_eq_params.items():
            start_param_exprs[p] = _sp_expr(
                spec.equality_expr,  # type: ignore[arg-type]
                theory=query.theory,
                default_elem=start_var,
                attr_kinds=all_kinds,
                param_map=start_param_exprs,
            )

        # Start node local WHERE conditions
        s_conds: list[str] = []
        if query.start.kind == "const":
            s_conds.append(f"{start_var}.node_id = {_sp_str(query.start.name)}")
        lp_s = _sp_label_pred(start_var, start_nt.label)
        if lp_s:
            s_conds.append(lp_s)
        for prop in sorted(start_nt.required_properties):
            k = all_kinds.get(prop, "int" if query.theory == "INT" else "float")
            s_conds.append(f"{_sp_prop_extract(start_var, prop, k)} IS NOT NULL")
        for c in conjuncts(start_nt.guard):
            cps = collect_params(c)
            if not cps or cps.issubset(start_param_exprs.keys()):
                if isinstance(c, Cmp) and c.op == "==":
                    ls = _sp_expr(c.left, theory=query.theory, default_elem=start_var, attr_kinds=all_kinds, param_map=start_param_exprs)
                    rs = _sp_expr(c.right, theory=query.theory, default_elem=start_var, attr_kinds=all_kinds, param_map=start_param_exprs)
                    if ls == rs:
                        continue
                s_conds.append(
                    _sp_expr(c, theory=query.theory, default_elem=start_var, attr_kinds=all_kinds, param_map=start_param_exprs)
                )
        s_where = f" WHERE {' AND '.join(dict.fromkeys(s_conds))}" if s_conds else ""

        pat_parts = [f"({start_var}:Node{s_where})"]
        # Pre-selector pattern-level WHERE conditions (evaluated BEFORE ANY SHORTEST!)
        outer_where_conds: list[str] = []
        # Track node AND edge bindings for post-MATCH witness computation & interval checks:
        # (var_name, is_group_array, transitions_tuple)
        node_bindings: list[tuple[str, bool, tuple[NodeTransition, ...]]] = [(start_var, False, (start_nt,))]
        edge_bindings: list[tuple[str, bool, tuple[EdgeTransition, ...]]] = []
        prev_was_loop = False

        for sidx, seg in enumerate(segs):
            is_last = sidx == len(segs) - 1
            if seg.kind == "step":
                st = seg.steps[0]
                ev = f"e{sidx}"
                nv = end_var if is_last else f"m{sidx}"
                # If immediately preceded by a QPP, Spanner requires a bridge node `(b{sidx}:Node)` before `-[ev]->`
                bridge = f"(b{sidx}:Node)" if prev_was_loop else ""
                e_conds = [
                    f"{ev}.dir = {_sp_str(st.edge.direction)}",
                    f"{ev}.edge_label = {_sp_str(st.edge.label)}",
                ]
                for prop in sorted(st.edge.required_properties):
                    k = all_kinds.get(prop, "int" if query.theory == "INT" else "float")
                    e_conds.append(f"{_sp_prop_extract(ev, prop, k)} IS NOT NULL")
                for c in conjuncts(st.edge.guard):
                    cps = collect_params(c)
                    if not cps:
                        e_conds.append(_sp_expr(c, theory=query.theory, default_elem=ev, attr_kinds=all_kinds))
                    elif cps.issubset(start_param_exprs.keys()):
                        outer_where_conds.append(
                            _sp_expr(c, theory=query.theory, default_elem=ev, attr_kinds=all_kinds, param_map=start_param_exprs)
                        )
                n_conds: list[str] = []
                lp = _sp_label_pred(nv, st.node.label)
                if lp:
                    n_conds.append(lp)
                if is_last and query.end.kind == "const":
                    n_conds.append(f"{nv}.node_id = {_sp_str(query.end.name)}")
                for prop in sorted(st.node.required_properties):
                    k = all_kinds.get(prop, "int" if query.theory == "INT" else "float")
                    n_conds.append(f"{_sp_prop_extract(nv, prop, k)} IS NOT NULL")
                for c in conjuncts(st.node.guard):
                    cps = collect_params(c)
                    if not cps:
                        n_conds.append(_sp_expr(c, theory=query.theory, default_elem=nv, attr_kinds=all_kinds))
                    elif cps.issubset(start_param_exprs.keys()):
                        outer_where_conds.append(
                            _sp_expr(c, theory=query.theory, default_elem=nv, attr_kinds=all_kinds, param_map=start_param_exprs)
                        )
                e_w = f" WHERE {' AND '.join(dict.fromkeys(e_conds))}"
                n_w = f" WHERE {' AND '.join(dict.fromkeys(n_conds))}" if n_conds else ""
                pat_parts.append(f"{bridge}-[{ev}:DirEdge{e_w}]->({nv}:Node{n_w})")
                node_bindings.append((nv, False, (st.node,)))
                edge_bindings.append((ev, False, (st.edge,)))
                prev_was_loop = False
            else:
                # Native Spanner bounded QPP `((lu)-[le]->(lv)){min_reps, max_hops}`
                u_var = f"lu{sidx}"
                e_var = f"le{sidx}"
                v_var = f"lv{sidx}"

                # Combine alternative loop steps into a disjunction on `(le, lv)`
                step_disj: list[str] = []
                cross_hop_disj_needed = False
                for st in seg.steps:
                    sc: list[str] = [
                        f"{e_var}.dir = {_sp_str(st.edge.direction)}",
                        f"{e_var}.edge_label = {_sp_str(st.edge.label)}",
                    ]
                    lp = _sp_label_pred(v_var, st.node.label)
                    if lp:
                        sc.append(lp)
                    for prop in sorted(st.edge.required_properties):
                        k = all_kinds.get(prop, "int" if query.theory == "INT" else "float")
                        sc.append(f"{_sp_prop_extract(e_var, prop, k)} IS NOT NULL")
                    for prop in sorted(st.node.required_properties):
                        k = all_kinds.get(prop, "int" if query.theory == "INT" else "float")
                        sc.append(f"{_sp_prop_extract(v_var, prop, k)} IS NOT NULL")
                    for c in conjuncts(st.edge.guard):
                        cps = collect_params(c)
                        if not cps:
                            sc.append(_sp_expr(c, theory=query.theory, default_elem=e_var, attr_kinds=all_kinds))
                        elif cps.issubset(start_param_exprs.keys()):
                            cross_hop_disj_needed = True
                    for c in conjuncts(st.node.guard):
                        cps = collect_params(c)
                        if not cps:
                            sc.append(_sp_expr(c, theory=query.theory, default_elem=v_var, attr_kinds=all_kinds))
                        elif cps.issubset(start_param_exprs.keys()):
                            cross_hop_disj_needed = True
                    step_disj.append("(" + " AND ".join(dict.fromkeys(sc)) + ")")

                qpp_local_where = " OR ".join(dict.fromkeys(step_disj))
                pat_parts.append(
                    f"(({u_var}:Node)-[{e_var}:DirEdge]->({v_var}:Node) WHERE {qpp_local_where}){{{max(1, seg.min_reps)},{max_hops}}}"
                )

                # Push start-relative parameter guards (e.g. `v.age >= s.age`) into outer pattern WHERE via ARRAY_FILTER.
                # CRITICAL: When alternative steps exist, NEVER split `(A_local OR B_local) AND (A_param OR B_param)`:
                # each alternative step MUST preserve its complete atomic conjunction
                # `(dir_k AND edge_label_k AND node_label_k AND req_props_k AND local_guard_k AND param_guard_k)`
                # BEFORE taking `OR_k (...)`!
                if cross_hop_disj_needed:
                    if len(seg.steps) == 1 and not any(
                        collect_params(st.edge.guard) for st in seg.steps
                    ):
                        # Pure single-step node-only start-relative filter on `v_var`
                        v_ok_parts: list[str] = []
                        for c in conjuncts(seg.steps[0].node.guard):
                            cps = collect_params(c)
                            if cps and cps.issubset(start_param_exprs.keys()):
                                v_ok_parts.append(
                                    _sp_expr(c, theory=query.theory, default_elem="__v", attr_kinds=all_kinds, param_map=start_param_exprs)
                                )
                        if v_ok_parts:
                            outer_where_conds.append(
                                f"ARRAY_LENGTH(ARRAY_FILTER({v_var}, __v -> NOT COALESCE(({' AND '.join(v_ok_parts)}), FALSE))) = 0"
                            )
                    else:
                        # Combined (e, v) index filter preserving complete atomic conjunction per alternative step
                        elem_checks: list[str] = []
                        for st in seg.steps:
                            ok_parts: list[str] = [
                                f"__e.dir = {_sp_str(st.edge.direction)}",
                                f"__e.edge_label = {_sp_str(st.edge.label)}",
                            ]
                            lp = _sp_label_pred("__v", st.node.label)
                            if lp:
                                ok_parts.append(lp)
                            for prop in sorted(st.edge.required_properties):
                                k = all_kinds.get(prop, "int" if query.theory == "INT" else "float")
                                ok_parts.append(f"{_sp_prop_extract('__e', prop, k)} IS NOT NULL")
                            for prop in sorted(st.node.required_properties):
                                k = all_kinds.get(prop, "int" if query.theory == "INT" else "float")
                                ok_parts.append(f"{_sp_prop_extract('__v', prop, k)} IS NOT NULL")
                            for c in conjuncts(st.edge.guard):
                                cps = collect_params(c)
                                if not cps or cps.issubset(start_param_exprs.keys()):
                                    ok_parts.append(
                                        _sp_expr(c, theory=query.theory, default_elem="__e", attr_kinds=all_kinds, param_map=start_param_exprs)
                                    )
                            for c in conjuncts(st.node.guard):
                                cps = collect_params(c)
                                if not cps or cps.issubset(start_param_exprs.keys()):
                                    ok_parts.append(
                                        _sp_expr(c, theory=query.theory, default_elem="__v", attr_kinds=all_kinds, param_map=start_param_exprs)
                                    )
                            elem_checks.append("(" + " AND ".join(dict.fromkeys(ok_parts)) + ")")
                        combined_ok = " OR ".join(dict.fromkeys(elem_checks))
                        combined_ok = combined_ok.replace("__e.", f"{e_var}[SAFE_OFFSET(__i)].").replace("__v.", f"{v_var}[SAFE_OFFSET(__i)].")
                        outer_where_conds.append(
                            f"ARRAY_LENGTH(ARRAY_FILTER(GENERATE_ARRAY(0, ARRAY_LENGTH({v_var}) - 1), __i -> NOT COALESCE(({combined_ok}), FALSE))) = 0"
                        )

                if is_last:
                    t_conds = [f"{end_var}.node_id = {_sp_str(query.end.name)}"] if query.end.kind == "const" else []
                    t_w = f" WHERE {' AND '.join(t_conds)}" if t_conds else ""
                    pat_parts.append(f"({end_var}:Node{t_w})")
                node_bindings.append((v_var, True, tuple(st.node for st in seg.steps)))
                edge_bindings.append((e_var, True, tuple(st.edge for st in seg.steps)))
                prev_was_loop = True

        if query.is_same_var_endpoints:
            outer_where_conds.append(f"{start_var}.node_id = {end_var}.node_id")

        # Add interval parameter feasibility checks (`max(lower) <= min(upper)`) INSIDE pattern WHERE
        # BEFORE ANY SHORTEST selects a path!
        param_witness_lets: list[str] = []
        post_witness_filters: list[str] = []
        param_map: dict[str, str] = {}
        for pname in plan.elimination_order:
            spec = plan.params[pname]
            pvar = f"__p_{_sp_ident(pname)}"
            if pname in start_param_exprs:
                param_witness_lets.append(f"LET {pvar} = {start_param_exprs[pname]}")
                param_map[pname] = pvar
                continue

            if spec.kind == "equality" and spec.equality_expr is not None:
                raise NotImplementedError(
                    f"Non-start equality parameter ?{pname} cannot be evaluated inside flat QPP; "
                    "route to bounded unroll."
                )

            # Collect lower & upper bound expressions across ALL scalar and group node AND edge bindings
            lb_exprs: list[str] = []
            strict_lb_exprs: list[str] = []
            ub_exprs: list[str] = []
            strict_ub_exprs: list[str] = []

            all_bindings: list[tuple[str, bool, tuple[NodeTransition | EdgeTransition, ...]]] = [
                *node_bindings,
                *edge_bindings,
            ]
            for bvar, is_group, trans_list in all_bindings:
                slot_ids = {t.source_slot for t in trans_list}
                for lb in spec.lower_bounds:
                    if lb.source_slot not in slot_ids:
                        continue
                    if is_group:
                        inner = _sp_expr(lb.expr, theory=query.theory, default_elem="__x", attr_kinds=all_kinds, param_map=start_param_exprs)
                        expr_sql = f"ARRAY_MAX(ARRAY_TRANSFORM({bvar}, __x -> {inner}))"
                    else:
                        expr_sql = _sp_expr(lb.expr, theory=query.theory, default_elem=bvar, attr_kinds=all_kinds, param_map=start_param_exprs)
                    if lb.strict:
                        if query.theory == "INT":
                            lb_exprs.append(f"(({expr_sql}) + 1)")
                        else:
                            strict_lb_exprs.append(expr_sql)
                    else:
                        lb_exprs.append(expr_sql)
                for ub in spec.upper_bounds:
                    if ub.source_slot not in slot_ids:
                        continue
                    if is_group:
                        inner = _sp_expr(ub.expr, theory=query.theory, default_elem="__x", attr_kinds=all_kinds, param_map=start_param_exprs)
                        expr_sql = f"ARRAY_MIN(ARRAY_TRANSFORM({bvar}, __x -> {inner}))"
                    else:
                        expr_sql = _sp_expr(ub.expr, theory=query.theory, default_elem=bvar, attr_kinds=all_kinds, param_map=start_param_exprs)
                    if ub.strict:
                        if query.theory == "INT":
                            ub_exprs.append(f"(({expr_sql}) - 1)")
                        else:
                            strict_ub_exprs.append(expr_sql)
                    else:
                        ub_exprs.append(expr_sql)

            # Feasibility check inside ANY SHORTEST WHERE when both lower and upper bounds exist!
            all_lbs_for_cmp = [(e, False) for e in lb_exprs] + [(e, True) for e in strict_lb_exprs]
            all_ubs_for_cmp = [(e, False) for e in ub_exprs] + [(e, True) for e in strict_ub_exprs]
            for l_e, l_st in all_lbs_for_cmp:
                for u_e, u_st in all_ubs_for_cmp:
                    op = "<" if (l_st or u_st) else "<="
                    outer_where_conds.append(f"({l_e} {op} {u_e})")

            # Tight witness expression (using `param_map` or `start_param_exprs`)
            if lb_exprs and not strict_lb_exprs:
                w_expr = _sp_greatest(lb_exprs)
            elif strict_lb_exprs and not lb_exprs:
                if ub_exprs or strict_ub_exprs:
                    all_u = ub_exprs + strict_ub_exprs
                    w_expr = f"(({_sp_greatest(strict_lb_exprs)} + {_sp_least(all_u)}) / 2.0)"
                else:
                    w_expr = _sp_real_step_up(_sp_greatest(strict_lb_exprs))
            elif lb_exprs and strict_lb_exprs:
                ns_m = _sp_greatest(lb_exprs)
                st_m = _sp_greatest(strict_lb_exprs)
                if ub_exprs or strict_ub_exprs:
                    all_u = ub_exprs + strict_ub_exprs
                    w_expr = f"IF(({ns_m}) > ({st_m}), ({ns_m}), (({st_m}) + ({_sp_least(all_u)})) / 2.0)"
                else:
                    w_expr = f"IF(({ns_m}) > ({st_m}), ({ns_m}), {_sp_real_step_up(st_m)})"
            elif ub_exprs and not strict_ub_exprs:
                w_expr = _sp_least(ub_exprs)
            elif strict_ub_exprs and not ub_exprs:
                w_expr = _sp_real_step_down(_sp_least(strict_ub_exprs))
            elif ub_exprs and strict_ub_exprs:
                w_expr = _sp_least([_sp_least(ub_exprs), _sp_real_step_down(_sp_least(strict_ub_exprs))])
            else:
                w_expr = _sp_num_lit(0, query.theory)

            param_witness_lets.append(f"LET {pvar} = {w_expr}")
            if query.theory == "REAL":
                if strict_lb_exprs:
                    post_witness_filters.append(f"({pvar} > ({_sp_greatest(strict_lb_exprs)}))")
                if strict_ub_exprs:
                    post_witness_filters.append(f"({pvar} < ({_sp_least(strict_ub_exprs)}))")
            param_map[pname] = pvar

        # Build the MATCH clause!
        # Use `MATCH p = ANY SHORTEST ( ... WHERE ... )` so ALL constraints are checked
        # BEFORE selecting the shortest witness path!
        pat_body = " ".join(pat_parts)
        outer_w = f"\n  WHERE {' AND '.join(dict.fromkeys(outer_where_conds))}" if outer_where_conds else ""
        match_stmt = f"MATCH p = ANY SHORTEST (\n  {pat_body}{outer_w}\n)"

        path_expr = (
            f"CONCAT('[(', {start_var}.node_id, ')', "
            "ARRAY_TO_STRING(ARRAY_TRANSFORM(EDGES(p), __ed -> "
            "CONCAT(IF(__ed.dir = 'out', CONCAT('-[:', __ed.edge_label, ']->('), "
            "CONCAT('<-[:', __ed.edge_label, ']-(')), __ed.dst_id, ')')), ''), ']')"
        )

        lines = [match_stmt]
        lines.extend(param_witness_lets)
        ow_expr = _sp_outer_where_expr(query, start_var=start_var, end_var=end_var, param_map=param_map)
        if ow_expr is not None:
            post_witness_filters.append(ow_expr)
        if post_witness_filters:
            lines.append("FILTER " + " AND ".join(dict.fromkeys(post_witness_filters)))
        lines.append(
            _sp_branch_return_exprs(
                query,
                start_var=start_var,
                end_var=end_var,
                path_expr=path_expr,
                hops_expr="PATH_LENGTH(p)",
                prio=cidx,
                param_map=param_map,
            )
        )
        blocks.append("\n".join(lines))

    full_query, cols = _sp_wrap_dedup_and_project(query, blocks)
    return GqlTranslation(
        query=full_query,
        dialect="spanner",
        params={},
        columns=cols,
        strategy="spanner_bounded_qpp",
        equivalence_class="bounded_approximation",
        bounded_max_hops=max_hops,
        caveats=(
            f"Spanner Omni 2026.r2.1-beta rejects unbounded +/* quantifiers; compiled to bounded {{1,{max_hops}}} WALK with pre-selector WHERE.",
        ),
        metadata={
            "chain_count": len(chains),
            "theory": query.theory,
            "is_star_free": False,
            "uses_registers": False,
            "uses_parameters": automaton.uses_parameters,
            "max_hops": max_hops,
        },
    )


def _compile_spanner_register_bounded(
    query: RempQuery,
    automaton: Automaton,
    *,
    max_hops: int,
    register_unroll_cap: int = 5,
) -> GqlTranslation:
    """Compile general register-carrying unbounded REMPs to bounded Spanner GQL unrolling.

    Spanner Omni lacks `WITH RECURSIVE`, `REDUCE`, and unbounded `+`/`*`; general
    register-carrying unbounded REMPs are unrolled cleanly up to `effective_cap`
    hops with full exact simultaneous-register propagation, tagged explicitly as
    `bounded_approximation`.
    """
    effective_cap = min(max_hops, register_unroll_cap)
    branches = unroll_bounded_branches(automaton, max_hops=effective_cap, min_hops=0)
    cols = [item.alias for item in query.return_items]
    if not branches:
        empty_proj = ", ".join(f"CAST(NULL AS STRING) AS {_sp_ident(c)}" for c in cols)
        return GqlTranslation(
            query=f"GRAPH remp_graph\nMATCH (n0:Node WHERE FALSE)\nRETURN {empty_proj}",
            dialect="spanner",
            params={},
            columns=cols,
            strategy="spanner_bounded_unroll",
            equivalence_class="bounded_approximation",
            bounded_max_hops=effective_cap,
            caveats=(
                f"Spanner Omni lacks recursion/REDUCE for arbitrary register-carrying loops; bounded unrolling up to {effective_cap} hops.",
            ),
            metadata={"branch_count": 0, "theory": query.theory, "max_hops": effective_cap},
        )

    blocks = [_compile_spanner_fixed_branch(query, br, idx) for idx, br in enumerate(branches)]
    full_query, cols = _sp_wrap_dedup_and_project(query, blocks)
    return GqlTranslation(
        query=full_query,
        dialect="spanner",
        params={},
        columns=cols,
        strategy="spanner_bounded_unroll",
        equivalence_class="bounded_approximation",
        bounded_max_hops=effective_cap,
        caveats=(
            f"Spanner Omni lacks recursion/REDUCE for arbitrary register-carrying loops; bounded unrolling up to {effective_cap} hops.",
        ),
        metadata={
            "branch_count": len(branches),
            "theory": query.theory,
            "is_star_free": False,
            "uses_registers": True,
            "uses_parameters": automaton.uses_parameters,
            "max_hops": effective_cap,
        },
    )


# ---------------------------------------------------------------------------
# Public Entry Point
# ---------------------------------------------------------------------------

def compile_spanner_gql(
    query: RempQuery | str,
    *,
    max_hops: int = 100,
    mdb_inverse_semantics: bool = True,
    register_unroll_cap: int = 5,
) -> GqlTranslation:
    """Compile any REMP query into Spanner Omni GQL (`2026.r2.1-beta`).

    Parameters
    ----------
    query:
        Parsed `RempQuery` AST or raw MQL REMP query text.
    max_hops:
        Upper bound for Spanner bounded quantified path patterns (`1..100`, default `100`).
    mdb_inverse_semantics:
        Match MillenniumDB's sequence-reversing `^(...)` semantics (default `True`).
    register_unroll_cap:
        Bounded unrolling cap for general register-carrying unbounded loops on Spanner.
    """
    if not isinstance(max_hops, int) or isinstance(max_hops, bool) or max_hops < 1 or max_hops > 100:
        raise ValueError("Spanner Omni max_hops must be an integer in 1..100")

    q = parse_remp(query) if isinstance(query, str) else query
    automaton = compile_automaton(q.pattern, mdb_inverse_semantics=mdb_inverse_semantics)
    plan = analyze_parameters(automaton, q.theory)

    if automaton.is_star_free:
        return _compile_spanner_star_free(q, automaton)
    if _can_use_flat_unbounded(automaton, plan):
        return _compile_spanner_flat_unbounded(q, automaton, plan, max_hops=max_hops)
    return _compile_spanner_register_bounded(q, automaton, max_hops=max_hops, register_unroll_cap=register_unroll_cap)


__all__ = [
    "compile_spanner_gql",
]
