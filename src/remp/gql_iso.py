"""Pure Standard ISO GQL (ISO/IEC 39075) Unbounded REMP Compiler.

Zero host SQL, zero Spanner-proprietary extensions (`ARRAY_FILTER`, `SAFE_OFFSET`,
etc.), and ZERO fixed hop cap (`bounded_max_hops = None`).

Implements all three tiers grounded in:
  - Tier 1 (`iso_gql_star_free`): Star-free REMPs via standard ISO GQL
    `MATCH REPEATABLE ELEMENTS WALK` with inline `WHERE`, `LET`, `FILTER`,
    symbolic register propagation, parameter elimination, and `UNION DISTINCT`.
  - Tier 2 (`iso_gql_theorem_c_flat_unbounded`): Flat localizable unbounded
    REMPs (`Translate/unbounded-remp-native-query-translation.md` §8.5,
    Theorem C) via genuine unbounded `+`/`*` quantifiers inside
    `MATCH REPEATABLE ELEMENTS p = ANY SHORTEST WALK (...)`, with all data
    predicates checked BEFORE the path selector, plus candidate parameter
    enumeration (`LET`) or horizontal path aggregations (`MAX`/`MIN`).
  - Tier 3 (`iso_gql_clock_carrier_unbounded`): General register-carrying
    unbounded REMPs (`Translate/unbounded-remp-pure-iso-gql.md` &
    `Translate/gql-native/{clock_frontend.py,clock_reach.py}`) via the
    spanning-tree + parallel-edge bit-word carrier and fixed-depth Horner
    reachability closure in pure read-only ISO GQL.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from functools import partial
import math
import re
from typing import Any, Callable, Literal, Mapping, Sequence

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
    unroll_star_free_branches,
)
from .parser import parse_remp
from .qe import BoundSpec, ParamPlan, ParamSpec, analyze_guard_list, analyze_parameters


GqlDialect = Literal["iso_gql", "spanner"]
GqlEquivalenceClass = Literal[
    "exact_unbounded_iso_gql",
    "exact_unbounded",
    "bounded_approximation",
]


@dataclass(frozen=True)
class GqlTranslation:
    """Compiled GQL query with explicit dialect, strategy, and equivalence metadata."""

    query: str
    dialect: GqlDialect
    params: dict[str, Any]
    columns: list[str]
    strategy: str
    equivalence_class: GqlEquivalenceClass
    bounded_max_hops: int | None
    caveats: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_agree_dict(self) -> dict[str, Any]:
        """Serialize to the `test/agree` generator stdout JSON protocol."""
        return {
            "query": self.query,
            "params": dict(self.params),
        }


# ---------------------------------------------------------------------------
# Pure ISO GQL Lexical & Expression Helpers
# ---------------------------------------------------------------------------

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ISO_RESERVED = frozenset({
    "ALL", "AND", "ANY", "AS", "ASC", "BY", "CALL", "CASE", "CAST", "CREATE",
    "DEFAULT", "DESC", "DISTINCT", "ELSE", "END", "EXISTS", "FALSE", "FILTER",
    "FOR", "FROM", "GRAPH", "GROUP", "HAVING", "IF", "IN", "IS", "LET",
    "LIMIT", "MATCH", "NEXT", "NOT", "NULL", "OF", "ON", "OPTIONAL", "OR",
    "ORDER", "PATH", "RETURN", "SELECT", "SET", "SHORTEST", "SIMPLE", "THEN",
    "TO", "TRAIL", "TRUE", "UNION", "VALUE", "WALK", "WHEN", "WHERE", "WITH",
})


def _iso_ident(name: str) -> str:
    if _IDENT_RE.fullmatch(name) and name.upper() not in _ISO_RESERVED:
        return name
    return "`" + name.replace("`", "``") + "`"


def _iso_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _qualify_attrs(expr: Expr, elem_var: str) -> Expr:
    """Tag `AttrRef(k)` as `AttrRef(f'{elem_var}.{k}')` for slot-safe QE."""
    if isinstance(expr, AttrRef):
        if "." in expr.name:
            return expr
        return AttrRef(f"{elem_var}.{expr.name}")
    if isinstance(expr, UnaryOp):
        return UnaryOp(expr.op, _qualify_attrs(expr.operand, elem_var))
    if isinstance(expr, BinOp):
        return BinOp(expr.op, _qualify_attrs(expr.left, elem_var), _qualify_attrs(expr.right, elem_var))
    if isinstance(expr, IntCeilDiv):
        return IntCeilDiv(_qualify_attrs(expr.num, elem_var), _qualify_attrs(expr.den, elem_var))
    if isinstance(expr, IntFloorDiv):
        return IntFloorDiv(_qualify_attrs(expr.num, elem_var), _qualify_attrs(expr.den, elem_var))
    if isinstance(expr, Cmp):
        return Cmp(expr.op, _qualify_attrs(expr.left, elem_var), _qualify_attrs(expr.right, elem_var))
    if isinstance(expr, LogicOp):
        return LogicOp(expr.op, tuple(_qualify_attrs(o, elem_var) for o in expr.operands))
    return expr


def _iso_expr(
    expr: Expr,
    *,
    default_elem: str | None = None,
    param_map: Mapping[str, str] | None = None,
    reg_map: Mapping[str, str] | None = None,
) -> str:
    """Render an expression AST into pure standard ISO/IEC 39075 GQL syntax."""
    if isinstance(expr, BoolLit):
        return "TRUE" if expr.value else "FALSE"
    if isinstance(expr, IntLit):
        return str(expr.value)
    if isinstance(expr, FloatLit):
        return repr(float(expr.value))
    if isinstance(expr, StrLit):
        return _iso_str(expr.value)
    if isinstance(expr, AttrRef):
        if "." in expr.name:
            elem, attr = expr.name.split(".", 1)
            return f"{elem}.{_iso_ident(attr)}"
        if default_elem is None:
            return _iso_ident(expr.name)
        return f"{default_elem}.{_iso_ident(expr.name)}"
    if isinstance(expr, ParamRef):
        if param_map and expr.name in param_map:
            return param_map[expr.name]
        return f"p_{_iso_ident(expr.name)}"
    if isinstance(expr, RegRef):
        if reg_map and expr.name in reg_map:
            return reg_map[expr.name]
        return f"r_{_iso_ident(expr.name)}"
    if isinstance(expr, UnaryOp):
        inner = _iso_expr(expr.operand, default_elem=default_elem, param_map=param_map, reg_map=reg_map)
        if expr.op == "not":
            return f"(NOT ({inner}))"
        return f"({expr.op}({inner}))"
    if isinstance(expr, BinOp):
        l = _iso_expr(expr.left, default_elem=default_elem, param_map=param_map, reg_map=reg_map)
        r = _iso_expr(expr.right, default_elem=default_elem, param_map=param_map, reg_map=reg_map)
        if expr.op == "%":
            return f"MOD({l}, {r})"
        return f"({l} {expr.op} {r})"
    if isinstance(expr, IntFloorDiv):
        n = _iso_expr(expr.num, default_elem=default_elem, param_map=param_map, reg_map=reg_map)
        d = _iso_expr(expr.den, default_elem=default_elem, param_map=param_map, reg_map=reg_map)
        return (
            f"(CASE WHEN ({d}) = 0 THEN NULL "
            f"ELSE ((({n}) - MOD(({n}), ({d}))) / ({d})) - (CASE WHEN MOD(({n}), ({d})) < 0 THEN 1 ELSE 0 END) END)"
        )
    if isinstance(expr, IntCeilDiv):
        n = _iso_expr(expr.num, default_elem=default_elem, param_map=param_map, reg_map=reg_map)
        d = _iso_expr(expr.den, default_elem=default_elem, param_map=param_map, reg_map=reg_map)
        return (
            f"(CASE WHEN ({d}) = 0 THEN NULL "
            f"ELSE ((({n}) - MOD(({n}), ({d}))) / ({d})) + (CASE WHEN MOD(({n}), ({d})) > 0 THEN 1 ELSE 0 END) END)"
        )
    if isinstance(expr, Cmp):
        l = _iso_expr(expr.left, default_elem=default_elem, param_map=param_map, reg_map=reg_map)
        r = _iso_expr(expr.right, default_elem=default_elem, param_map=param_map, reg_map=reg_map)
        op = {"==": "=", "!=": "<>"}.get(expr.op, expr.op)
        return f"({l} {op} {r})"
    if isinstance(expr, LogicOp):
        sep = " AND " if expr.op == "and" else " OR "
        parts = [
            _iso_expr(o, default_elem=default_elem, param_map=param_map, reg_map=reg_map)
            for o in expr.operands
        ]
        return "(" + sep.join(parts) + ")"
    raise TypeError(f"Unsupported expression node: {type(expr).__name__}")


def _iso_max_of(items: Sequence[str]) -> str:
    """Pure ISO GQL scalar maximum using portable `CASE WHEN`."""
    assert items
    acc = items[0]
    for item in items[1:]:
        acc = f"(CASE WHEN ({acc}) >= ({item}) THEN ({acc}) ELSE ({item}) END)"
    return acc


def _iso_min_of(items: Sequence[str]) -> str:
    """Pure ISO GQL scalar minimum using portable `CASE WHEN`."""
    assert items
    acc = items[0]
    for item in items[1:]:
        acc = f"(CASE WHEN ({acc}) <= ({item}) THEN ({acc}) ELSE ({item}) END)"
    return acc


def _iso_real_step_up(val_expr: str) -> str:
    step = f"(CASE WHEN (ABS({val_expr}) * 1e-12) > 1.0 THEN (ABS({val_expr}) * 1e-12) ELSE 1.0 END)"
    return f"(({val_expr}) + {step})"


def _iso_real_step_down(val_expr: str) -> str:
    step = f"(CASE WHEN (ABS({val_expr}) * 1e-12) > 1.0 THEN (ABS({val_expr}) * 1e-12) ELSE 1.0 END)"
    return f"(({val_expr}) - {step})"


def _iso_bound_expr(
    b: BoundSpec,
    *,
    is_lower: bool,
    theory: Literal["INT", "REAL"],
    param_map: Mapping[str, str],
) -> str:
    base = _iso_expr(b.expr, param_map=param_map)
    if not b.strict:
        return base
    if theory == "INT":
        return f"(({base}) + 1)" if is_lower else f"(({base}) - 1)"
    return base


def _iso_param_feasibility_and_witness(
    plan: ParamPlan,
    theory: Literal["INT", "REAL"],
) -> tuple[list[str], dict[str, str], list[str]]:
    """Generate pure ISO GQL parameter feasibility filters and `LET` witness bindings."""
    filters: list[str] = []
    param_map: dict[str, str] = {}
    let_lines: list[str] = []

    for pname in plan.elimination_order:
        spec = plan.params[pname]
        var = f"p_{_iso_ident(pname)}"
        if spec.kind == "equality" and spec.equality_expr is not None:
            eq_sql = _iso_expr(spec.equality_expr, param_map=param_map)
            let_lines.append(f"LET {var} = {eq_sql}")
            param_map[pname] = var
            for extra_eq in spec.extra_equalities:
                filters.append(f"({var} = {_iso_expr(extra_eq, param_map=param_map)})")
            for lb in spec.lower_bounds:
                op = ">" if lb.strict else ">="
                filters.append(f"({var} {op} {_iso_expr(lb.expr, param_map=param_map)})")
            for ub in spec.upper_bounds:
                op = "<" if ub.strict else "<="
                filters.append(f"({var} {op} {_iso_expr(ub.expr, param_map=param_map)})")
            for neq in spec.neq_bounds:
                filters.append(f"({var} <> {_iso_expr(neq, param_map=param_map)})")
            continue

        if spec.kind in ("coupled_linear", "nonlinear") or spec.witness_rule == "solver_required":
            raise NotImplementedError(
                f"Parameter ?{pname} (kind={spec.kind!r}) requires multi-variable or nonlinear QE "
                "not supported inline in pure ISO GQL star-free branch elimination."
            )

        lbs = spec.lower_bounds
        ubs = spec.upper_bounds
        neq_sqls = [_iso_expr(neq, param_map=param_map) for neq in spec.neq_bounds]

        # Pairwise lower <= upper feasibility
        for lb in lbs:
            l_sql = _iso_expr(lb.expr, param_map=param_map)
            for ub in ubs:
                u_sql = _iso_expr(ub.expr, param_map=param_map)
                if theory == "INT":
                    eff_l = f"(({l_sql}) + 1)" if lb.strict else l_sql
                    eff_u = f"(({u_sql}) - 1)" if ub.strict else u_sql
                    filters.append(f"({eff_l} <= {eff_u})")
                else:
                    op = "<" if (lb.strict or ub.strict) else "<="
                    filters.append(f"({l_sql} {op} {u_sql})")

        if lbs and not ubs:
            if theory == "INT":
                eff_ls = [_iso_bound_expr(b, is_lower=True, theory="INT", param_map=param_map) for b in lbs]
                base_w = _iso_max_of(eff_ls)
                if neq_sqls:
                    hit_cond = " OR ".join(f"(({base_w}) = ({nv}))" for nv in neq_sqls)
                    jump_w = f"(({_iso_max_of([base_w, *neq_sqls])}) + 1)"
                    w_expr = f"(CASE WHEN ({hit_cond}) THEN {jump_w} ELSE ({base_w}) END)"
                else:
                    w_expr = base_w
            else:
                non_strict = [_iso_expr(b.expr, param_map=param_map) for b in lbs if not b.strict]
                strict_ls = [_iso_expr(b.expr, param_map=param_map) for b in lbs if b.strict]
                if non_strict and not strict_ls:
                    base_w = _iso_max_of(non_strict)
                elif strict_ls and not non_strict:
                    base_w = _iso_real_step_up(_iso_max_of(strict_ls))
                else:
                    ns_max = _iso_max_of(non_strict)
                    st_max = _iso_max_of(strict_ls)
                    base_w = f"(CASE WHEN ({ns_max}) > ({st_max}) THEN ({ns_max}) ELSE {_iso_real_step_up(st_max)} END)"
                if neq_sqls:
                    hit_cond = " OR ".join(f"(({base_w}) = ({nv}))" for nv in neq_sqls)
                    jump_w = _iso_real_step_up(_iso_max_of([base_w, *neq_sqls]))
                    w_expr = f"(CASE WHEN ({hit_cond}) THEN {jump_w} ELSE ({base_w}) END)"
                else:
                    w_expr = base_w
            let_lines.append(f"LET {var} = {w_expr}")
        elif ubs and not lbs:
            if theory == "INT":
                eff_us = [_iso_bound_expr(b, is_lower=False, theory="INT", param_map=param_map) for b in ubs]
                base_w = _iso_min_of(eff_us)
                if neq_sqls:
                    hit_cond = " OR ".join(f"(({base_w}) = ({nv}))" for nv in neq_sqls)
                    jump_w = f"(({_iso_min_of([base_w, *neq_sqls])}) - 1)"
                    w_expr = f"(CASE WHEN ({hit_cond}) THEN {jump_w} ELSE ({base_w}) END)"
                else:
                    w_expr = base_w
            else:
                non_strict = [_iso_expr(b.expr, param_map=param_map) for b in ubs if not b.strict]
                strict_us = [_iso_expr(b.expr, param_map=param_map) for b in ubs if b.strict]
                if non_strict and not strict_us:
                    base_w = _iso_min_of(non_strict)
                elif strict_us and not non_strict:
                    base_w = _iso_real_step_down(_iso_min_of(strict_us))
                else:
                    ns_min = _iso_min_of(non_strict)
                    st_min = _iso_min_of(strict_us)
                    base_w = f"(CASE WHEN ({ns_min}) < ({st_min}) THEN ({ns_min}) ELSE {_iso_real_step_down(st_min)} END)"
                if neq_sqls:
                    hit_cond = " OR ".join(f"(({base_w}) = ({nv}))" for nv in neq_sqls)
                    jump_w = _iso_real_step_down(_iso_min_of([base_w, *neq_sqls]))
                    w_expr = f"(CASE WHEN ({hit_cond}) THEN {jump_w} ELSE ({base_w}) END)"
                else:
                    w_expr = base_w
            let_lines.append(f"LET {var} = {w_expr}")
        elif lbs and ubs:
            if theory == "INT":
                eff_ls = [_iso_bound_expr(b, is_lower=True, theory="INT", param_map=param_map) for b in lbs]
                eff_us = [_iso_bound_expr(b, is_lower=False, theory="INT", param_map=param_map) for b in ubs]
                max_l = _iso_max_of(eff_ls)
                min_u = _iso_min_of(eff_us)
                if neq_sqls:
                    # By pigeonhole over `len(neq_sqls)` exclusions, any nonempty integer
                    # interval [max_l, min_u] \ neq_sqls contains `max_l + k` for some 0 <= k <= m.
                    when_clauses: list[str] = []
                    for k in range(len(neq_sqls) + 1):
                        cand = max_l if k == 0 else f"(({max_l}) + {k})"
                        checks = [f"(({cand}) <= ({min_u}))"] + [
                            f"(({cand}) <> ({nv}))" for nv in neq_sqls
                        ]
                        when_clauses.append(f"WHEN {' AND '.join(checks)} THEN {cand}")
                    let_lines.append(f"LET {var} = (CASE {' '.join(when_clauses)} ELSE NULL END)")
                    filters.append(f"({var} IS NOT NULL)")
                else:
                    let_lines.append(f"LET {var} = {max_l}")
            else:
                has_strict_lb = any(b.strict for b in lbs)
                all_ls = [_iso_expr(b.expr, param_map=param_map) for b in lbs]
                all_us = [_iso_expr(b.expr, param_map=param_map) for b in ubs]
                max_l = _iso_max_of(all_ls)
                min_u = _iso_min_of(all_us)
                if neq_sqls:
                    # Cap each excluded value > max_l so `(max_l + u_first) / 2.0` lies
                    # strictly inside `(max_l, min_u) \ neq_sqls` whenever `max_l < min_u`.
                    caps = [min_u] + [
                        f"(CASE WHEN ({nv}) > ({max_l}) THEN ({nv}) ELSE ({min_u}) END)"
                        for nv in neq_sqls
                    ]
                    u_first = _iso_min_of(caps)
                    mid_safe = f"((({max_l}) + ({u_first})) / 2.0)"
                    if not has_strict_lb:
                        no_hit_l = " AND ".join(f"(({max_l}) <> ({nv}))" for nv in neq_sqls)
                        w_expr = (
                            f"(CASE WHEN ({no_hit_l}) THEN ({max_l}) "
                            f"WHEN ({max_l}) < ({min_u}) THEN {mid_safe} ELSE NULL END)"
                        )
                    else:
                        w_expr = f"(CASE WHEN ({max_l}) < ({min_u}) THEN {mid_safe} ELSE NULL END)"
                    let_lines.append(f"LET {var} = {w_expr}")
                    filters.append(f"({var} IS NOT NULL)")
                elif not has_strict_lb:
                    let_lines.append(f"LET {var} = {max_l}")
                else:
                    let_lines.append(f"LET {var} = ((({max_l}) + ({min_u})) / 2.0)")
        else:
            if neq_sqls:
                zero = "0" if theory == "INT" else "0.0"
                hit_cond = " OR ".join(f"({zero} = ({nv}))" for nv in neq_sqls)
                if theory == "INT":
                    jump_w = f"(({_iso_max_of([zero, *neq_sqls])}) + 1)"
                else:
                    jump_w = _iso_real_step_up(_iso_max_of([zero, *neq_sqls]))
                let_lines.append(f"LET {var} = (CASE WHEN ({hit_cond}) THEN {jump_w} ELSE {zero} END)")
            else:
                let_lines.append(f"LET {var} = 0")
        if theory == "REAL":
            for lb in lbs:
                if lb.strict:
                    l_sql = _iso_expr(lb.expr, param_map=param_map)
                    filters.append(f"({var} > ({l_sql}))")
            for ub in ubs:
                if ub.strict:
                    u_sql = _iso_expr(ub.expr, param_map=param_map)
                    filters.append(f"({var} < ({u_sql}))")
            for nv in neq_sqls:
                filters.append(f"({var} <> ({nv}))")
        param_map[pname] = var

    for res in plan.residual_constraints:
        if isinstance(res, BoolLit) and res.value:
            continue
        filters.append(_iso_expr(res, param_map=param_map))

    return filters, param_map, let_lines


def _iso_outer_where_expr(
    query: RempQuery,
    *,
    start_var: str,
    end_var: str,
    param_map: Mapping[str, str],
    id_prop: str = "id",
) -> str | None:
    if query.outer_where is None:
        return None
    id_col = _iso_ident(id_prop)
    env = dict(param_map)
    if query.start.kind == "var":
        env[query.start.name] = f"{start_var}.{id_col}"
    if query.end.kind == "var":
        env[query.end.name] = f"{end_var}.{id_col}"
    return _iso_expr(query.outer_where, param_map=env)


def _iso_return_clause(
    query: RempQuery,
    *,
    start_var: str,
    end_var: str,
    path_var: str | None,
    param_map: Mapping[str, str],
    distinct: bool = False,
    id_prop: str = "id",
) -> tuple[str, list[str]]:
    """Build standard ISO GQL `RETURN` clause and column list."""
    id_col = _iso_ident(id_prop)
    cols: list[str] = []
    exprs: list[str] = []
    for item in query.return_items:
        cols.append(item.alias)
        alias = _iso_ident(item.alias)
        if item.is_literal:
            exprs.append(f"{item.var_name} AS {alias}")
        elif query.start.kind == "var" and item.var_name == query.start.name:
            exprs.append(f"{start_var}.{id_col} AS {alias}")
        elif query.end.kind == "var" and item.var_name == query.end.name:
            exprs.append(f"{end_var}.{id_col} AS {alias}")
        elif query.path_var is not None and item.var_name == query.path_var:
            assert path_var is not None
            exprs.append(f"{path_var} AS {alias}")
        elif item.var_name in param_map:
            exprs.append(f"{param_map[item.var_name]} AS {alias}")
        else:
            exprs.append(f"p_{_iso_ident(item.var_name)} AS {alias}")
    kw = "RETURN DISTINCT " if distinct else "RETURN "
    return kw + ", ".join(exprs), cols


# ---------------------------------------------------------------------------
# Tier 1: Pure ISO GQL Star-Free Compiler
# ---------------------------------------------------------------------------

def _compile_iso_star_free_branch(
    query: RempQuery,
    branch: UnrolledBranch,
    *,
    id_prop: str = "id",
) -> tuple[str, list[str]]:
    """Compile one accepting star-free branch into a pure ISO GQL linear query."""
    id_col = _iso_ident(id_prop)
    node_vars = [f"n{i}" for i in range(branch.num_hops + 1)]
    edge_vars = [f"e{i}" for i in range(1, branch.num_hops + 1)]

    # Build pattern string: `(n0:L0)-[e1:E1]->(n1:L1)...`
    def _node_pat(var: str, label: str) -> str:
        lbl = f":{_iso_ident(label)}" if label else ""
        return f"({var}{lbl})"

    parts = [_node_pat(node_vars[0], branch.start_node.label)]
    for idx, step in enumerate(branch.steps, 1):
        ev = edge_vars[idx - 1]
        nv = node_vars[idx]
        elbl = f":{_iso_ident(step.edge.label)}" if step.edge.label else ""
        if step.edge.direction == "out":
            parts.append(f"-[{ev}{elbl}]->{_node_pat(nv, step.node.label)}")
        else:
            parts.append(f"<-[{ev}{elbl}]-{_node_pat(nv, step.node.label)}")
    pat_str = "".join(parts)

    # Endpoint predicates
    filters: list[str] = []
    if query.start.kind == "const":
        filters.append(f"{node_vars[0]}.{id_col} = {_iso_str(query.start.name)}")
    if query.end.kind == "const":
        filters.append(f"{node_vars[-1]}.{id_col} = {_iso_str(query.end.name)}")
    if query.is_same_var_endpoints and branch.num_hops > 0:
        filters.append(f"ELEMENT_ID({node_vars[0]}) = ELEMENT_ID({node_vars[-1]})")

    # Symbolic register propagation + explicit definedness BEFORE simplification
    reg_env: dict[str, Expr] = {}
    branch_guards: list[tuple[int, Expr]] = []
    unsat = False

    def _process_transition(trans: NodeTransition | EdgeTransition, elem_var: str) -> None:
        nonlocal reg_env, unsat
        for prop in sorted(trans.required_properties):
            filters.append(f"{elem_var}.{_iso_ident(prop)} IS NOT NULL")
        # Evaluate simultaneous updates from old snapshot `reg_env`
        next_regs = dict(reg_env)
        for upd in trans.updates:
            for r in collect_regs(upd.expr):
                if r not in reg_env:
                    unsat = True
                    return
            q_rhs = _qualify_attrs(upd.expr, elem_var)
            next_regs[upd.reg] = substitute_expr(q_rhs, regs=reg_env)
        reg_env = next_regs
        # Post-update guard
        for r in collect_regs(trans.guard):
            if r not in reg_env:
                unsat = True
                return
        q_guard = _qualify_attrs(trans.guard, elem_var)
        inst_guard = substitute_expr(q_guard, regs=reg_env)
        if not (isinstance(inst_guard, BoolLit) and inst_guard.value):
            branch_guards.append((0, inst_guard))

    _process_transition(branch.start_node, node_vars[0])
    for idx, step in enumerate(branch.steps, 1):
        if unsat:
            break
        _process_transition(step.edge, edge_vars[idx - 1])
        if unsat:
            break
        _process_transition(step.node, node_vars[idx])

    if unsat:
        filters.append("FALSE")
        param_map: dict[str, str] = {p: "0" for p in sorted(query.params)}
        let_lines: list[str] = []
    else:
        plan = analyze_guard_list(branch_guards, query.theory)
        param_filters, param_map, let_lines = _iso_param_feasibility_and_witness(plan, query.theory)
        filters.extend(param_filters)

    ow_expr = _iso_outer_where_expr(
        query, start_var=node_vars[0], end_var=node_vars[-1], param_map=param_map, id_prop=id_prop
    )
    if ow_expr is not None:
        filters.append(ow_expr)

    pvar = "p" if query.path_var is not None else None
    match_prefix = f"MATCH REPEATABLE ELEMENTS {pvar} = WALK " if pvar else "MATCH REPEATABLE ELEMENTS WALK "
    lines = [match_prefix + pat_str]
    if let_lines:
        lines.extend(let_lines)
    if filters:
        lines.append("FILTER " + " AND ".join(dict.fromkeys(filters)))
    ret_line, cols = _iso_return_clause(
        query,
        start_var=node_vars[0],
        end_var=node_vars[-1],
        path_var=pvar,
        param_map=param_map,
        distinct=False,
        id_prop=id_prop,
    )
    lines.append(ret_line)
    return "\n".join(lines), cols


def _compile_iso_star_free(
    query: RempQuery,
    automaton: Automaton,
    *,
    id_prop: str = "id",
) -> GqlTranslation:
    branches = unroll_star_free_branches(automaton)
    if not branches:
        cols = [item.alias for item in query.return_items]
        empty_ret = ", ".join(f"NULL AS {_iso_ident(c)}" for c in cols)
        q_text = f"MATCH (n0)\nFILTER FALSE\nRETURN {empty_ret}"
        return GqlTranslation(
            query=q_text,
            dialect="iso_gql",
            params={},
            columns=cols,
            strategy="iso_gql_star_free",
            equivalence_class="exact_unbounded_iso_gql",
            bounded_max_hops=None,
            metadata={"tier": 1, "branch_count": 0, "theory": query.theory},
        )

    branch_queries: list[str] = []
    cols: list[str] = []
    for br in branches:
        bq, cols = _compile_iso_star_free_branch(query, br, id_prop=id_prop)
        branch_queries.append(bq)

    full_query = "\nUNION DISTINCT\n".join(branch_queries)
    if query.limit is not None:
        full_query += f"\nLIMIT {query.limit}"

    return GqlTranslation(
        query=full_query,
        dialect="iso_gql",
        params={},
        columns=cols,
        strategy="iso_gql_star_free",
        equivalence_class="exact_unbounded_iso_gql",
        bounded_max_hops=None,
        caveats=(),
        metadata={
            "tier": 1,
            "branch_count": len(branches),
            "theory": query.theory,
            "is_star_free": True,
            "uses_registers": automaton.uses_registers,
            "uses_parameters": automaton.uses_parameters,
        },
    )


# ---------------------------------------------------------------------------
# Tier 2: Pure ISO GQL Flat Localizable Unbounded Compiler (Theorem C)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _FlatSegment:
    """One segment of a flat accepting path decomposition: fixed step or Kleene loop."""

    kind: Literal["step", "loop"]
    steps: tuple[StepTransition, ...]
    min_reps: int = 1


def _compute_edge_state_sccs(automaton: Automaton) -> list[list[int]]:
    """Compute Tarjan SCCs over `automaton.edge_states` induced by `step_transitions`."""
    states = sorted(automaton.edge_states)
    steps_by_src: dict[int, list[StepTransition]] = {s: [] for s in states}
    for st in automaton.step_transitions:
        steps_by_src.setdefault(st.src, []).append(st)

    index_counter = [0]
    stack: list[int] = []
    on_stack: set[int] = set()
    indices: dict[int, int] = {}
    lowlink: dict[int, int] = {}
    sccs: list[list[int]] = []

    def strongconnect(v: int) -> None:
        indices[v] = index_counter[0]
        lowlink[v] = index_counter[0]
        index_counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for st in steps_by_src.get(v, ()):
            w = st.dst
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[int] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(comp)

    for s in states:
        if s not in indices:
            strongconnect(s)
    return sccs


def _has_only_singleton_cyclic_sccs(automaton: Automaton) -> bool:
    """Return True iff every cyclic SCC in `automaton.edge_states` has size 1.

    Multi-state cyclic SCCs (e.g. `((:a)/(p)/(:b)/(p))+`) require multi-hop
    cycle tracking and must NOT be flattened into a 1-hop loop disjunction.
    """
    return all(len(comp) <= 1 for comp in _compute_edge_state_sccs(automaton))


def _can_use_flat_unbounded(automaton: Automaton, plan: ParamPlan) -> bool:
    """Return True iff an unbounded automaton can be compiled soundly by flat QPP."""
    if not automaton.is_flat_localizable:
        return False
    if not _has_only_singleton_cyclic_sccs(automaton):
        return False
    if not plan.eliminated_without_solver:
        return False
    for spec in plan.params.values():
        if spec.kind == "equality" and spec.equality_expr is not None:
            # Non-start attribute-dependent equality cannot be hoisted to start `LET`
            if not spec.equality_on_start and collect_attrs(spec.equality_expr):
                return False
        if spec.neq_bounds:
            # Non-equality disequalities inside unbounded loops need general closure/unroll
            if spec.kind != "equality":
                return False
    return True


def _decompose_flat_automaton(automaton: Automaton) -> list[tuple[NodeTransition, tuple[_FlatSegment, ...]]]:
    """Decompose an automaton with flat size-1 self-loop SCCs into accepting chains.

    Requires `_has_only_singleton_cyclic_sccs(automaton)` so no multi-state cycle
    is ever over-approximated as a 1-hop disjunction.
    """
    sccs = _compute_edge_state_sccs(automaton)
    if any(len(comp) > 1 for comp in sccs):
        raise ValueError("Cannot flat-decompose an automaton with a multi-state cyclic SCC")

    scc_of: dict[int, int] = {}
    for cid, comp in enumerate(sccs):
        for s in comp:
            scc_of[s] = cid

    # Classify each SCC: cyclic if >1 state or has a self-loop
    scc_internal_steps: dict[int, list[StepTransition]] = {cid: [] for cid in range(len(sccs))}
    scc_exit_steps: dict[int, list[StepTransition]] = {cid: [] for cid in range(len(sccs))}
    for st in automaton.step_transitions:
        cs, cd = scc_of[st.src], scc_of[st.dst]
        if cs == cd:
            scc_internal_steps[cs].append(st)
        else:
            scc_exit_steps[cs].append(st)

    results: list[tuple[NodeTransition, tuple[_FlatSegment, ...]]] = []

    def dfs_scc(start_nt: NodeTransition, cur_state: int, acc: list[_FlatSegment]) -> None:
        cid = scc_of[cur_state]
        internal = scc_internal_steps[cid]
        is_cyclic = bool(internal)

        # Option A: zero-or-more iterations of this cyclic SCC if staying in cur_state
        if is_cyclic:
            # Deduplicate semantically identical step transitions (same label/dir/guard/updates)
            unique_loop_steps = _dedup_steps(internal)
            loop_seg = _FlatSegment(kind="loop", steps=tuple(unique_loop_steps), min_reps=0)
            # Check if we can collapse a preceding identical single step into `min_reps=1` (`+`)!
            if (
                acc
                and acc[-1].kind == "step"
                and len(acc[-1].steps) == 1
                and _step_signature(acc[-1].steps[0]) in {_step_signature(ls) for ls in unique_loop_steps}
                and len(unique_loop_steps) == 1
            ):
                acc_with_loop = acc[:-1] + [_FlatSegment(kind="loop", steps=tuple(unique_loop_steps), min_reps=1)]
            else:
                acc_with_loop = acc + [loop_seg]
        else:
            acc_with_loop = list(acc)

        if cur_state in automaton.accept_states:
            results.append((start_nt, tuple(acc_with_loop)))

        # Traverse exit transitions to other SCCs (DAG, guaranteed terminating!)
        for exit_st in scc_exit_steps[cid]:
            if exit_st.src == cur_state or is_cyclic:
                dfs_scc(start_nt, exit_st.dst, acc_with_loop + [_FlatSegment(kind="step", steps=(exit_st,), min_reps=1)])

    for snt in automaton.start_transitions:
        dfs_scc(snt, snt.dst, [])

    # Deduplicate identical segment chains (e.g. from redundant Thompson paths like 3->7 vs 3->6->7)
    deduped: list[tuple[NodeTransition, tuple[_FlatSegment, ...]]] = []
    seen_keys: set[Any] = set()
    for snt, segs in results:
        # Prefer loop-bearing chain over subsumed non-loop prefix if same skeleton
        key = (
            snt.label,
            snt.guard,
            tuple((sg.kind, sg.min_reps, tuple(_step_signature(st) for st in sg.steps)) for sg in segs),
        )
        if key not in seen_keys:
            seen_keys.add(key)
            deduped.append((snt, segs))

    # Fixed-point algebraic collapsing of sibling chains over multi-step loops:
    #   Rule 1 (S . S* = S+): if every x in S has `[prefix, step(x), loop*(S), suffix]`,
    #                         add `[prefix, loop+(S), suffix]`.
    #   Rule 2 (S . S+ U S = S+): if every x in S has both `[prefix, step(x), loop+(S), suffix]`
    #                             and `[prefix, step(x), suffix]`, add `[prefix, loop+(S), suffix]`.
    merged_candidates = list(deduped)
    seen_merged: set[Any] = set(seen_keys)
    changed = True
    while changed:
        changed = False
        # Index chains by (snt.label, snt.guard, chain_seg_sigs)
        chain_sig_set: set[Any] = set()
        for snt, segs in merged_candidates:
            chain_sig_set.add((snt.label, snt.guard, tuple(_seg_signature(sg) for sg in segs)))

        new_additions: list[tuple[NodeTransition, tuple[_FlatSegment, ...]]] = []
        for snt, segs in merged_candidates:
            for k in range(len(segs) - 1):
                a, b = segs[k], segs[k + 1]
                if a.kind == "step" and b.kind == "loop" and len(a.steps) == 1:
                    loop_sigs = {_step_signature(st) for st in b.steps}
                    if _step_signature(a.steps[0]) not in loop_sigs:
                        continue
                    prefix_sigs = tuple(_seg_signature(sg) for sg in segs[:k])
                    suffix_sigs = tuple(_seg_signature(sg) for sg in segs[k + 2:])
                    b_sig = _seg_signature(b)

                    # Check that EVERY step signature x in S has `[prefix, step(x), b, suffix]`
                    all_with_loop = all(
                        (snt.label, snt.guard, prefix_sigs + (("step", 1, (x_sig,)), b_sig) + suffix_sigs)
                        in chain_sig_set
                        for x_sig in loop_sigs
                    )
                    if not all_with_loop:
                        continue

                    if b.min_reps == 0:
                        # Rule 1: S . S* = S+
                        upgraded = _FlatSegment(kind="loop", steps=b.steps, min_reps=1)
                        collapsed = segs[:k] + (upgraded,) + segs[k + 2:]
                    elif b.min_reps == 1:
                        # Rule 2: S . S+ U S = S+ (requires every x in S to also have `[prefix, step(x), suffix]`)
                        all_one_copy = all(
                            (snt.label, snt.guard, prefix_sigs + (("step", 1, (x_sig,)),) + suffix_sigs)
                            in chain_sig_set
                            for x_sig in loop_sigs
                        )
                        if not all_one_copy:
                            continue
                        collapsed = segs[:k] + (b,) + segs[k + 2:]
                    else:
                        continue

                    ckey = (snt.label, snt.guard, tuple(_seg_signature(sg) for sg in collapsed))
                    if ckey not in seen_merged:
                        seen_merged.add(ckey)
                        new_additions.append((snt, collapsed))

        if new_additions:
            merged_candidates = new_additions + merged_candidates
            changed = True

    # Prune chains strictly subsumed by another chain
    final: list[tuple[NodeTransition, tuple[_FlatSegment, ...]]] = []
    seen_final: set[Any] = set()
    for i, (snt, segs) in enumerate(merged_candidates):
        subsumed = False
        for j, (snt2, segs2) in enumerate(merged_candidates):
            if i == j or snt.label != snt2.label or snt.guard != snt2.guard:
                continue
            if _chain_subsumed_by(segs, segs2):
                subsumed = True
                break
        if not subsumed:
            fkey = (snt.label, snt.guard, tuple(_seg_signature(sg) for sg in segs))
            if fkey not in seen_final:
                seen_final.add(fkey)
                final.append((snt, segs))
    return final


def _seg_signature(sg: _FlatSegment) -> tuple[Any, ...]:
    return (sg.kind, sg.min_reps, tuple(_step_signature(st) for st in sg.steps))


def _step_signature(st: StepTransition) -> tuple[Any, ...]:
    return (
        st.edge.label,
        st.edge.direction,
        st.edge.guard,
        st.edge.updates,
        st.node.label,
        st.node.guard,
        st.node.updates,
    )


def _dedup_steps(steps: Sequence[StepTransition]) -> list[StepTransition]:
    out: list[StepTransition] = []
    seen: set[tuple[Any, ...]] = set()
    for st in steps:
        sig = _step_signature(st)
        if sig not in seen:
            seen.add(sig)
            out.append(st)
    return out


def _chain_subsumed_by(
    shorter: tuple[_FlatSegment, ...],
    general: tuple[_FlatSegment, ...],
) -> bool:
    """Return True if every path matched by `shorter` is already matched by `general`."""
    # Also handle `[..., step(X), loop+(X), ...]` subsumed by `[..., loop+(X), ...]`
    if len(shorter) == len(general) + 1:
        for k in range(len(general)):
            if (
                general[k].kind == "loop"
                and general[k].min_reps <= 1
                and shorter[k].kind == "step"
                and shorter[k + 1].kind == "loop"
                and {_step_signature(st) for st in shorter[k].steps}.issubset(
                    {_step_signature(st) for st in general[k].steps}
                )
                and {_step_signature(st) for st in shorter[k + 1].steps}.issubset(
                    {_step_signature(st) for st in general[k].steps}
                )
                and tuple(_seg_signature(sg) for sg in shorter[:k]) == tuple(_seg_signature(sg) for sg in general[:k])
                and tuple(_seg_signature(sg) for sg in shorter[k + 2:]) == tuple(_seg_signature(sg) for sg in general[k + 1:])
            ):
                return True
        return False
    if len(shorter) != len(general):
        return False
    has_strict_upgrade = False
    for a, b in zip(shorter, general):
        sig_a = {_step_signature(st) for st in a.steps}
        sig_b = {_step_signature(st) for st in b.steps}
        if a.kind == "step" and b.kind == "step":
            if sig_a != sig_b:
                return False
        elif a.kind == "step" and b.kind == "loop":
            if not sig_a.issubset(sig_b):
                return False
            has_strict_upgrade = True
        elif a.kind == "loop" and b.kind == "loop":
            if not sig_a.issubset(sig_b) or b.min_reps > a.min_reps:
                return False
            if b.min_reps < a.min_reps or len(sig_b) > len(sig_a):
                has_strict_upgrade = True
        else:
            return False
    return has_strict_upgrade


def _compile_iso_theorem_c(
    query: RempQuery,
    automaton: Automaton,
    plan: ParamPlan,
    *,
    id_prop: str = "id",
) -> GqlTranslation:
    """Compile a flat localizable unbounded REMP into pure ISO GQL (Theorem C, zero hop cap)."""
    id_col = _iso_ident(id_prop)
    chains = _decompose_flat_automaton(automaton)
    branch_queries: list[str] = []
    cols: list[str] = []

    # Check if any parameter needs candidate anchor enumeration (interval with both lower & upper bounds)
    interval_params = [
        p for p, spec in plan.params.items()
        if spec.kind == "interval" and spec.lower_bounds and spec.upper_bounds
    ]
    start_eq_params = {
        p: spec for p, spec in plan.params.items()
        if spec.kind == "equality" and spec.equality_expr is not None
    }

    for chain_idx, (start_nt, segs) in enumerate(chains):
        if (
            not segs
            and query.start.kind == "const"
            and query.end.kind == "const"
            and query.start.name != query.end.name
        ):
            continue
        lines: list[str] = []
        param_map: dict[str, str] = {}

        # Optional Theorem C candidate anchor bindings for interval parameters
        for ip in interval_params:
            spec = plan.params[ip]
            lb0 = spec.lower_bounds[0]
            anchor_var = f"anchor_{_iso_ident(ip)}"
            anchor_attrs = sorted(collect_attrs(lb0.expr))
            a_lbl = f":{_iso_ident(start_nt.label)}" if start_nt.label else ""
            a_conds = [f"{anchor_var}.{_iso_ident(a)} IS NOT NULL" for a in anchor_attrs]
            a_where = f" WHERE {' AND '.join(a_conds)}" if a_conds else ""
            lines.append(f"MATCH ({anchor_var}{a_lbl}{a_where})")
            cand_expr = _iso_expr(lb0.expr, default_elem=anchor_var)
            pvar_name = f"p_{_iso_ident(ip)}"
            lines.append(f"LET {pvar_name} = {cand_expr}")
            param_map[ip] = pvar_name

        # Bind start-equality parameters as plain LET scalars if referenced inside loops
        start_var = "s"
        end_var = "t" if segs else "s"
        start_lbl = f":{_iso_ident(start_nt.label)}" if start_nt.label else ""
        start_conds: list[str] = []
        if query.start.kind == "const":
            start_conds.append(f"{start_var}.{id_col} = {_iso_str(query.start.name)}")
        if not segs and query.end.kind == "const":
            start_conds.append(f"{start_var}.{id_col} = {_iso_str(query.end.name)}")
        for prop in sorted(start_nt.required_properties):
            start_conds.append(f"{start_var}.{_iso_ident(prop)} IS NOT NULL")

        # Resolve start-node parameter-free guards and equality-bound parameters
        for p, spec in start_eq_params.items():
            if spec.equality_on_start or not collect_attrs(spec.equality_expr):  # type: ignore[arg-type]
                param_map[p] = _iso_expr(spec.equality_expr, default_elem=start_var, param_map=param_map)  # type: ignore[arg-type]

        # Non-parameter start guards go directly into start node WHERE (skip tautological x = x after equality sub)
        for c in conjuncts(start_nt.guard):
            c_ps = collect_params(c)
            if not c_ps or c_ps.issubset(param_map.keys()):
                if isinstance(c, Cmp) and c.op == "==":
                    l_s = _iso_expr(c.left, default_elem=start_var, param_map=param_map)
                    r_s = _iso_expr(c.right, default_elem=start_var, param_map=param_map)
                    if l_s == r_s:
                        continue
                start_conds.append(_iso_expr(c, default_elem=start_var, param_map=param_map))

        # Bind start scalar LETs if start-equality params are needed inside quantified loop
        has_start_scalar_lets = bool(
            any(spec.equality_on_start for spec in start_eq_params.values()) and any(sg.kind == "loop" for sg in segs)
        )
        if has_start_scalar_lets:
            s_where = f" WHERE {' AND '.join(dict.fromkeys(start_conds))}" if start_conds else ""
            lines.append(f"MATCH ({start_var}{start_lbl}{s_where})")
            for p, spec in start_eq_params.items():
                if spec.equality_on_start and spec.equality_expr is not None:
                    pvar_name = f"p_{_iso_ident(p)}"
                    lines.append(f"LET {pvar_name} = {_iso_expr(spec.equality_expr, default_elem=start_var)}")
                    param_map[p] = pvar_name
            start_pat = f"({start_var})"
        else:
            s_where = f" WHERE {' AND '.join(dict.fromkeys(start_conds))}" if start_conds else ""
            start_pat = f"({start_var}{start_lbl}{s_where})"

        # Build flat pattern sequence with genuine ISO GQL `+` / `*` quantifiers
        pat_parts = [start_pat]
        # Track loop/step node variables for post-match tight witness aggregations
        # Each entry: (var_name, is_group_var, node_transitions_tuple)
        node_bindings: list[tuple[str, bool, tuple[NodeTransition, ...]]] = [(start_var, False, (start_nt,))]
        edge_bindings: list[tuple[str, bool, tuple[EdgeTransition, ...]]] = []

        for sidx, seg in enumerate(segs):
            is_last = sidx == len(segs) - 1
            if seg.kind == "step":
                st = seg.steps[0]
                ev = f"e{sidx}"
                nv = end_var if is_last else f"m{sidx}"
                elbl = f":{_iso_ident(st.edge.label)}" if st.edge.label else ""
                e_conds = [f"{ev}.{_iso_ident(prop)} IS NOT NULL" for prop in sorted(st.edge.required_properties)]
                for c in conjuncts(st.edge.guard):
                    cps = collect_params(c)
                    if not cps or cps.issubset(param_map.keys()):
                        e_conds.append(_iso_expr(c, default_elem=ev, param_map=param_map))
                e_where = f" WHERE {' AND '.join(dict.fromkeys(e_conds))}" if e_conds else ""
                edge_str = f"-[{ev}{elbl}{e_where}]->" if st.edge.direction == "out" else f"<-[{ev}{elbl}{e_where}]-"

                nlbl = f":{_iso_ident(st.node.label)}" if st.node.label else ""
                n_conds: list[str] = []
                if is_last and query.end.kind == "const":
                    n_conds.append(f"{nv}.{id_col} = {_iso_str(query.end.name)}")
                for prop in sorted(st.node.required_properties):
                    n_conds.append(f"{nv}.{_iso_ident(prop)} IS NOT NULL")
                for c in conjuncts(st.node.guard):
                    cps = collect_params(c)
                    if not cps or cps.issubset(param_map.keys()):
                        n_conds.append(_iso_expr(c, default_elem=nv, param_map=param_map))
                n_where = f" WHERE {' AND '.join(dict.fromkeys(n_conds))}" if n_conds else ""
                pat_parts.append(f"{edge_str}({nv}{nlbl}{n_where})")
                node_bindings.append((nv, False, (st.node,)))
                edge_bindings.append((ev, False, (st.edge,)))
            else:
                # Genuine unbounded `+` or `*` quantified path pattern!
                quant = "+" if seg.min_reps >= 1 else "*"
                u_var = f"lu{sidx}"
                e_var = f"le{sidx}"
                v_var = f"lv{sidx}"
                alt_branches: list[str] = []
                for bidx, st in enumerate(seg.steps):
                    bu = u_var if len(seg.steps) == 1 else f"{u_var}_{bidx}"
                    be = e_var if len(seg.steps) == 1 else f"{e_var}_{bidx}"
                    bv = v_var if len(seg.steps) == 1 else f"{v_var}_{bidx}"
                    elbl = f":{_iso_ident(st.edge.label)}" if st.edge.label else ""
                    nlbl = f":{_iso_ident(st.node.label)}" if st.node.label else ""
                    conds: list[str] = []
                    for prop in sorted(st.edge.required_properties):
                        conds.append(f"{be}.{_iso_ident(prop)} IS NOT NULL")
                    for c in conjuncts(st.edge.guard):
                        cps = collect_params(c)
                        if not cps or cps.issubset(param_map.keys()):
                            conds.append(_iso_expr(c, default_elem=be, param_map=param_map))
                    for prop in sorted(st.node.required_properties):
                        conds.append(f"{bv}.{_iso_ident(prop)} IS NOT NULL")
                    for c in conjuncts(st.node.guard):
                        cps = collect_params(c)
                        if not cps or cps.issubset(param_map.keys()):
                            conds.append(_iso_expr(c, default_elem=bv, param_map=param_map))
                    edge_hop = f"-[{be}{elbl}]->" if st.edge.direction == "out" else f"<-[{be}{elbl}]-"
                    w_str = f" WHERE {' AND '.join(dict.fromkeys(conds))}" if conds else ""
                    alt_branches.append(f"(({bu}){edge_hop}({bv}{nlbl}){w_str})")
                body = alt_branches[0] if len(alt_branches) == 1 else "(" + " |+| ".join(alt_branches) + ")"
                pat_parts.append(f"{body}{quant}")
                # If this loop is the last segment, attach explicit end anchor `(t)`
                if is_last:
                    t_conds = [f"{end_var}.{id_col} = {_iso_str(query.end.name)}"] if query.end.kind == "const" else []
                    t_where = f" WHERE {' AND '.join(t_conds)}" if t_conds else ""
                    pat_parts.append(f"({end_var}{t_where})")
                node_bindings.append((v_var, True, tuple(st.node for st in seg.steps)))
                edge_bindings.append((e_var, True, tuple(st.edge for st in seg.steps)))

        full_pat = " ".join(pat_parts)
        pvar = "p" if query.path_var is not None else "p_path"
        if segs:
            lines.append(f"MATCH REPEATABLE ELEMENTS {pvar} = ANY SHORTEST WALK (")
            lines.append(f"  {full_pat}")
            lines.append(")")
        else:
            lines.append(f"MATCH REPEATABLE ELEMENTS {pvar} = WALK {full_pat}")

        if query.is_same_var_endpoints and segs:
            lines.append(f"FILTER ELEMENT_ID({start_var}) = ELEMENT_ID({end_var})")

        # Compute tight witnesses for remaining non-equality parameters using horizontal MAX/MIN
        for pname in plan.elimination_order:
            if pname in param_map and not (
                plan.params[pname].kind == "equality" and not has_start_scalar_lets
            ):
                continue
            spec = plan.params[pname]
            pvar_name = f"p_{_iso_ident(pname)}"
            if spec.kind == "equality" and spec.equality_expr is not None:
                if pname not in param_map or not has_start_scalar_lets:
                    lines.append(f"LET {pvar_name} = {_iso_expr(spec.equality_expr, default_elem=start_var, param_map=param_map)}")
                    param_map[pname] = pvar_name
                continue
            # Collect concrete bound expressions across ALL matched node AND edge bindings!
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
                    expr_str = _iso_expr(lb.expr, default_elem=bvar, param_map=param_map)
                    if is_group:
                        expr_str = f"MAX({expr_str})"
                    if lb.strict:
                        if query.theory == "INT":
                            lb_exprs.append(f"(({expr_str}) + 1)")
                        else:
                            strict_lb_exprs.append(expr_str)
                    else:
                        lb_exprs.append(expr_str)
                for ub in spec.upper_bounds:
                    if ub.source_slot not in slot_ids:
                        continue
                    expr_str = _iso_expr(ub.expr, default_elem=bvar, param_map=param_map)
                    if is_group:
                        expr_str = f"MIN({expr_str})"
                    if ub.strict:
                        if query.theory == "INT":
                            ub_exprs.append(f"(({expr_str}) - 1)")
                        else:
                            strict_ub_exprs.append(expr_str)
                    else:
                        ub_exprs.append(expr_str)

            lb_exprs = list(dict.fromkeys(lb_exprs))
            strict_lb_exprs = list(dict.fromkeys(strict_lb_exprs))
            ub_exprs = list(dict.fromkeys(ub_exprs))
            strict_ub_exprs = list(dict.fromkeys(strict_ub_exprs))

            if lb_exprs and not strict_lb_exprs:
                lines.append(f"LET {pvar_name} = {_iso_max_of(lb_exprs)}")
            elif strict_lb_exprs and not lb_exprs:
                if ub_exprs or strict_ub_exprs:
                    all_u = ub_exprs + strict_ub_exprs
                    lines.append(f"LET {pvar_name} = (({_iso_max_of(strict_lb_exprs)} + {_iso_min_of(all_u)}) / 2.0)")
                else:
                    lines.append(f"LET {pvar_name} = {_iso_real_step_up(_iso_max_of(strict_lb_exprs))}")
            elif lb_exprs and strict_lb_exprs:
                ns_m = _iso_max_of(lb_exprs)
                st_m = _iso_max_of(strict_lb_exprs)
                if ub_exprs or strict_ub_exprs:
                    all_u = ub_exprs + strict_ub_exprs
                    lines.append(
                        f"LET {pvar_name} = (CASE WHEN ({ns_m}) > ({st_m}) THEN ({ns_m}) ELSE ((({st_m}) + ({_iso_min_of(all_u)})) / 2.0) END)"
                    )
                else:
                    lines.append(
                        f"LET {pvar_name} = (CASE WHEN ({ns_m}) > ({st_m}) THEN ({ns_m}) ELSE {_iso_real_step_up(st_m)} END)"
                    )
            elif ub_exprs and not strict_ub_exprs:
                lines.append(f"LET {pvar_name} = {_iso_min_of(ub_exprs)}")
            elif strict_ub_exprs and not ub_exprs:
                lines.append(f"LET {pvar_name} = {_iso_real_step_down(_iso_min_of(strict_ub_exprs))}")
            elif ub_exprs and strict_ub_exprs:
                lines.append(
                    f"LET {pvar_name} = {_iso_min_of([_iso_min_of(ub_exprs), _iso_real_step_down(_iso_min_of(strict_ub_exprs))])}"
                )
            else:
                lines.append(f"LET {pvar_name} = 0")
            if query.theory == "REAL":
                if strict_lb_exprs:
                    lines.append(f"FILTER ({pvar_name} > ({_iso_max_of(strict_lb_exprs)}))")
                if strict_ub_exprs:
                    lines.append(f"FILTER ({pvar_name} < ({_iso_min_of(strict_ub_exprs)}))")
            param_map[pname] = pvar_name

        ow_expr = _iso_outer_where_expr(
            query, start_var=start_var, end_var=end_var, param_map=param_map, id_prop=id_prop
        )
        if ow_expr is not None:
            lines.append(f"FILTER {ow_expr}")

        ret_line, cols = _iso_return_clause(
            query,
            start_var=start_var,
            end_var=end_var,
            path_var=pvar if query.path_var is not None else None,
            param_map=param_map,
            distinct=True,
            id_prop=id_prop,
        )
        lines.append(ret_line)
        branch_queries.append("\n".join(lines))

    if not branch_queries:
        cols = [item.alias for item in query.return_items]
        empty_ret = ", ".join(f"NULL AS {_iso_ident(c)}" for c in cols)
        full_query = f"MATCH (n0)\nFILTER FALSE\nRETURN {empty_ret}"
    else:
        full_query = "\nUNION DISTINCT\n".join(branch_queries)
        if query.limit is not None:
            full_query += f"\nLIMIT {query.limit}"

    return GqlTranslation(
        query=full_query,
        dialect="iso_gql",
        params={},
        columns=cols,
        strategy="iso_gql_theorem_c_flat_unbounded",
        equivalence_class="exact_unbounded_iso_gql",
        bounded_max_hops=None,
        caveats=(),
        metadata={
            "tier": 2,
            "theorem": "Theorem C (flat localizable unbounded ISO GQL)",
            "chain_count": len(chains),
            "theory": query.theory,
            "is_star_free": False,
            "uses_registers": False,
            "uses_parameters": automaton.uses_parameters,
        },
    )


# ---------------------------------------------------------------------------
# Tier 3: Pure ISO GQL General Register-Carrying Compiler (Carrier + Horner)
# ---------------------------------------------------------------------------
# Directly integrates `Translate/gql-native/{clock_frontend.py,clock_reach.py}`
# into the unified REMP compiler for arbitrary register-carrying unbounded REMPs.

def _cl_value(body: str, expr: str) -> str:
    return "VALUE {\n" + body + "\nRETURN " + expr + " AS cl_result\n}"


def _cl_rows(body: str, expr: str) -> str:
    return _cl_value(body, "COLLECT_LIST(" + expr + ")")


def _cl_exists(body: str) -> str:
    return "EXISTS {\n" + body + "\nRETURN 1 AS cl_found\n}"


def _cl_walk(hops: int, prefix: str) -> tuple[str, str, str, str]:
    nodes = [f"{prefix}n{i}" for i in range(hops + 1)]
    edges = [f"{prefix}e{i}" for i in range(hops)]
    pattern = "(" + nodes[0] + ")" + "".join(
        "-[" + e + "]-(" + n + ")" for e, n in zip(edges, nodes[1:])
    )
    ids = "[" + ", ".join("ELEMENT_ID(" + e + ")" for e in edges) + "]"
    return pattern, nodes[0], nodes[-1], ids


def _clock_base(root: str) -> str:
    component = _cl_rows(
        "MATCH REPEATABLE ELEMENTS cl_cp = ANY SHORTEST WALK "
        "(cl_cr WHERE ELEMENT_ID(cl_cr) = cl_root_id)-[]-*(cl_cn)",
        "RECORD {cl_node: cl_cn, cl_id: ELEMENT_ID(cl_cn), cl_depth: PATH_LENGTH(cl_cp)}",
    )
    edges = _cl_value(
        "CALL {\nMATCH (cl_ea)-[cl_e]-(cl_eb)\n"
        "FOR cl_ra IN cl_vertices WITH OFFSET cl_ix\n"
        "FILTER cl_ra.cl_id = ELEMENT_ID(cl_ea)\n"
        "FOR cl_rb IN cl_vertices WITH OFFSET cl_iy\n"
        "FILTER cl_rb.cl_id = ELEMENT_ID(cl_eb)\n"
        "FILTER cl_ix <= cl_iy\n"
        "RETURN DISTINCT RECORD {cl_edge: cl_e, cl_eid: ELEMENT_ID(cl_e), "
        "cl_a: cl_ix, cl_b: cl_iy} AS cl_er\n}",
        "COALESCE(COLLECT_LIST(cl_er), [])",
    )
    return "\n".join([
        f"LET cl_root_id = ELEMENT_ID({root})",
        f"LET cl_vertices = {component}",
        "LET clock_nodes = " + _cl_rows("FOR cl_nv IN cl_vertices", "cl_nv.cl_node"),
        f"LET cl_edata = {edges}",
        "LET clock_edges = " + _cl_value("FOR cl_ev IN cl_edata", "COALESCE(COLLECT_LIST(cl_ev.cl_edge), [])"),
    ])


def _clock_parallel() -> str:
    candidates = (
        "CALL {\nFOR cl_pr IN cl_edata\n"
        "RETURN RECORD {cl_a: cl_pr.cl_a, cl_b: cl_pr.cl_b} AS cl_key\n"
        "UNION ALL\nFOR cl_pv IN cl_vertices WITH OFFSET cl_pi\n"
        "FILTER cl_pv.cl_id = cl_root_id\n"
        "RETURN RECORD {cl_a: cl_pi, cl_b: cl_pi} AS cl_key\n}"
    )
    family_size = _cl_value(
        "FOR cl_other IN cl_edata\n"
        "FILTER cl_other.cl_a = cl_key.cl_a AND cl_other.cl_b = cl_key.cl_b",
        "COUNT(*)",
    )
    pair = _cl_value(
        candidates + f"\nLET cl_mult = {family_size}\nORDER BY cl_mult DESC LIMIT 1",
        "cl_key",
    )
    family = _cl_value(
        "FOR cl_mem IN cl_edata\n"
        "FILTER cl_mem.cl_a = cl_pair.cl_a AND cl_mem.cl_b = cl_pair.cl_b",
        "COALESCE(COLLECT_LIST(cl_mem.cl_eid), [])",
    )
    anchor = _cl_value(
        "FOR cl_pv IN cl_vertices WITH OFFSET cl_pvi\nFILTER cl_pvi = cl_pair.cl_a",
        "cl_pv.cl_id",
    )
    return "\n".join([
        f"LET cl_pair = {pair}",
        f"LET cl_family = {family}",
        f"LET cl_start_id = COALESCE({anchor}, cl_root_id)",
        "LET clock_width = CARDINALITY(cl_family)",
    ])


def _clock_tree() -> str:
    tree_edge = _cl_value(
        "FOR cl_pe IN cl_edata WITH OFFSET cl_edge_rank\n"
        "FILTER cl_pe.cl_a = cl_child_i OR cl_pe.cl_b = cl_child_i\n"
        "LET cl_other_i = CASE WHEN cl_pe.cl_a = cl_child_i THEN cl_pe.cl_b ELSE cl_pe.cl_a END\n"
        "FOR cl_par IN cl_vertices WITH OFFSET cl_par_i\n"
        "FILTER cl_par_i = cl_other_i AND cl_par.cl_depth + 1 = cl_child.cl_depth\n"
        "ORDER BY cl_edge_rank LIMIT 1",
        "RECORD {cl_child_i: cl_child_i, cl_par_i: cl_par_i, cl_eid: cl_pe.cl_eid}",
    )
    parents = _cl_rows(
        "FOR cl_child IN cl_vertices WITH OFFSET cl_child_i\n"
        f"FILTER cl_child.cl_depth > 0\nLET cl_parent_row = {tree_edge}",
        "cl_parent_row",
    )
    tree_member = _cl_exists("FOR cl_tr IN cl_tree\nFILTER cl_tr.cl_eid = ELEMENT_ID(cl_te)")
    ancestors = _cl_rows(
        "MATCH REPEATABLE ELEMENTS cl_tp = ANY SHORTEST WALK "
        "(cl_rr WHERE ELEMENT_ID(cl_rr) = cl_root_id)"
        f"((cl_ta)-[cl_te]-(cl_tb) WHERE {tree_member})*(cl_tt)\n"
        "FOR cl_ae IN ELEMENTS(cl_tp) WITH OFFSET cl_ap\n"
        "FILTER MOD(cl_ap, 2) = 0\nLET cl_an = CAST(cl_ae AS NODE)\n"
        "FOR cl_av IN cl_vertices WITH OFFSET cl_ai\n"
        "FOR cl_dv IN cl_vertices WITH OFFSET cl_di\n"
        "FILTER cl_av.cl_id = ELEMENT_ID(cl_an) AND cl_dv.cl_id = ELEMENT_ID(cl_tt)",
        "RECORD {cl_up: cl_ai, cl_down: cl_di}",
    )

    def anc(x: str, y: str) -> str:
        return _cl_exists(f"FOR cl_ac IN cl_anc\nFILTER cl_ac.cl_up = {x} AND cl_ac.cl_down = {y}")

    left_branch = _cl_exists(
        "FOR cl_left IN cl_tree\nFOR cl_right IN cl_tree\n"
        "FILTER cl_left.cl_par_i = cl_right.cl_par_i AND cl_left.cl_child_i < cl_right.cl_child_i\n"
        + "FILTER " + anc("cl_left.cl_child_i", "cl_xi") + "\n"
        + "FILTER " + anc("cl_right.cl_child_i", "cl_yi")
    )
    precedes = (
        f"(({anc('cl_xi', 'cl_yi')}) AND MOD(cl_x.cl_depth, 2) = 0)"
        f" OR (({anc('cl_yi', 'cl_xi')}) AND MOD(cl_y.cl_depth, 2) = 1)"
        f" OR ({left_branch})"
    )
    earlier = _cl_value(
        f"FOR cl_x IN cl_vertices WITH OFFSET cl_xi\nFILTER cl_xi <> cl_yi AND ({precedes})",
        "COUNT(*)",
    )
    order = _cl_rows(
        f"FOR cl_y IN cl_vertices WITH OFFSET cl_yi\nLET cl_rnk = {earlier}",
        "RECORD {cl_seq: cl_rnk, cl_id: cl_y.cl_id, cl_i: cl_yi, cl_dep: cl_y.cl_depth}",
    )
    common = _cl_value(
        "FOR cl_z IN cl_vertices WITH OFFSET cl_zi\n"
        f"FILTER {anc('cl_zi', 'cl_f.cl_i')}\nFILTER {anc('cl_zi', 'cl_g.cl_i')}",
        "MAX(cl_z.cl_depth)",
    )
    gaps = _cl_rows(
        f"FOR cl_f IN cl_order\nFOR cl_g IN cl_order\nFILTER cl_g.cl_seq = cl_f.cl_seq + 1\nLET cl_lca_dep = {common}",
        "RECORD {cl_seq: cl_f.cl_seq, cl_lid: cl_f.cl_id, cl_rid: cl_g.cl_id, "
        "cl_len: 2 + cl_f.cl_dep + cl_g.cl_dep - 2 * cl_lca_dep}",
    )
    branches = []
    for hops in (3, 4, 5):
        path, first, last, edge_ids = _cl_walk(hops, f"cl_v{hops}")
        branches.append(
            f"FILTER cl_gap.cl_len = {hops}\nMATCH REPEATABLE ELEMENTS {path}\n"
            f"FILTER ELEMENT_ID({first}) = cl_gap.cl_lid AND ELEMENT_ID({last}) = cl_gap.cl_rid\n"
            f"RETURN DISTINCT {edge_ids} AS cl_seqids LIMIT 2"
        )
    picks = _cl_rows("CALL {\n" + "\nUNION ALL\n".join(branches) + "\n}", "cl_seqids")
    offset = _cl_value(
        "FOR cl_prev IN cl_gaps\nFILTER cl_prev.cl_seq < cl_gap.cl_seq",
        "COALESCE(SUM(cl_prev.cl_len), 0)",
    )
    frames = _cl_rows(
        f"FOR cl_gap IN cl_gaps\nLET cl_choices = {picks}\nLET cl_off = {offset}\n"
        "FOR cl_choice IN cl_choices WITH OFFSET cl_code",
        "RECORD {cl_seq: cl_gap.cl_seq, cl_lid: cl_gap.cl_lid, cl_rid: cl_gap.cl_rid, "
        "cl_ids: cl_choice, cl_bit: cl_code, cl_off: cl_off}",
    )
    end = _cl_value(
        "FOR cl_endrow IN cl_order\nFILTER cl_endrow.cl_seq = clock_width",
        "cl_endrow.cl_id",
    )
    return "\n".join([
        "FILTER CARDINALITY(cl_vertices) >= 3",
        "LET clock_width = CARDINALITY(cl_vertices) - 1",
        f"LET cl_tree = {parents}",
        f"LET cl_anc = {ancestors}",
        f"LET cl_order = {order}",
        f"LET cl_gaps = {gaps}",
        f"LET cl_frames = {frames}",
        f"LET cl_end_id = {end}",
    ])


def _clock_setup(mode: Literal["tree", "parallel"], root: str = "source_node") -> str:
    return _clock_base(root) + "\n" + (_clock_tree() if mode == "tree" else _clock_parallel())


def _clock_tape(mode: Literal["tree", "parallel"], index: int) -> str:
    p = f"cl_tape_{index}"
    if mode == "parallel":
        edge = f"cl_pe_{index}"
        member = _cl_exists(f"FOR cl_member IN cl_family\nFILTER cl_member = ELEMENT_ID({edge})")
        match = (
            f"MATCH REPEATABLE ELEMENTS {p} = ALL TRAIL "
            f"(cl_begin_{index} WHERE ELEMENT_ID(cl_begin_{index}) = cl_start_id)"
            f"((cl_pa_{index})-[{edge}]-(cl_pb_{index}) WHERE {member})*()"
        )
    else:
        branches = []
        for hops in (3, 4, 5):
            seq, first, last, ids = _cl_walk(hops, f"cl_t{index}v{hops}")
            test = _cl_exists(
                "FOR cl_dict IN cl_frames\n"
                f"FILTER cl_dict.cl_lid = ELEMENT_ID({first}) "
                f"AND cl_dict.cl_rid = ELEMENT_ID({last}) AND cl_dict.cl_ids = {ids}"
            )
            branches.append(f"({seq} WHERE {test})")
        pat = " |+| ".join(branches)
        match = (
            f"MATCH REPEATABLE ELEMENTS {p} = ALL SHORTEST WALK "
            f"(cl_begin_{index} WHERE ELEMENT_ID(cl_begin_{index}) = cl_root_id)"
            f"({pat})+"
            f"(cl_end_{index} WHERE ELEMENT_ID(cl_end_{index}) = cl_end_id)"
        )
    edges = _cl_value(
        f"FOR cl_part IN ELEMENTS({p}) WITH OFFSET cl_ep\n"
        "FILTER MOD(cl_ep, 2) = 1\nLET cl_ed = CAST(cl_part AS EDGE)",
        "COALESCE(COLLECT_LIST(RECORD {cl_at: cl_ep, cl_id: ELEMENT_ID(cl_ed)}), [])",
    )
    return match + f"\nLET cl_tape_edges_{index} = " + edges


def _clock_bit(mode: Literal["tree", "parallel"], index: int, slot: str) -> str:
    if mode == "parallel":
        return _cl_exists(
            f"FOR cl_fid IN cl_family WITH OFFSET cl_j\nFILTER cl_j = ({slot})\n"
            f"FOR cl_dec IN cl_tape_edges_{index}\nFILTER cl_dec.cl_id = cl_fid"
        )
    hit = _cl_exists(
        f"FOR cl_dec IN cl_tape_edges_{index}\n"
        "FILTER cl_dec.cl_at = 2 * (cl_fr.cl_off + cl_j) + 1 AND cl_dec.cl_id = cl_fid"
    )
    miss = _cl_exists("FOR cl_fid IN cl_fr.cl_ids WITH OFFSET cl_j\nFILTER NOT " + hit)
    return _cl_exists(
        f"FOR cl_fr IN cl_frames\nFILTER cl_fr.cl_seq = ({slot}) AND cl_fr.cl_bit = 1\nFILTER NOT {miss}"
    )


def _clock_reach_filter(
    configs: str,
    arcs: str,
    start: str,
    target: str,
    width: str,
    tape: Callable[[int], str],
    bit: Callable[[int, str], str],
    coefficient: int,
    degree: int,
    *,
    prefix: str = "rr",
    horner_depth_cap: int | None = None,
) -> tuple[str, int, int]:
    """Fixed-depth Horner reachability closure in pure ISO GQL (exact `clock_reach.py`)."""
    log_coefficient = (coefficient - 1).bit_length()
    exact_digits = max(1, log_coefficient + 4 * degree)
    exact_small_depth = max(1, log_coefficient + 2 * degree)
    digits = min(exact_digits, horner_depth_cap) if horner_depth_cap is not None else exact_digits
    small_depth = min(exact_small_depth, horner_depth_cap) if horner_depth_cap is not None else exact_small_depth

    radix = f"{prefix}_radix"
    marker = f"{prefix}_ok"

    def exists(body: str) -> str:
        return "EXISTS {\n" + body + f"\nRETURN 1 AS {marker}\n}}"

    def leaf(a: str, b: str) -> str:
        arc = f"{prefix}_arc"
        lookup = exists(f"FOR {arc} IN {arcs}\nFILTER {arc}.src = {a} AND {arc}.dst = {b}")
        return f"({a} = {b} OR {lookup})"

    def binary(level: int, a: str, b: str) -> str:
        if level == 0:
            return leaf(a, b)
        base = f"{prefix}_small_{level}"
        mid, side = base + "_mid", base + "_side"
        x, y = base + "_x", base + "_y"
        bad = exists(
            f"FOR {side} IN [0, 1]\n"
            f"LET {x} = CASE WHEN {side} = 0 THEN {a} ELSE {mid} END\n"
            f"LET {y} = CASE WHEN {side} = 0 THEN {mid} ELSE {b} END\n"
            f"FILTER NOT ({binary(level - 1, x, y)})"
        )
        return exists(f"FOR {base}_cfg IN {configs} WITH OFFSET {mid}\nFILTER NOT ({bad})")

    def block(level: int, a: str, b: str) -> str:
        if level == 0:
            return leaf(a, b)
        base = f"{prefix}_block_{level}"
        j, x, y = base + "_j", base + "_x", base + "_y"
        first_tape = (level - 1) * digits
        choices = "\n".join(tape(first_tape + k) for k in range(digits))

        def decode(row: str, side: str) -> tuple[list[str], str]:
            terms: list[str] = []
            lets: list[str] = []
            for k in range(digits):
                var = f"{base}_{side}_{k}"
                slot = f"(({row}) * {radix} + {var}_k)"
                scan = (
                    f"FOR {var}_cfg IN {configs} WITH OFFSET {var}_k\n"
                    f"FILTER {var}_k < {radix} - 1\n"
                    f"FILTER {bit(first_tape + k, slot)}\n"
                    f"RETURN COUNT(*) AS {var}_count"
                )
                lets.append(f"LET {var} = VALUE {{\n{scan}\n}}")
                terms.append(var)
            value = terms[0]
            for term in terms[1:]:
                value = f"({value} * {radix} + {term})"
            return lets, value

        left_row = f"CASE WHEN {j} = 0 THEN 0 ELSE {j} - 1 END"
        llets, lx = decode(left_row, "left")
        rlets, ry = decode(j, "right")
        bad = exists(
            "\n".join([
                f"FOR {base}_cfg IN {configs} WITH OFFSET {j}",
                f"FILTER {j} < {radix}",
                *llets,
                *rlets,
                f"LET {x} = CASE WHEN {j} = 0 THEN {a} ELSE {lx} END",
                f"LET {y} = CASE WHEN {j} + 1 = {radix} THEN {b} ELSE {ry} END",
                f"FILTER {x} >= SIZE({configs}) OR {y} >= SIZE({configs}) OR NOT ({block(level - 1, x, y)})",
            ])
        )
        return exists(choices + f"\nFILTER NOT ({bad})")

    small = binary(small_depth, start, target)
    off = f"{prefix}_candidate_offset"
    large = exists(
        f"FOR {prefix}_candidate IN {configs} WITH OFFSET {off}\n"
        f"LET {radix} = {off} + 1\n"
        f"FILTER {radix} >= 2 AND {radix} * {radix} <= {width}\n"
        f"FILTER {radix} = SIZE({configs}) OR ({radix} + 1) * ({radix} + 1) > {width}\n"
        f"FILTER {block(digits, start, target)}"
    )
    text = (
        f"FILTER {start} >= 0 AND {start} < SIZE({configs}) AND "
        f"{target} >= 0 AND {target} < SIZE({configs})\n"
        f"FILTER {start} = {target} OR ({width} < 4 AND {small}) OR "
        f"({width} >= 4 AND {large})"
    )
    return text, exact_digits, digits


def _compile_iso_clock_carrier(
    query: RempQuery,
    automaton: Automaton,
    plan: ParamPlan,
    *,
    horner_depth_cap: int | None = None,
    id_prop: str = "id",
) -> GqlTranslation:
    """Compile a general register-carrying unbounded REMP to pure ISO GQL.

    Uses the spanning-tree + parallel-edge bit-word carrier and fixed-depth Horner
    reachability closure (`Translate/unbounded-remp-pure-iso-gql.md` §§1–4).
    """
    id_col = _iso_ident(id_prop)
    # High #4: Tier 3 clock-carrier proves endpoint reachability only; reject path-witness projection cleanly.
    if query.path_var is not None and any(
        not item.is_literal and item.var_name == query.path_var for item in query.return_items
    ):
        raise NotImplementedError(
            f"Pure ISO GQL Tier 3 clock-carrier translation preserves endpoint reachability only "
            f"and cannot project path variable ?{query.path_var}; project endpoints or use dialect='spanner'."
        )

    regs = sorted(automaton.registers)
    attrs = sorted(automaton.attributes)
    params = sorted(automaton.parameters)
    edge_states = sorted(automaton.edge_states)
    accept_states = sorted(automaton.accept_states)

    # Polynomial bound N <= q * v * (a*(v+m) + 2)^r <= coeff * (W + 1)^deg
    q_count = max(1, len(edge_states))
    r_count = len(regs)
    a_count = max(1, len(attrs))
    poly_coeff = max(1, q_count * 2 * ((a_count * 6 + 2) ** min(r_count, 4)))
    poly_deg = max(1, 1 + 3 * r_count)

    # Determine start node label(s)
    start_labels = sorted({nt.label for nt in automaton.start_transitions if nt.label})
    start_lbl = f":{_iso_ident(start_labels[0])}" if len(start_labels) == 1 else ""

    def _emit_carrier_branch(mode: Literal["tree", "parallel"]) -> tuple[str, int, int]:
        lines: list[str] = []
        if query.start.kind == "const":
            lines.append(f"MATCH (source_node{start_lbl} WHERE source_node.{id_col} = {_iso_str(query.start.name)})")
        else:
            lines.append(f"MATCH (source_node{start_lbl})")
        lines.append(_clock_setup(mode, "source_node"))

        # Collect finite active value domain `reg_domain` from component nodes and edges
        val_collect_branches: list[str] = ["RETURN NULL AS dom_val"]
        for attr in attrs:
            aid = _iso_ident(attr)
            val_collect_branches.append(
                f"FOR dom_n IN clock_nodes\nFILTER dom_n.{aid} IS NOT NULL\nRETURN dom_n.{aid} AS dom_val"
            )
            val_collect_branches.append(
                f"FOR dom_e IN clock_edges\nFILTER dom_e.{aid} IS NOT NULL\nRETURN dom_e.{aid} AS dom_val"
            )
        lines.append(
            "LET reg_domain = VALUE {\nCALL {\n"
            + "\nUNION ALL\n".join(val_collect_branches)
            + "\n}\nRETURN COLLECT_LIST(DISTINCT dom_val) AS dom_out\n}"
        )

        # Enumerate parameter region candidates (if existential parameters exist)
        param_map: dict[str, str] = {}
        for pname in params:
            pvar = f"p_{_iso_ident(pname)}"
            lines.append(f"FOR {pvar} IN reg_domain")
            lines.append(f"FILTER {pvar} IS NOT NULL")
            param_map[pname] = pvar

        # Build finite configuration list `configs`: (nid, st, r_<reg>...)
        cfg_loops = [
            "FOR cfg_node IN clock_nodes",
            f"FOR cfg_st IN [{', '.join(str(s) for s in edge_states)}]",
        ]
        cfg_fields = ["nid: ELEMENT_ID(cfg_node)", "st: cfg_st"]
        for r in regs:
            rv = f"cfg_r_{_iso_ident(r)}"
            cfg_loops.append(f"FOR {rv} IN reg_domain")
            cfg_fields.append(f"r_{_iso_ident(r)}: {rv}")
        lines.append(
            "LET configs = VALUE {\n"
            + "\n".join(cfg_loops)
            + "\nRETURN COLLECT_LIST(RECORD {" + ", ".join(cfg_fields) + "}) AS cfg_out\n}"
        )

        # Build one-step transition relation `arcs` matching every `StepTransition`
        arc_branches: list[str] = []
        for st in automaton.step_transitions:
            elbl = f":{_iso_ident(st.edge.label)}" if st.edge.label else ""
            nlbl = f":{_iso_ident(st.node.label)}" if st.node.label else ""
            edge_pat = f"-[step_edge{elbl}]->" if st.edge.direction == "out" else f"<-[step_edge{elbl}]-"
            conds = [
                f"left_cfg.st = {st.src}",
                f"right_cfg.st = {st.dst}",
                "left_cfg.nid = ELEMENT_ID(left_node)",
                "right_cfg.nid = ELEMENT_ID(right_node)",
            ]
            # Simultaneous register updates on edge then node:
            # Check pre-update registers read by `upd.expr`, then post-update registers read by `guard`!
            reg_after_edge: dict[str, str] = {r: f"left_cfg.r_{_iso_ident(r)}" for r in regs}
            for prop in sorted(st.edge.required_properties):
                conds.append(f"step_edge.{_iso_ident(prop)} IS NOT NULL")
            edge_pre_regs: set[str] = set()
            for upd in st.edge.updates:
                edge_pre_regs.update(collect_regs(upd.expr))
            for req_r in sorted(edge_pre_regs):
                conds.append(f"left_cfg.r_{_iso_ident(req_r)} IS NOT NULL")
            new_edge_regs = dict(reg_after_edge)
            for upd in st.edge.updates:
                new_edge_regs[upd.reg] = _iso_expr(
                    upd.expr, default_elem="step_edge", param_map=param_map, reg_map=reg_after_edge
                )
            for req_r in sorted(collect_regs(st.edge.guard)):
                conds.append(f"({new_edge_regs[req_r]}) IS NOT NULL")
            if not (isinstance(st.edge.guard, BoolLit) and st.edge.guard.value):
                conds.append(
                    _iso_expr(st.edge.guard, default_elem="step_edge", param_map=param_map, reg_map=new_edge_regs)
                )

            for prop in sorted(st.node.required_properties):
                conds.append(f"right_node.{_iso_ident(prop)} IS NOT NULL")
            node_pre_regs: set[str] = set()
            for upd in st.node.updates:
                node_pre_regs.update(collect_regs(upd.expr))
            for req_r in sorted(node_pre_regs):
                conds.append(f"({new_edge_regs[req_r]}) IS NOT NULL")
            new_node_regs = dict(new_edge_regs)
            for upd in st.node.updates:
                new_node_regs[upd.reg] = _iso_expr(
                    upd.expr, default_elem="right_node", param_map=param_map, reg_map=new_edge_regs
                )
            for req_r in sorted(collect_regs(st.node.guard)):
                conds.append(f"({new_node_regs[req_r]}) IS NOT NULL")
            if not (isinstance(st.node.guard, BoolLit) and st.node.guard.value):
                conds.append(
                    _iso_expr(st.node.guard, default_elem="right_node", param_map=param_map, reg_map=new_node_regs)
                )
            # Match right_cfg registers against post-step register values
            for r in regs:
                rid = _iso_ident(r)
                rhs = new_node_regs[r]
                conds.append(
                    f"((right_cfg.r_{rid} IS NULL AND ({rhs}) IS NULL) OR (right_cfg.r_{rid} = ({rhs})))"
                )
            arc_branches.append(
                f"MATCH (left_node){edge_pat}(right_node{nlbl})\n"
                "FOR left_cfg IN configs WITH OFFSET left_ix\n"
                "FOR right_cfg IN configs WITH OFFSET right_ix\n"
                "FILTER " + " AND ".join(dict.fromkeys(conds)) + "\n"
                "RETURN RECORD {src: left_ix, dst: right_ix} AS arc_row"
            )

        if arc_branches:
            lines.append(
                "LET arcs = VALUE {\nCALL {\n"
                + "\nUNION ALL\n".join(arc_branches)
                + "\n}\nRETURN COALESCE(COLLECT_LIST(DISTINCT arc_row), []) AS arc_out\n}"
            )
        else:
            lines.append("LET arcs = []")

        # Initial configuration filter from `automaton.start_transitions`
        init_disj: list[str] = []
        for snt in automaton.start_transitions:
            s_conds = [f"initial_cfg.st = {snt.dst}", "initial_cfg.nid = ELEMENT_ID(source_node)"]
            for prop in sorted(snt.required_properties):
                s_conds.append(f"source_node.{_iso_ident(prop)} IS NOT NULL")
            init_regs: dict[str, str] = {r: "NULL" for r in regs}
            for upd in snt.updates:
                init_regs[upd.reg] = _iso_expr(upd.expr, default_elem="source_node", param_map=param_map)
            if not (isinstance(snt.guard, BoolLit) and snt.guard.value):
                s_conds.append(
                    _iso_expr(snt.guard, default_elem="source_node", param_map=param_map, reg_map=init_regs)
                )
            for r in regs:
                rid = _iso_ident(r)
                if init_regs[r] == "NULL":
                    s_conds.append(f"initial_cfg.r_{rid} IS NULL")
                else:
                    s_conds.append(f"initial_cfg.r_{rid} = ({init_regs[r]})")
            init_disj.append("(" + " AND ".join(dict.fromkeys(s_conds)) + ")")

        lines.append("FOR initial_cfg IN configs WITH OFFSET initial_ix")
        lines.append("FILTER " + (" OR ".join(init_disj) if init_disj else "FALSE"))
        lines.append("FOR final_cfg IN configs WITH OFFSET final_ix")
        lines.append(f"FILTER final_cfg.st IN [{', '.join(str(s) for s in accept_states)}]")

        closure, exact_digits, used_digits = _clock_reach_filter(
            "configs",
            "arcs",
            "initial_ix",
            "final_ix",
            "clock_width",
            partial(_clock_tape, mode),
            partial(_clock_bit, mode),
            poly_coeff,
            poly_deg,
            horner_depth_cap=horner_depth_cap,
        )
        lines.append(closure)

        # Resolve endpoint node & project output
        end_filter = ["ELEMENT_ID(result_node) = final_cfg.nid"]
        if query.end.kind == "const":
            end_filter.append(f"result_node.{id_col} = {_iso_str(query.end.name)}")
        elif query.is_same_var_endpoints:
            end_filter.append("ELEMENT_ID(result_node) = ELEMENT_ID(source_node)")
        ow_expr = _iso_outer_where_expr(
            query, start_var="source_node", end_var="result_node", param_map=param_map, id_prop=id_prop
        )
        if ow_expr is not None:
            end_filter.append(ow_expr)
        lines.append("MATCH (result_node)")
        lines.append("FILTER " + " AND ".join(end_filter))
        ret_line, _ = _iso_return_clause(
            query,
            start_var="source_node",
            end_var="result_node",
            path_var=None,
            param_map=param_map,
            distinct=True,
            id_prop=id_prop,
        )
        lines.append(ret_line)
        return "\n".join(lines), exact_digits, used_digits

    tree_q, exact_digits, used_digits = _emit_carrier_branch("tree")
    par_q, _, _ = _emit_carrier_branch("parallel")
    full_query = tree_q + "\nUNION DISTINCT\n" + par_q
    if query.limit is not None:
        full_query += f"\nLIMIT {query.limit}"

    cols = [item.alias for item in query.return_items]
    return GqlTranslation(
        query=full_query,
        dialect="iso_gql",
        params={},
        columns=cols,
        strategy="iso_gql_clock_carrier_unbounded",
        equivalence_class="exact_unbounded_iso_gql",
        bounded_max_hops=None,
        caveats=(
            "Endpoint-preserving pure ISO GQL carrier+Horner compilation (Translate/unbounded-remp-pure-iso-gql.md).",
        ),
        metadata={
            "tier": 3,
            "theory": query.theory,
            "is_star_free": False,
            "uses_registers": True,
            "uses_parameters": automaton.uses_parameters,
            "poly_coefficient": poly_coeff,
            "poly_degree": poly_deg,
            "exact_horner_digits": exact_digits,
            "emitted_horner_digits": used_digits,
            "carrier_modes": ("tree", "parallel"),
        },
    )


# ---------------------------------------------------------------------------
# Public Entry Point
# ---------------------------------------------------------------------------

def compile_iso_gql(
    query: RempQuery | str,
    *,
    mdb_inverse_semantics: bool = True,
    horner_depth_cap: int | None = None,
    id_prop: str = "id",
) -> GqlTranslation:
    """Compile any REMP query into pure standard ISO/IEC 39075 GQL (zero hop cap).

    Automatically selects the tightest exact ISO GQL tier:
      - Tier 1 (`iso_gql_star_free`): star-free patterns
      - Tier 2 (`iso_gql_theorem_c_flat_unbounded`): flat localizable unbounded patterns
      - Tier 3 (`iso_gql_clock_carrier_unbounded`): general register-carrying unbounded patterns
    """
    q = parse_remp(query) if isinstance(query, str) else query
    automaton = compile_automaton(q.pattern, mdb_inverse_semantics=mdb_inverse_semantics)
    plan = analyze_parameters(automaton, q.theory)

    if automaton.is_star_free:
        return _compile_iso_star_free(q, automaton, id_prop=id_prop)
    if _can_use_flat_unbounded(automaton, plan):
        return _compile_iso_theorem_c(q, automaton, plan, id_prop=id_prop)
    return _compile_iso_clock_carrier(q, automaton, plan, horner_depth_cap=horner_depth_cap, id_prop=id_prop)


__all__ = [
    "GqlDialect",
    "GqlEquivalenceClass",
    "GqlTranslation",
    "compile_iso_gql",
]
