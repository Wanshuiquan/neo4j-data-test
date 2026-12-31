"""Unified Source-REMP Benchmark Compiler (`query_suite.py` -> `remp` -> Cypher / SQL-PGQ / Spanner GQL / ISO GQL).

Single Source of Truth:
  1. `build_source_remp(...)` retrieves the exact authoritative MQL REMP query
     from `MillenniumDB/evaluation/query_suite.py::build_constraint_queries(...)`
     and wraps it as `MATCH (<start_node>) =[<tq.query>]=> (?to) RETURN 1 LIMIT 1`.
  2. `compile_benchmark_remp(mql_source, target, ...)` parses `mql_source` through
     `remp.parser.parse_remp` and `remp.automaton.compile_automaton` and derives
     every label, edge type, attribute, threshold, register update, guard,
     zero-hop branch, and quantifier-elimination predicate purely from the parsed
     `RempQuery` AST / `Automaton` / algebraic parameter analysis (never branching
     on constraint or template names).

Target backends (all scalable to large benchmark graphs on native benchmark schemas):
  - `sqlpgq` / `sql`: DuckPGQ `GRAPH_TABLE (cpq_graph MATCH ...)` adjacency
    materialization (`setup_sql`) + `WITH RECURSIVE` state-carrying fixed-point
    SQL (`exact_unbounded`, `WALK`).
  - `cypher`: Native Neo4j 5.26 Cypher — separate single-hop `MATCH` clauses for
    star-free queries (`exact_unbounded`, `WALK`), flat segment `MATCH` clauses
    for unbounded queries (`conditional_unbounded`, `TRAIL_SEGMENT`).
  - `spanner`: Native Spanner Omni `GRAPH cpq_graph MATCH ANY (...)` — exact
    multi-hop for star-free (`exact_unbounded`), `{1,spanner_max_hops}` per
    unbounded segment (`bounded_approximation`).
  - `iso_gql`: Pure ISO/IEC 39075 GQL with zero hop caps (`bounded_max_hops=None`),
    delegating to `remp.gql_iso.compile_iso_gql` when supported inline and falling
    back to an AST-driven `MATCH WALK` unbounded QPP emitter for coupled/nonlinear
    parameter families.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction
import hashlib
import importlib.util
import inspect
import itertools
import math
import os
from pathlib import Path
import re
import sys
from typing import Any, Literal, Mapping, Sequence

from .ast import (
    Alt,
    AttrRef,
    BinOp,
    BoolLit,
    Cmp,
    EdgeAtom,
    Eps,
    Expr,
    FloatLit,
    IntCeilDiv,
    IntFloorDiv,
    IntLit,
    Inverse,
    LogicOp,
    NodeAtom,
    ParamRef,
    Pattern,
    RegAssign,
    RegRef,
    RempQuery,
    Repeat,
    Seq,
    StrLit,
    UnaryOp,
    collect_attrs,
    collect_params,
    collect_regs,
    conjuncts,
    substitute_expr,
)
from .automaton import Automaton, NodeTransition, StepTransition, compile_automaton, unroll_star_free_branches
from .geometry import Geometry, analyze_geometry, cross, _distance_squared
from .gql_iso import compile_iso_gql
from .parser import parse_remp
from .qe import decompose_linear_in_params


BenchmarkTarget = Literal["cypher", "sqlpgq", "sql", "spanner", "iso_gql"]

_EVAL_ROOT = Path(__file__).resolve().parents[2]
_MILLENNIUM_ROOT = Path(os.environ.get("MILLENNIUM_ROOT", str(_EVAL_ROOT.parent / "MillenniumDB")))
_QUERY_SUITE_PATH = Path(
    os.environ.get(
        "MILLENNIUM_QUERY_SUITE",
        str(_MILLENNIUM_ROOT / "evaluation" / "query_suite.py"),
    )
)

SQLPGQ_ADJACENCY_SETUP_SQL = (
    "CREATE OR REPLACE TEMP TABLE temp.main.cpq_millennium_adjacency AS\n"
    "SELECT src, dst, kind FROM GRAPH_TABLE (\n"
    "    cpq_graph MATCH (s:cpq_nodes)-[e:cpq_edges]->(t:cpq_nodes)\n"
    "    COLUMNS (s.id AS src, t.id AS dst, e.kind AS kind)\n"
    ");"
)

_QUERY_SUITE_MOD: Any = None


def _load_query_suite() -> Any:
    global _QUERY_SUITE_MOD
    if _QUERY_SUITE_MOD is not None:
        return _QUERY_SUITE_MOD
    mod_spec = importlib.util.spec_from_file_location("_cpq_remp_query_suite", _QUERY_SUITE_PATH)
    if mod_spec is None or mod_spec.loader is None:
        raise RuntimeError(f"Cannot load authoritative query_suite.py from {_QUERY_SUITE_PATH}")
    mod = importlib.util.module_from_spec(mod_spec)
    sys.modules[mod_spec.name] = mod
    mod_spec.loader.exec_module(mod)
    _QUERY_SUITE_MOD = mod
    return mod


@dataclass(frozen=True)
class BenchmarkTranslation:
    """Compiled benchmark query bundle produced purely from a parsed MQL REMP query."""
    queries: tuple[str, ...]
    setup_sql: str | None
    params: dict[str, Any]
    target: str
    strategy: str
    equivalence_class: str
    bounded_max_hops: int | None
    numeric_mode: str
    source_sha256: str
    caveats: tuple[str, ...]
    numeric_contract: str = "exact_int"


# ---------------------------------------------------------------------------
# 1. Single Source of Truth: build_source_remp
# ---------------------------------------------------------------------------

def build_source_remp(
    spec: Any,
    constraint: str,
    template: int,
    *,
    profile: str = "complex",
    mode: str = "mid",
    start_node: str = "N0",
    scale: int | None = None,
    radius: str | None = None,
    nra_proposal: bool = False,
    center_radius: str | Decimal | None = None,
    trend_epsilon: str | Decimal | None = None,
) -> str:
    """Retrieve the authoritative MQL REMP query from `query_suite.py` and wrap as MATCH."""
    qs = _load_query_suite()
    if isinstance(spec, str):
        aliases = {"soc-pokec": "pokec", "icij-paradise": "paradise"}
        key = aliases.get(spec, spec)
        if key not in qs.QUERY_SPECS:
            raise ValueError(f"Unknown dataset spec: {spec!r}")
        spec = qs.QUERY_SPECS[key]

    if constraint not in (*qs.CONSTRAINT_NAMES, *getattr(qs, "NRA_EXTENSION_CONSTRAINTS", ())):
        raise ValueError(f"Unsupported constraint: {constraint!r}")
    if not isinstance(template, int) or isinstance(template, bool) or not 1 <= template <= 12:
        raise ValueError(f"Template must be an integer in 1..12, got {template!r}")

    integer_mode = constraint in qs.INT_CONSTRAINTS
    effective_scale = scale if scale is not None else (1000 if (integer_mode and spec.name == "telecom") else 1)

    options = {} if radius is None else {"radius": radius}
    if nra_proposal:
        if constraint not in ("D7", "D8", "D9") or radius is not None:
            raise ValueError("The NRA proposal requires D7, D8 or D9 and uses center_radius or trend_epsilon")
        if constraint == "D7" and center_radius is None:
            raise ValueError("Proposal D7 requires center_radius")
        if constraint in ("D8", "D9") and trend_epsilon is None:
            raise ValueError(f"Proposal {constraint} requires trend_epsilon")
        options.update(nra_proposal=True, center_radius=center_radius, trend_epsilon=trend_epsilon)
    elif center_radius is not None or trend_epsilon is not None:
        raise ValueError("center_radius and trend_epsilon require nra_proposal=True")
    tqs = qs.build_constraint_queries(
        spec,
        mode=mode,
        integer_mode=integer_mode,
        constraint_names=(constraint,),
        scale=effective_scale,
        query_profile=profile,
        **options,
    )
    matched = [tq for tq in tqs if tq.template_id == template]
    if len(matched) != 1:
        raise RuntimeError(f"Expected 1 query for ({spec.name}, {constraint}, T{template}), got {len(matched)}")
    return f"MATCH ({start_node}) =[{matched[0].query}]=> (?to) RETURN 1 LIMIT 1"


# ---------------------------------------------------------------------------
# 2. Algebraic Expression Helpers (AST-driven, zero constraint-name logic)
# ---------------------------------------------------------------------------

def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _cypher_literal(value: str) -> str:
    escapes = {"\\": "\\\\", "'": "\\'", "\n": "\\n", "\r": "\\r", "\t": "\\t"}
    return "'" + "".join(escapes.get(ch, ch) for ch in value) + "'"


def _cypher_ident(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def _gql_ident(name: str) -> str:
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        return name
    return "`" + name.replace("`", "``") + "`"


def _fmt_float(val: float) -> str:
    if float(val).is_integer():
        return f"{float(val):.1f}"
    return repr(float(val))


def _as_const_rational(expr: Expr) -> Fraction | None:
    if isinstance(expr, IntLit):
        return Fraction(expr.value)
    if isinstance(expr, FloatLit):
        return Fraction(repr(float(expr.value)))
    if isinstance(expr, UnaryOp):
        inner = _as_const_rational(expr.operand)
        if inner is None:
            return None
        return -inner if expr.op == "-" else (inner if expr.op == "+" else None)
    return None


def _is_zero_expr(expr: Expr) -> bool:
    r = _as_const_rational(expr)
    return r is not None and r == 0


def _add_e(a: Expr, b: Expr) -> Expr:
    if _is_zero_expr(a):
        return b
    if _is_zero_expr(b):
        return a
    return BinOp("+", a, b)


def _sub_e(a: Expr, b: Expr) -> Expr:
    if _is_zero_expr(b):
        return a
    if _is_zero_expr(a):
        return UnaryOp("-", b)
    return BinOp("-", a, b)


def _neg_e(a: Expr) -> Expr:
    if _is_zero_expr(a):
        return IntLit(0)
    if isinstance(a, UnaryOp) and a.op == "-":
        return a.operand
    if isinstance(a, IntLit):
        return IntLit(-a.value)
    if isinstance(a, FloatLit):
        return FloatLit(-a.value)
    return UnaryOp("-", a)


def _scale_e(expr: Expr, factor: Fraction) -> Expr:
    if factor == 1:
        return expr
    if factor == 0:
        return IntLit(0)
    if factor == -1:
        return _neg_e(expr)
    r = _as_const_rational(expr)
    if r is not None:
        prod = r * factor
        if prod.denominator == 1:
            return IntLit(prod.numerator)
        return FloatLit(float(prod))
    if factor.denominator == 1:
        return BinOp("*", IntLit(factor.numerator), expr)
    num = expr if factor.numerator == 1 else (
        _neg_e(expr) if factor.numerator == -1 else BinOp("*", IntLit(factor.numerator), expr)
    )
    return BinOp("/", num, IntLit(factor.denominator))


def _div_bound_expr(rhs: Expr, coeff: Fraction, *, is_lower: bool, is_int: bool) -> Expr:
    """Compute exact `rhs / coeff` (with `ceil`/`floor` in INT mode) for `coeff > 0`."""
    assert coeff > 0
    if coeff == 1:
        return rhs
    if not is_int:
        return _scale_e(rhs, Fraction(1) / coeff)
    # In INT mode: coeff = num / den > 0 => rhs / coeff = (rhs * den) / num
    scaled_num = rhs if coeff.denominator == 1 else _scale_e(rhs, Fraction(coeff.denominator))
    den = IntLit(coeff.numerator)
    if coeff.numerator == 1:
        return scaled_num
    return IntCeilDiv(scaled_num, den) if is_lower else IntFloorDiv(scaled_num, den)


def _split_top_conjuncts(expr: Expr) -> list[Expr]:
    out: list[Expr] = []
    for item in conjuncts(expr):
        if isinstance(item, BoolLit) and item.value:
            continue
        out.append(item)
    return out


def _decompose_symbolic_linear_in_params(expr: Expr) -> tuple[dict[str, Expr], Expr] | None:
    """Decompose `expr` as `sum(coeff_expr[p] * ?p) + rest` where `coeff_expr[p]` & `rest` have no params.

    Returns `None` if `expr` has degree >= 2 in parameters (e.g. `?g * ?g` or `?g * ?t`).
    """
    if isinstance(expr, ParamRef):
        return {expr.name: IntLit(1)}, IntLit(0)
    if not collect_params(expr):
        return {}, expr
    if isinstance(expr, UnaryOp):
        if expr.op not in ("+", "-"):
            return None
        sub = _decompose_symbolic_linear_in_params(expr.operand)
        if sub is None:
            return None
        coeffs, rest = sub
        if expr.op == "+":
            return coeffs, rest
        return {k: _neg_e(v) for k, v in coeffs.items()}, _neg_e(rest)
    if isinstance(expr, BinOp):
        if expr.op in ("+", "-"):
            left = _decompose_symbolic_linear_in_params(expr.left)
            right = _decompose_symbolic_linear_in_params(expr.right)
            if left is None or right is None:
                return None
            lc, lr = left
            rc, rr = right
            out = dict(lc)
            for k, v in rc.items():
                signed_v = v if expr.op == "+" else _neg_e(v)
                out[k] = _add_e(out[k], signed_v) if k in out else signed_v
            rest = _add_e(lr, rr) if expr.op == "+" else _sub_e(lr, rr)
            return out, rest
        if expr.op == "*":
            lp = collect_params(expr.left)
            rp = collect_params(expr.right)
            if lp and rp:
                return None
            if not lp:
                sub = _decompose_symbolic_linear_in_params(expr.right)
                if sub is None:
                    return None
                coeffs, rest = sub
                return (
                    {k: BinOp("*", expr.left, v) if not (isinstance(v, IntLit) and v.value == 1) else expr.left
                     for k, v in coeffs.items()},
                    IntLit(0) if _is_zero_expr(rest) else BinOp("*", expr.left, rest),
                )
            if not rp:
                sub = _decompose_symbolic_linear_in_params(expr.left)
                if sub is None:
                    return None
                coeffs, rest = sub
                return (
                    {k: BinOp("*", v, expr.right) if not (isinstance(v, IntLit) and v.value == 1) else expr.right
                     for k, v in coeffs.items()},
                    IntLit(0) if _is_zero_expr(rest) else BinOp("*", rest, expr.right),
                )
    return None


def _is_unbounded_monomial_lower_bound(cmp: Cmp) -> frozenset[str] | None:
    """Detect `rhs <= ?p * ?p` or `rhs <= ?p * ?q` (or `>=` flipped) where rhs has no params.

    Returns the set of parameters in the monomial if matched, else `None`.
    """
    if cmp.op in ("<=", "<"):
        rhs, lhs = cmp.left, cmp.right
    elif cmp.op in (">=", ">"):
        lhs, rhs = cmp.left, cmp.right
    else:
        return None
    if collect_params(rhs):
        return None
    # Check if lhs is `ParamRef * ParamRef`
    if isinstance(lhs, BinOp) and lhs.op == "*":
        if isinstance(lhs.left, ParamRef) and isinstance(lhs.right, ParamRef):
            return frozenset({lhs.left.name, lhs.right.name})
    return None


def _sign_safe_leq_zero(expr: Expr, *, strict: bool = False) -> Expr:
    """Return a quantifier-free `expr <= 0` (or `expr < 0` when `strict=True`) avoiding 64-bit product overflow."""
    if isinstance(expr, BinOp) and expr.op == "*":
        a, b = expr.left, expr.right
        if a == b:
            # A * A <= 0 <=> A == 0; A * A < 0 is unsatisfiable
            return BoolLit(False) if strict else Cmp("==", a, IntLit(0))
        if strict:
            return LogicOp(
                "or",
                (
                    LogicOp("and", (Cmp("<", a, IntLit(0)), Cmp(">", b, IntLit(0)))),
                    LogicOp("and", (Cmp(">", a, IntLit(0)), Cmp("<", b, IntLit(0)))),
                ),
            )
        return LogicOp(
            "or",
            (
                LogicOp("and", (Cmp("<=", a, IntLit(0)), Cmp(">=", b, IntLit(0)))),
                LogicOp("and", (Cmp(">=", a, IntLit(0)), Cmp("<=", b, IntLit(0)))),
            ),
        )
    if strict:
        if _is_zero_expr(expr):
            return BoolLit(False)
        return Cmp("<", expr, IntLit(0))
    return Cmp("<=", expr, IntLit(0))


@dataclass(frozen=True)
class _GuardExtraction:
    """Extracted quantifier-free guards & parameter bounds for a single transition's pre_guard."""
    non_param_guards: tuple[Expr, ...]
    # For interval_1d:
    p_lowers: tuple[Expr, ...]
    p_uppers: tuple[Expr, ...]
    # For box_2d (u = p1 + p2, v = p1 - p2):
    u_lowers: tuple[Expr, ...]
    u_uppers: tuple[Expr, ...]
    v_lowers: tuple[Expr, ...]
    v_uppers: tuple[Expr, ...]


@dataclass(frozen=True)
class _AutomatonSemantics:
    """Whole-automaton algebraic classification derived purely from the AST/Automaton."""
    is_int: bool
    param_mode: Literal["none", "interval_1d", "box_2d", "eliminated"]
    param_names: tuple[str, ...]
    start_frozen_regs: frozenset[str]
    live_regs: tuple[str, ...]
    reg_alias: dict[str, str]
    attr_order: tuple[str, ...]
    attr_to_col: dict[str, str]
    packed_node_labels: bool
    geometry: Geometry | None = None
    geometry_integer: bool = False


def _collect_pattern_attr_order(pattern: Pattern) -> tuple[str, ...]:
    seen: list[str] = []

    def _visit_expr(e: Expr) -> None:
        if isinstance(e, AttrRef):
            if e.name not in seen:
                seen.append(e.name)
        elif isinstance(e, UnaryOp):
            _visit_expr(e.operand)
        elif isinstance(e, BinOp):
            _visit_expr(e.left)
            _visit_expr(e.right)
        elif isinstance(e, (IntCeilDiv, IntFloorDiv)):
            _visit_expr(e.num)
            _visit_expr(e.den)
        elif isinstance(e, Cmp):
            _visit_expr(e.left)
            _visit_expr(e.right)
        elif isinstance(e, LogicOp):
            for op in e.operands:
                _visit_expr(op)

    def _visit_pat(p: Pattern) -> None:
        if isinstance(p, (NodeAtom, EdgeAtom)):
            for u in p.updates:
                _visit_expr(u.expr)
            _visit_expr(p.guard)
        elif isinstance(p, Seq):
            for it in p.items:
                _visit_pat(it)
        elif isinstance(p, Alt):
            for br in p.branches:
                _visit_pat(br)
        elif isinstance(p, Repeat):
            _visit_pat(p.body)
        elif isinstance(p, Inverse):
            _visit_pat(p.body)

    _visit_pat(pattern)
    return tuple(seen)


def _analyze_automaton_semantics(
    ast: RempQuery,
    auto: Automaton,
    spec: Any = None,
) -> _AutomatonSemantics:
    is_int = ast.theory == "INT"
    attr_order = _collect_pattern_attr_order(ast.pattern)
    if spec is not None:
        attr_to_col = {spec.attr1: "x", spec.attr2: "y"}
    else:
        attr_to_col = {}
        if len(attr_order) >= 1:
            attr_to_col[attr_order[0]] = "x"
        if len(attr_order) >= 2:
            attr_to_col[attr_order[1]] = "y"
        for idx, a in enumerate(attr_order[2:], start=2):
            attr_to_col[a] = f"a{idx}"

    # Determine start-frozen registers (assigned on start, never assigned on any step)
    start_assigned: dict[str, set[Expr]] = {}
    for st in auto.start_transitions:
        for u in st.updates:
            start_assigned.setdefault(u.reg, set()).add(u.expr)
    step_assigned: set[str] = set()
    for step in auto.step_transitions:
        for u in step.node.updates:
            step_assigned.add(u.reg)
        for u in step.edge.updates:
            step_assigned.add(u.reg)

    start_frozen = frozenset(r for r in start_assigned if r not in step_assigned)

    # Deduplicate identical start-frozen registers (e.g. mono0 == r0 == attr1)
    reg_alias: dict[str, str] = {}
    expr_to_canonical: dict[Expr, str] = {}
    for r in sorted(start_frozen):
        exprs = start_assigned[r]
        if len(exprs) == 1:
            ex = next(iter(exprs))
            if ex in expr_to_canonical:
                reg_alias[r] = expr_to_canonical[ex]
            else:
                expr_to_canonical[ex] = r
                reg_alias[r] = r
        else:
            reg_alias[r] = r

    # Collect live registers actually read in any pre_guard or update RHS across steps
    read_regs: set[str] = set()
    for step in auto.step_transitions:
        read_regs.update(collect_regs(step.node.pre_guard))
        read_regs.update(collect_regs(step.edge.pre_guard))
        for u in step.node.updates:
            read_regs.update(collect_regs(u.expr))
        for u in step.edge.updates:
            read_regs.update(collect_regs(u.expr))

    # Transitively keep registers needed to update live registers
    changed = True
    while changed:
        changed = False
        for step in auto.step_transitions:
            for u in step.node.updates:
                if u.reg in read_regs:
                    deps = collect_regs(u.expr)
                    if not deps.issubset(read_regs):
                        read_regs.update(deps)
                        changed = True

    canonical_live = sorted({reg_alias.get(r, r) for r in read_regs})
    # Also ensure every register has an alias entry
    for r in auto.registers:
        reg_alias.setdefault(r, r)

    # Classify parameter structure across all transitions
    param_names = tuple(sorted(auto.parameters))
    geometry = analyze_geometry(auto, _split_top_conjuncts) if not is_int else None
    geometry_integer = False
    if geometry is not None and getattr(spec, "name", None) == "pokec":
        # The verified Pokec REAL snapshot has integral AGE and completion_percentage
        # coordinates in [-128, 128]. Check bounds for every intermediate product.
        if set(geometry.attributes) == {spec.attr1, spec.attr2}:
            delta = 256
            radius = geometry.radius_squared
            eps = geometry.epsilon
            if eps is not None:
                # Bound scaled triple determinants, pair tests and the cross
                # products of normalized D9 interval endpoints. Cypher and
                # Spanner use signed INT64, so use that limit for all targets.
                a = delta // 2
                n, d = eps.numerator, eps.denominator
                geometry_integer = max(
                    2 * delta**2 * d, 2 * n * delta, (a * d + n) * (a * d)
                ) < 2**63
            else:
                geometry_integer = radius is None or (
                    (2 * delta**2)**3 * radius.denominator < 2**63
                    and 4 * radius.numerator * (2 * delta**2)**2 < 2**63
                )
    if geometry_integer:
        geometry = replace(geometry, integer_arithmetic=True)
    if not param_names or geometry is not None:
        param_mode: Literal["none", "interval_1d", "box_2d", "eliminated"] = "none"
    else:
        all_param_cmps: list[Cmp] = []
        for nt in auto.start_transitions:
            for c in _split_top_conjuncts(nt.pre_guard):
                if collect_params(c):
                    if not isinstance(c, Cmp):
                        raise NotImplementedError(
                            f"Unsupported non-comparison parameterized guard in benchmark QE: {c!r}"
                        )
                    all_param_cmps.append(c)
        for st in auto.step_transitions:
            for c in _split_top_conjuncts(st.node.pre_guard):
                if collect_params(c):
                    if not isinstance(c, Cmp):
                        raise NotImplementedError(
                            f"Unsupported non-comparison parameterized guard in benchmark QE: {c!r}"
                        )
                    all_param_cmps.append(c)

        # Check 1D linear interval
        if len(param_names) == 1 and all(
            decompose_linear_in_params(BinOp("-", c.left, c.right)) is not None
            and c.op in ("<=", "<", ">=", ">", "==")
            for c in all_param_cmps
        ):
            param_mode = "interval_1d"
        # Check 2D diagonal box (u = p1 + p2, v = p1 - p2) in REAL
        elif (
            len(param_names) == 2
            and not is_int
            and all(
                (dec := decompose_linear_in_params(BinOp("-", c.left, c.right))) is not None
                and set(dec[0].keys()) == set(param_names)
                and abs(dec[0][param_names[0]]) == abs(dec[0][param_names[1]])
                and c.op in ("<=", "<", ">=", ">")
                for c in all_param_cmps
            )
        ):
            param_mode = "box_2d"
        else:
            # Verify Rule A (unbounded monomial) or Rule B (start-frozen symbolic linear)
            # AND enforce cross-constraint consistency so each parameter has a single
            # consistent unbounded direction / signed symbolic coefficient across all guards.
            rule_a_params: set[str] = set()
            rule_b_signed_coeffs: dict[str, set[Expr]] = {}
            for c in all_param_cmps:
                c_canon = _canonicalize_regs(c, reg_alias)
                assert isinstance(c_canon, Cmp)
                monomial_params = _is_unbounded_monomial_lower_bound(c_canon)
                if monomial_params is not None:
                    rule_a_params.update(monomial_params)
                    continue
                dec = _decompose_symbolic_linear_in_params(BinOp("-", c_canon.left, c_canon.right))
                if dec is not None and c_canon.op in ("<=", "<", ">=", ">"):
                    coeffs, _rest = dec
                    if coeffs and all(
                        not collect_attrs(ce) and collect_regs(ce).issubset(start_frozen)
                        for ce in coeffs.values()
                    ):
                        # Normalize to `sum(signed_coeff[p] * ?p) >= rhs`
                        negate = c_canon.op in ("<=", "<")
                        for pname, ce in coeffs.items():
                            signed_ce = _neg_e(ce) if negate else ce
                            rule_b_signed_coeffs.setdefault(pname, set()).add(signed_ce)
                        continue
                raise NotImplementedError(
                    f"Unsupported parameter constraint structure for params {param_names}; "
                    f"cannot eliminate algebraically."
                )
            overlap = rule_a_params & set(rule_b_signed_coeffs)
            if overlap:
                raise NotImplementedError(
                    f"Parameter(s) {sorted(overlap)} appear in both monomial and symbolic-linear "
                    f"constraints; independent symbolic elimination is unsound."
                )
            for pname, signed_set in sorted(rule_b_signed_coeffs.items()):
                if len(signed_set) > 1:
                    raise NotImplementedError(
                        f"Conflicting or sign-ambiguous symbolic constraints on parameter ?{pname} "
                        f"({len(signed_set)} distinct signed coefficients); independent elimination is unsound."
                    )
            param_mode = "eliminated"

    return _AutomatonSemantics(
        is_int=is_int,
        param_mode=param_mode,
        param_names=param_names,
        start_frozen_regs=start_frozen,
        live_regs=tuple(canonical_live),
        reg_alias=reg_alias,
        attr_order=attr_order,
        attr_to_col=attr_to_col,
        packed_node_labels=getattr(spec, "name", None) == "icij-leak",
        geometry=geometry,
        geometry_integer=geometry_integer,
    )


def _canonicalize_regs(expr: Expr, reg_alias: Mapping[str, str]) -> Expr:
    reg_map = {r: RegRef(canon) for r, canon in reg_alias.items() if r != canon}
    if not reg_map:
        return expr
    return substitute_expr(expr, regs=reg_map)


def _extract_guard(guard: Expr, sem: _AutomatonSemantics) -> _GuardExtraction:
    """Extract quantifier-free guards and parameter bounds from a transition's pre_guard."""
    guard = _canonicalize_regs(guard, sem.reg_alias)
    non_param: list[Expr] = []
    p_lo: list[Expr] = []
    p_hi: list[Expr] = []
    u_lo: list[Expr] = []
    u_hi: list[Expr] = []
    v_lo: list[Expr] = []
    v_hi: list[Expr] = []

    for item in _split_top_conjuncts(guard):
        if not collect_params(item):
            non_param.append(item)
            continue
        if sem.geometry is not None:
            continue
        if not isinstance(item, Cmp):
            non_param.append(item)
            continue

        if sem.param_mode == "interval_1d":
            if not sem.is_int and item.op in ("<", ">"):
                raise NotImplementedError(
                    f"Strict REAL parameter inequality {item.op!r} is not supported in benchmark QE"
                )
            p = sem.param_names[0]
            # Normalize to `left - right op 0`
            dec = decompose_linear_in_params(BinOp("-", item.left, item.right))
            assert dec is not None
            coeffs, rest = dec
            c = coeffs.get(p, Fraction(0))
            if c == 0:
                non_param.append(item)
                continue
            # c * ?p + rest op 0  <=>  c * ?p op -rest
            neg_rest = _neg_e(rest)
            op = item.op
            if c < 0:
                c = -c
                neg_rest = rest
                flip = {"<=": ">=", "<": ">", ">=": "<=", ">": "<", "==": "=="}
                op = flip[op]
            if op in (">=", ">"):
                rhs = _add_e(neg_rest, IntLit(1)) if (op == ">" and sem.is_int) else neg_rest
                p_lo.append(_div_bound_expr(rhs, c, is_lower=True, is_int=sem.is_int))
            elif op in ("<=", "<"):
                rhs = _sub_e(neg_rest, IntLit(1)) if (op == "<" and sem.is_int) else neg_rest
                p_hi.append(_div_bound_expr(rhs, c, is_lower=False, is_int=sem.is_int))
            elif op == "==":
                p_lo.append(_div_bound_expr(neg_rest, c, is_lower=True, is_int=sem.is_int))
                p_hi.append(_div_bound_expr(neg_rest, c, is_lower=False, is_int=sem.is_int))

        elif sem.param_mode == "box_2d":
            if item.op in ("<", ">"):
                raise NotImplementedError(
                    f"Strict REAL parameter inequality {item.op!r} is not supported in benchmark box_2d QE"
                )
            p1, p2 = sem.param_names
            dec = decompose_linear_in_params(BinOp("-", item.left, item.right))
            assert dec is not None
            coeffs, rest = dec
            c1, c2 = coeffs[p1], coeffs[p2]
            # c1 * p1 + c2 * p2 + rest op 0
            neg_rest = _neg_e(rest)
            op = item.op
            if c1 < 0:
                c1, c2 = -c1, -c2
                neg_rest = rest
                flip = {"<=": ">=", "<": ">", ">=": "<=", ">": "<"}
                op = flip[op]
            # Now c1 > 0 and c2 == +c1 (u = p1 + p2) or c2 == -c1 (v = p1 - p2)
            bound = _div_bound_expr(neg_rest, c1, is_lower=(op in (">=", ">")), is_int=False)
            if c2 > 0:
                if op in (">=", ">"):
                    u_lo.append(bound)
                else:
                    u_hi.append(bound)
            else:
                if op in (">=", ">"):
                    v_lo.append(bound)
                else:
                    v_hi.append(bound)

        elif sem.param_mode == "eliminated":
            if not sem.is_int and item.op in ("<", ">"):
                raise NotImplementedError(
                    f"Strict REAL parameter inequality {item.op!r} is not supported in benchmark eliminated QE"
                )
            if _is_unbounded_monomial_lower_bound(item) is not None:
                # Rule A: unconditionally satisfiable (definedness already preserved)
                continue
            dec = _decompose_symbolic_linear_in_params(BinOp("-", item.left, item.right))
            assert dec is not None
            coeffs, rest = dec
            # coeffs * params + rest op 0
            # When all coeff == 0, reduces to `rest op 0` (preserving strict `<`/`>`)
            strict = item.op in ("<", ">")
            if item.op in ("<=", "<"):
                # -sum(coeff_k * ?p_k) >= rest  => when all coeff==0: rest <= 0 (or rest < 0)
                rhs_zero = _sign_safe_leq_zero(rest, strict=strict)
            else:
                # sum(coeff_k * ?p_k) >= -rest  => when all coeff==0: -rest <= 0 (or -rest < 0)
                rhs_zero = _sign_safe_leq_zero(_neg_e(rest), strict=strict)
            nonzero_terms = [Cmp("!=", ce, IntLit(0)) for ce in coeffs.values()]
            non_param.append(LogicOp("or", tuple(nonzero_terms) + (rhs_zero,)))

    return _GuardExtraction(
        non_param_guards=tuple(non_param),
        p_lowers=tuple(p_lo),
        p_uppers=tuple(p_hi),
        u_lowers=tuple(u_lo),
        u_uppers=tuple(u_hi),
        v_lowers=tuple(v_lo),
        v_uppers=tuple(v_hi),
    )


# ---------------------------------------------------------------------------
# 3. Expression Rendering for SQL/DuckDB, Cypher, Spanner, ISO GQL
# ---------------------------------------------------------------------------

def _expr_safe_for_decimal38_15(expr: Expr) -> bool:
    """Return True if `expr` uses only linear/additive arithmetic safe in DuckDB DECIMAL(38, 15)."""
    if isinstance(expr, (BoolLit, StrLit, AttrRef, RegRef)):
        return True
    if isinstance(expr, IntLit):
        return abs(expr.value) < 10**22
    if isinstance(expr, FloatLit):
        return math.isfinite(expr.value) and abs(expr.value) < 1e22
    if isinstance(expr, UnaryOp):
        return _expr_safe_for_decimal38_15(expr.operand)
    if isinstance(expr, BinOp):
        if expr.op in ("+", "-"):
            return _expr_safe_for_decimal38_15(expr.left) and _expr_safe_for_decimal38_15(expr.right)
        if expr.op == "*":
            # Integer constant * DECIMAL(38, 15) preserves scale 15 in DuckDB;
            # non-constant products can double scale to 30 and overflow.
            if isinstance(expr.left, IntLit) and abs(expr.left.value) < 10**6:
                return _expr_safe_for_decimal38_15(expr.right)
            if isinstance(expr.right, IntLit) and abs(expr.right.value) < 10**6:
                return _expr_safe_for_decimal38_15(expr.left)
            return False
        return False
    if isinstance(expr, Cmp):
        return _expr_safe_for_decimal38_15(expr.left) and _expr_safe_for_decimal38_15(expr.right)
    if isinstance(expr, LogicOp):
        return all(_expr_safe_for_decimal38_15(op) for op in expr.operands)
    return False


def _float_to_decimal38_15_sql(v: float) -> str:
    fv = float(v)
    if fv.is_integer() and abs(fv) < 1e22:
        return f"CAST('{int(fv)}' AS DECIMAL(38, 15))"
    return f"CAST('{format(Decimal(str(fv)), 'f')}' AS DECIMAL(38, 15))"


def _double_col_to_decimal38_15_sql(x: str) -> str:
    return (
        f"(CASE WHEN {x} = TRUNC({x}) AND ABS({x}) < 1e22 "
        f"THEN CAST(CAST({x} AS HUGEINT) AS DECIMAL(38, 15)) "
        f"ELSE CAST(CAST(TRUNC({x}) AS HUGEINT) AS DECIMAL(38, 15)) "
        f"+ CAST(CAST(({x}) - TRUNC({x}) AS VARCHAR) AS DECIMAL(38, 15)) END)"
    )


def _render_expr_sql(
    expr: Expr,
    *,
    attr_fn,
    reg_fn,
    is_int: bool,
    real_typ: str = "DOUBLE",
) -> str:
    if isinstance(expr, BoolLit):
        return "TRUE" if expr.value else "FALSE"
    if isinstance(expr, IntLit):
        if is_int:
            return f"CAST({expr.value} AS HUGEINT)"
        if real_typ == "DECIMAL(38, 15)":
            return f"CAST({expr.value} AS DECIMAL(38, 15))"
        return _fmt_float(float(expr.value))
    if isinstance(expr, FloatLit):
        if real_typ == "DECIMAL(38, 15)":
            return _float_to_decimal38_15_sql(expr.value)
        return _fmt_float(expr.value)
    if isinstance(expr, StrLit):
        return _sql_literal(expr.value)
    if isinstance(expr, AttrRef):
        return attr_fn(expr.name)
    if isinstance(expr, RegRef):
        return reg_fn(expr.name)
    if isinstance(expr, UnaryOp):
        inner = _render_expr_sql(expr.operand, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int, real_typ=real_typ)
        if expr.op == "not":
            return f"(NOT ({inner}))"
        return f"({expr.op}({inner}))"
    if isinstance(expr, BinOp):
        if not is_int and real_typ == "DECIMAL(38, 15)" and expr.op == "*":
            if isinstance(expr.left, IntLit):
                r = _render_expr_sql(expr.right, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int, real_typ=real_typ)
                return f"({expr.left.value} * {r})"
            if isinstance(expr.right, IntLit):
                l = _render_expr_sql(expr.left, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int, real_typ=real_typ)
                return f"({l} * {expr.right.value})"
        l = _render_expr_sql(expr.left, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int, real_typ=real_typ)
        r = _render_expr_sql(expr.right, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int, real_typ=real_typ)
        return f"({l} {expr.op} {r})"
    if isinstance(expr, IntFloorDiv):
        n = _render_expr_sql(expr.num, attr_fn=attr_fn, reg_fn=reg_fn, is_int=True)
        d = _render_expr_sql(expr.den, attr_fn=attr_fn, reg_fn=reg_fn, is_int=True)
        return f"(CASE WHEN ({n}) >= 0 OR (({n}) % ({d})) = 0 THEN ({n}) // ({d}) ELSE (({n}) // ({d})) - 1 END)"
    if isinstance(expr, IntCeilDiv):
        n = _render_expr_sql(expr.num, attr_fn=attr_fn, reg_fn=reg_fn, is_int=True)
        d = _render_expr_sql(expr.den, attr_fn=attr_fn, reg_fn=reg_fn, is_int=True)
        return f"(CASE WHEN ({n}) <= 0 OR (({n}) % ({d})) = 0 THEN ({n}) // ({d}) ELSE (({n}) // ({d})) + 1 END)"
    if isinstance(expr, Cmp):
        op = "=" if expr.op == "==" else ("<>" if expr.op == "!=" else expr.op)
        l = _render_expr_sql(expr.left, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int, real_typ=real_typ)
        r = _render_expr_sql(expr.right, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int, real_typ=real_typ)
        return f"({l} {op} {r})"
    if isinstance(expr, LogicOp):
        joiner = " AND " if expr.op == "and" else " OR "
        parts = [_render_expr_sql(op, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int, real_typ=real_typ) for op in expr.operands]
        return "(" + joiner.join(parts) + ")"
    raise TypeError(f"Unsupported SQL expr: {type(expr).__name__}")


def _render_expr_cypher(
    expr: Expr,
    *,
    attr_fn,
    reg_fn,
    is_int: bool,
) -> str:
    if isinstance(expr, BoolLit):
        return "true" if expr.value else "false"
    if isinstance(expr, IntLit):
        return str(expr.value) if is_int else _fmt_float(float(expr.value))
    if isinstance(expr, FloatLit):
        return _fmt_float(expr.value)
    if isinstance(expr, StrLit):
        return _cypher_literal(expr.value)
    if isinstance(expr, AttrRef):
        return attr_fn(expr.name)
    if isinstance(expr, RegRef):
        return reg_fn(expr.name)
    if isinstance(expr, UnaryOp):
        inner = _render_expr_cypher(expr.operand, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int)
        if expr.op == "not":
            return f"(NOT ({inner}))"
        return f"({expr.op}({inner}))"
    if isinstance(expr, BinOp):
        l = _render_expr_cypher(expr.left, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int)
        r = _render_expr_cypher(expr.right, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int)
        return f"({l} {expr.op} {r})"
    if isinstance(expr, IntFloorDiv):
        n = _render_expr_cypher(expr.num, attr_fn=attr_fn, reg_fn=reg_fn, is_int=True)
        d = _render_expr_cypher(expr.den, attr_fn=attr_fn, reg_fn=reg_fn, is_int=True)
        return f"(CASE WHEN ({n}) >= 0 OR (({n}) % ({d})) = 0 THEN ({n}) / ({d}) ELSE (({n}) / ({d})) - 1 END)"
    if isinstance(expr, IntCeilDiv):
        n = _render_expr_cypher(expr.num, attr_fn=attr_fn, reg_fn=reg_fn, is_int=True)
        d = _render_expr_cypher(expr.den, attr_fn=attr_fn, reg_fn=reg_fn, is_int=True)
        return f"(CASE WHEN ({n}) <= 0 OR (({n}) % ({d})) = 0 THEN ({n}) / ({d}) ELSE (({n}) / ({d})) + 1 END)"
    if isinstance(expr, Cmp):
        op = "=" if expr.op == "==" else ("<>" if expr.op == "!=" else expr.op)
        l = _render_expr_cypher(expr.left, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int)
        r = _render_expr_cypher(expr.right, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int)
        return f"({l} {op} {r})"
    if isinstance(expr, LogicOp):
        joiner = " AND " if expr.op == "and" else " OR "
        parts = [_render_expr_cypher(op, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int) for op in expr.operands]
        return "(" + joiner.join(parts) + ")"
    raise TypeError(f"Unsupported Cypher expr: {type(expr).__name__}")


def _render_expr_spanner(
    expr: Expr,
    *,
    attr_fn,
    reg_fn,
    is_int: bool,
) -> str:
    if isinstance(expr, BoolLit):
        return "TRUE" if expr.value else "FALSE"
    if isinstance(expr, IntLit):
        return str(expr.value) if is_int else _fmt_float(float(expr.value))
    if isinstance(expr, FloatLit):
        return _fmt_float(expr.value)
    if isinstance(expr, StrLit):
        return _sql_literal(expr.value)
    if isinstance(expr, AttrRef):
        return attr_fn(expr.name)
    if isinstance(expr, RegRef):
        return reg_fn(expr.name)
    if isinstance(expr, UnaryOp):
        inner = _render_expr_spanner(expr.operand, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int)
        if expr.op == "not":
            return f"(NOT ({inner}))"
        return f"({expr.op}({inner}))"
    if isinstance(expr, BinOp):
        l = _render_expr_spanner(expr.left, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int)
        r = _render_expr_spanner(expr.right, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int)
        return f"({l} {expr.op} {r})"
    if isinstance(expr, IntFloorDiv):
        n = _render_expr_spanner(expr.num, attr_fn=attr_fn, reg_fn=reg_fn, is_int=True)
        d = _render_expr_spanner(expr.den, attr_fn=attr_fn, reg_fn=reg_fn, is_int=True)
        return f"IF(({n}) >= 0 OR MOD(({n}), ({d})) = 0, DIV(({n}), ({d})), DIV(({n}), ({d})) - 1)"
    if isinstance(expr, IntCeilDiv):
        n = _render_expr_spanner(expr.num, attr_fn=attr_fn, reg_fn=reg_fn, is_int=True)
        d = _render_expr_spanner(expr.den, attr_fn=attr_fn, reg_fn=reg_fn, is_int=True)
        return f"IF(({n}) <= 0 OR MOD(({n}), ({d})) = 0, DIV(({n}), ({d})), DIV(({n}), ({d})) + 1)"
    if isinstance(expr, Cmp):
        op = "=" if expr.op == "==" else ("<>" if expr.op == "!=" else expr.op)
        l = _render_expr_spanner(expr.left, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int)
        r = _render_expr_spanner(expr.right, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int)
        return f"({l} {op} {r})"
    if isinstance(expr, LogicOp):
        joiner = " AND " if expr.op == "and" else " OR "
        parts = [_render_expr_spanner(op, attr_fn=attr_fn, reg_fn=reg_fn, is_int=is_int) for op in expr.operands]
        return "(" + joiner.join(parts) + ")"
    raise TypeError(f"Unsupported Spanner expr: {type(expr).__name__}")


# ---------------------------------------------------------------------------
# 4. SQL / SQL-PGQ Compiler (Direct Automaton Fixed-Point `WITH RECURSIVE`)
# ---------------------------------------------------------------------------

def _sql_greatest(items: Sequence[str]) -> str:
    if len(items) == 1:
        return items[0]
    return f"greatest({', '.join(items)})"


def _sql_least(items: Sequence[str]) -> str:
    if len(items) == 1:
        return items[0]
    return f"least({', '.join(items)})"


def _sql_merge_bound(prev_col: str, new_vals: Sequence[str], *, is_lower: bool) -> str:
    if not new_vals:
        return prev_col
    comb = _sql_greatest(new_vals) if is_lower else _sql_least(new_vals)
    fn = "greatest" if is_lower else "least"
    return f"CASE WHEN {prev_col} IS NULL THEN ({comb}) ELSE {fn}({prev_col}, ({comb})) END"


def _sql_ratio_bounds(x: str, y: str, epsilon: Fraction, *, exact: bool) -> tuple[str, str]:
    # Normalize denominator sign before ordering the two numerators. A point
    # with x = 0 leaves the interval unchanged; its guard is checked separately.
    if exact:
        geom_type = "HUGEINT"
        scale = epsilon.denominator
        allowance = str(epsilon.numerator)
    else:
        geom_type = "DOUBLE"
        scale = 1
        try:
            value = float(epsilon)
        except OverflowError as error:
            raise NotImplementedError("Ratio tolerance exceeds binary64 range") from error
        if not math.isfinite(value) or (epsilon and not value):
            raise NotImplementedError("Ratio tolerance exceeds binary64 range")
        allowance = repr(value)
    denominator = f"(abs({x}) * {scale})"
    center = f"(CASE WHEN {x} < 0 THEN -{y} ELSE {y} END) * {scale}"

    def endpoint(op: str) -> str:
        numerator = f"({center} {op} {allowance})"
        if exact:
            divisor = f"gcd({numerator}, {denominator})"
            fraction = f"struct_pack(num := {numerator} // {divisor}, den := {denominator} // {divisor})"
        else:
            fraction = f"struct_pack(num := {numerator}, den := {denominator})"
        return f"(CASE WHEN {x} = 0 THEN NULL::STRUCT(num {geom_type}, den {geom_type}) ELSE {fraction} END)"

    return endpoint("-"), endpoint("+")


def _sql_rational_leq(left: str, right: str) -> str:
    return f"(({left}).num * ({right}).den <= ({right}).num * ({left}).den)"


def _sql_tighten_ratio_bound(old: str, new: str, *, is_lower: bool) -> str:
    keep_old = _sql_rational_leq(new, old) if is_lower else _sql_rational_leq(old, new)
    return f"CASE WHEN {new} IS NULL OR {keep_old} THEN {old} ELSE {new} END"


def _compile_sql_benchmark(
    ast: RempQuery,
    auto: Automaton,
    sem: _AutomatonSemantics,
    *,
    dialect: Literal["sql", "sqlpgq"],
    start_id: str | None,
    register_semantics: Literal["intended", "source"],
    source_sha256: str,
    batch_starts: bool = False,
) -> BenchmarkTranslation:
    # The archived Leaks snapshot packs multiple source labels into a pipe-delimited token.
    labels_sql = "replace(n.labels, ':', '|')" if sem.packed_node_labels else "n.labels"

    # Pre-extract guards to decide whether REAL arithmetic can run in exact DECIMAL(38, 15).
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
    if not sem.is_int:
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
    reg_cast = (
        (lambda e: e)
        if (sem.is_int or register_semantics == "intended")
        else (
            (lambda e: f"CAST(trunc({e}) AS DECIMAL(38, 15))")
            if typ == "DECIMAL(38, 15)"
            else (lambda e: f"CAST(trunc({e}) AS {typ})")
        )
    )

    def attr_sql(name: str) -> str:
        col = sem.attr_to_col[name]
        if typ == "DECIMAL(38, 15)":
            return _double_col_to_decimal38_15_sql(f"n.{col}")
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

    # Determine start literal or parameter
    if start_id is not None:
        start_lit = _sql_literal(str(start_id))
    elif ast.start.kind == "const":
        start_lit = _sql_literal(ast.start.name)
    else:
        start_lit = "?"

    # State columns: node_id, state, live registers, interval bounds
    reg_cols = [f"r_{r}" for r in sem.live_regs]
    bound_cols: list[str] = []
    if sem.param_mode == "interval_1d":
        bound_cols = ["p_lo", "p_hi"]
    elif sem.param_mode == "box_2d":
        bound_cols = ["u_lo", "u_hi", "v_lo", "v_hi"]
    if sem.geometry:
        geom_type = "HUGEINT" if sem.geometry_integer else "DOUBLE"
        geom_x, geom_y = (f"CAST(n.{sem.attr_to_col[name]} AS {geom_type})"
                          for name in sem.geometry.attributes)
        geom_point = f"struct_pack(x := {geom_x}, y := {geom_y})"
        if sem.geometry.kind == "line":
            bound_cols = ["geometry_first", "geometry_direction"]
        elif sem.geometry.kind == "ratio":
            bound_cols = ["ratio_lo", "ratio_hi"]
            assert sem.geometry.epsilon is not None
            ratio_lo, ratio_hi = _sql_ratio_bounds(
                geom_x, geom_y, sem.geometry.epsilon, exact=sem.geometry_integer
            )
        else:
            bound_cols = ["geometry_points"]
    origin_cols = ["start_id"] if batch_starts else []
    all_cols = origin_cols + ["node_id", "state"] + reg_cols + bound_cols

    # Base case(s): one SELECT per start_transition
    base_selects: list[str] = []
    for st, ext in zip(auto.start_transitions, start_exts):
        # Compute initial register values
        upd_map = {sem.reg_alias.get(u.reg, u.reg): u.expr for u in st.updates}
        reg_vals: list[str] = []
        for r in sem.live_regs:
            if r in upd_map:
                rendered = render_sql(upd_map[r])
                reg_vals.append(reg_cast(rendered))
            else:
                reg_vals.append(f"NULL::{typ}")

        where_terms = [] if batch_starts else [f"n.qm_id = {start_lit}"]
        if st.label:
            where_terms.append(f"strpos({labels_sql}, {_sql_literal('|' + st.label + '|')}) > 0")
        where_terms.extend(defined_guards(st.required_properties))
        for g in ext.non_param_guards:
            where_terms.append(render_sql(g))

        bound_vals: list[str] = []
        if sem.param_mode == "interval_1d":
            lo_exprs = [render_sql(e) for e in ext.p_lowers]
            hi_exprs = [render_sql(e) for e in ext.p_uppers]
            lo_s = _sql_greatest(lo_exprs) if lo_exprs else f"NULL::{typ}"
            hi_s = _sql_least(hi_exprs) if hi_exprs else f"NULL::{typ}"
            bound_vals = [lo_s, hi_s]
            if lo_exprs and hi_exprs:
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

        if sem.geometry:
            if sem.geometry.kind == "line":
                bound_vals = [geom_point, f"NULL::STRUCT(x {geom_type}, y {geom_type})"]
            elif sem.geometry.kind == "ratio":
                bound_vals = [ratio_lo, ratio_hi]
                where_terms.append(sem.geometry.single((geom_x, geom_y)))
            else:
                bound_vals = [f"[{geom_point}]"]
        sel_items = (["seed.start_id"] if batch_starts else []) + [
            "n.id", f"{st.dst}::INTEGER", *reg_vals, *bound_vals
        ]
        start_join = (
            "    JOIN temp.main.cpq_verification_starts seed ON seed.start_id = n.qm_id\n"
            if batch_starts else ""
        )
        base_selects.append(
            f"    SELECT {', '.join(sel_items)}\n"
            f"    FROM cpq_nodes n\n"
            f"{start_join}"
            f"    WHERE {' AND '.join(where_terms) or 'TRUE'}"
        )

    # Group step_transitions into distinct transition classes by (required_props, pre_guard, updates)
    tclass_map: dict[tuple, int] = {}
    tclass_defs: list[tuple[frozenset[str], _GuardExtraction, dict[str, Expr]]] = []
    auto_rows: list[str] = []

    for step, ext in zip(auto.step_transitions, step_exts):
        upd_map: dict[str, Expr] = {}
        for u in step.node.updates:
            canon = sem.reg_alias.get(u.reg, u.reg)
            if canon in sem.live_regs:
                upd_map[canon] = _canonicalize_regs(u.expr, sem.reg_alias)
        sig = (
            step.node.required_properties,
            ext,
            tuple(sorted(upd_map.items())),
        )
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
    links_table = "temp.main.cpq_millennium_adjacency" if dialect == "sqlpgq" else "cpq_edges"
    directions = {step.edge.direction for step in auto.step_transitions}
    links_queries = []
    if "out" in directions:
        links_queries.append(f"SELECT src, dst, kind, FALSE AS inverse FROM {links_table}")
    if "in" in directions:
        links_queries.append(f"SELECT dst AS src, src AS dst, kind, TRUE AS inverse FROM {links_table}")
    links_sql = " UNION ALL ".join(links_queries)

    if batch_starts:
        final_select = f"SELECT DISTINCT w.start_id FROM walk w WHERE w.state IN ({accept_list})"
    elif ast.end.kind == "const":
        end_lit = _sql_literal(ast.end.name)
        final_select = (
            "SELECT 1 AS hit FROM walk w\n"
            "JOIN cpq_nodes en ON en.id = w.node_id\n"
            f"WHERE w.state IN ({accept_list}) AND en.qm_id = {end_lit}\n"
            "LIMIT 1"
        )
    else:
        final_select = (
            "SELECT 1 AS hit FROM walk\n"
            f"WHERE state IN ({accept_list})\n"
            "LIMIT 1"
        )

    if not auto_rows:
        # Pure 0-hop automaton
        sql = (
            f"WITH walk({', '.join(all_cols)}) AS (\n"
            + "\n    UNION\n".join(base_selects)
            + f"\n)\n{final_select}"
        )
    else:
        # Build CASE expressions per column over a.tclass
        def _case_by_class(per_class: list[str]) -> str:
            if len(set(per_class)) == 1:
                return per_class[0]
            branches_sql = " ".join(f"WHEN {i} THEN ({val})" for i, val in enumerate(per_class))
            return f"(CASE a.tclass {branches_sql} END)"

        next_reg_exprs: list[str] = []
        for r in sem.live_regs:
            per_c: list[str] = []
            for _props, _ext, upd_map in tclass_defs:
                if r in upd_map:
                    rendered = render_sql(upd_map[r])
                    per_c.append(reg_cast(rendered))
                else:
                    per_c.append(f"w.r_{r}")
            next_reg_exprs.append(_case_by_class(per_c))

        next_bound_exprs: list[str] = []
        step_where_per_class: list[str] = []

        if sem.param_mode == "interval_1d":
            p_lo_c: list[str] = []
            p_hi_c: list[str] = []
            for props, ext, _upd in tclass_defs:
                los = [render_sql(e) for e in ext.p_lowers]
                his = [render_sql(e) for e in ext.p_uppers]
                nlo = _sql_merge_bound("w.p_lo", los, is_lower=True)
                nhi = _sql_merge_bound("w.p_hi", his, is_lower=False)
                p_lo_c.append(nlo)
                p_hi_c.append(nhi)
                terms = defined_guards(props)
                terms.extend(render_sql(g) for g in ext.non_param_guards)
                terms.append(f"(({nlo}) IS NULL OR ({nhi}) IS NULL OR ({nlo}) <= ({nhi}))")
                step_where_per_class.append(" AND ".join(terms) if terms else "TRUE")
            next_bound_exprs = [_case_by_class(p_lo_c), _case_by_class(p_hi_c)]
        elif sem.param_mode == "box_2d":
            ulo_c, uhi_c, vlo_c, vhi_c = [], [], [], []
            for props, ext, _upd in tclass_defs:
                ulos = [render_sql(e) for e in ext.u_lowers]
                uhis = [render_sql(e) for e in ext.u_uppers]
                vlos = [render_sql(e) for e in ext.v_lowers]
                vhis = [render_sql(e) for e in ext.v_uppers]
                nulo = _sql_merge_bound("w.u_lo", ulos, is_lower=True)
                nuhi = _sql_merge_bound("w.u_hi", uhis, is_lower=False)
                nvlo = _sql_merge_bound("w.v_lo", vlos, is_lower=True)
                nvhi = _sql_merge_bound("w.v_hi", vhis, is_lower=False)
                ulo_c.append(nulo)
                uhi_c.append(nuhi)
                vlo_c.append(nvlo)
                vhi_c.append(nvhi)
                terms = defined_guards(props)
                terms.extend(render_sql(g) for g in ext.non_param_guards)
                terms.append(f"(({nulo}) IS NULL OR ({nuhi}) IS NULL OR ({nulo}) <= ({nuhi}))")
                terms.append(f"(({nvlo}) IS NULL OR ({nvhi}) IS NULL OR ({nvlo}) <= ({nvhi}))")
                step_where_per_class.append(" AND ".join(terms) if terms else "TRUE")
            next_bound_exprs = [_case_by_class(ulo_c), _case_by_class(uhi_c), _case_by_class(vlo_c), _case_by_class(vhi_c)]
        else:
            for props, ext, _upd in tclass_defs:
                terms = defined_guards(props)
                terms.extend(render_sql(g) for g in ext.non_param_guards)
                step_where_per_class.append(" AND ".join(terms) if terms else "TRUE")

        if len(step_where_per_class) == 1:
            class_guard_sql = step_where_per_class[0]
        else:
            class_guard_sql = "(" + " OR ".join(
                f"(a.tclass = {i} AND ({cond}))" for i, cond in enumerate(step_where_per_class)
            ) + ")"

        if sem.geometry:
            current_point = (geom_x, geom_y)
            if sem.geometry.kind == "line":
                first = ("w.geometry_first.x", "w.geometry_first.y")
                second = ("w.geometry_direction.x", "w.geometry_direction.y")
                determinant = cross(first, second, current_point)
                geometry_filter = f"(w.geometry_direction IS NULL OR {determinant} = 0)"
                next_bound_exprs = [
                    "w.geometry_first",
                    "CASE WHEN w.geometry_direction IS NOT NULL OR "
                    f"{geom_point} = w.geometry_first THEN w.geometry_direction ELSE {geom_point} END",
                ]
            elif sem.geometry.kind == "ratio":
                # Both the stored and point-local intervals are already
                # nonempty. Only the two cross-interval comparisons remain.
                old_lo_leq_new_hi = _sql_rational_leq("w.ratio_lo", ratio_hi)
                new_lo_leq_old_hi = _sql_rational_leq(ratio_lo, "w.ratio_hi")
                geometry_filter = (
                    f"{sem.geometry.single(current_point)} AND "
                    f"({geom_x} = 0 OR w.ratio_lo IS NULL OR "
                    f"({old_lo_leq_new_hi} AND {new_lo_leq_old_hi}))"
                )
                next_bound_exprs = [
                    _sql_tighten_ratio_bound("w.ratio_lo", ratio_lo, is_lower=True),
                    _sql_tighten_ratio_bound("w.ratio_hi", ratio_hi, is_lower=False),
                ]
            else:
                pair = sem.geometry.pair(("p.x", "p.y"), current_point)
                triple = sem.geometry.triple(("p.x", "p.y"), ("t.x", "t.y"), current_point)
                # Evaluate the tests over the current state's list in place.
                # A correlated relational UNNEST can force the joins to
                # materialize the full adjacency at each recursive step.
                triples = (
                    "list_bool_and(list_transform(w.geometry_points, "
                    f"lambda t: p >= t OR ({triple})))"
                )
                geometry_filter = (
                    "list_bool_and(list_transform(w.geometry_points, "
                    f"lambda p: ({pair}) AND ({triples})))"
                )
                next_bound_exprs = [f"list_sort(list_distinct(list_append(w.geometry_points, {geom_point})))"]
            class_guard_sql = f"({class_guard_sql}) AND ({geometry_filter})"

        next_items = (["w.start_id"] if batch_starts else []) + [
            "n.id", "a.target_state", *next_reg_exprs, *next_bound_exprs
        ]
        # Accepting states can have outgoing transitions (e.g. a+).
        # Keep the entire language in the CTE and project hits only at the end.
        next_select = (
            f"    SELECT {', '.join(next_items)}\n"
            "    FROM walk w\n"
            "    JOIN automaton a ON a.source_state = w.state\n"
            "    JOIN links e ON e.src = w.node_id AND e.kind = a.kind AND e.inverse = a.inverse\n"
            "    JOIN cpq_nodes n ON n.id = e.dst\n"
            f"    WHERE (a.target_label = '' OR strpos({labels_sql}, a.target_label) > 0)\n"
            f"      AND ({class_guard_sql})\n"
        )
        key_clause = ""
        if batch_starts:
            # Add the origin to every recursive key. The anti-join ensures
            # termination under USING KEY even if a candidate was seen earlier.
            key_clause = f" USING KEY ({', '.join(all_cols)})"
            same_state = " AND ".join(
                f"candidate.{col} IS NOT DISTINCT FROM seen.{col}" for col in all_cols
            )
            next_select = (
                f"    (WITH candidates({', '.join(all_cols)}) AS (\n"
                f"{next_select}    )\n"
                "     SELECT DISTINCT candidate.* FROM candidates candidate\n"
                f"     ANTI JOIN recurring.walk seen ON {same_state})\n"
            )
        sql = (
            "WITH RECURSIVE\n"
            f"automaton(source_state, target_state, kind, target_label, tclass, inverse) AS (VALUES\n"
            f"    {',\n    '.join(auto_rows)}\n"
            "),\n"
            f"links AS ({links_sql}),\n"
            f"walk({', '.join(all_cols)}){key_clause} AS (\n"
            + "\n    UNION\n".join(base_selects)
            + "\n    UNION\n"
            + next_select
            + f")\n{final_select}"
        )

    setup_sql = SQLPGQ_ADJACENCY_SETUP_SQL if dialect == "sqlpgq" else None
    caveats_list: list[str] = [
        "Unbounded WALK fixed-point recursion compiled directly from the parsed REMP automaton."
    ]
    if batch_starts:
        caveats_list.append(
            "Verification batching keeps the source ID in each recursive key and returns matching IDs."
        )
    if sem.geometry:
        eq_class = "exact_unbounded" if sem.geometry_integer else "exact_unbounded_float64"
        num_contract = "exact_int128" if sem.geometry_integer else "ieee754_float64"
        caveats_list.append(
            "Geometry uses exact integral arithmetic on the verified Pokec coordinates."
            if sem.geometry_integer else "Geometry is evaluated with binary64 rounding."
        )
    elif sem.is_int:
        eq_class = "exact_unbounded"
        num_contract = "exact_int128"
    elif use_decimal_real:
        eq_class = "exact_unbounded_decimal38_15"
        num_contract = "exact_decimal38_15"
        caveats_list.append(
            "REAL linear arithmetic uses exact fixed-point DECIMAL(38, 15) (exact for values in (-10^23, 10^23) with up to 15 fractional digits)."
        )
    else:
        eq_class = "exact_unbounded_float64"
        num_contract = "ieee754_float64"
        caveats_list.append(
            "REAL arithmetic uses IEEE-754 float64 (DOUBLE); subject to binary64 rounding rather than infinite-precision real arithmetic."
        )
    if not sem.is_int and register_semantics == "source":
        caveats_list.append(
            "Opt-in register_semantics='source' truncates REAL register values to integers, altering semantics relative to MillenniumDB double registers."
        )
    return BenchmarkTranslation(
        queries=(sql,),
        setup_sql=setup_sql,
        params={},
        target=dialect,
        strategy="automaton_recursive_cte_batched_verification" if batch_starts else "automaton_recursive_cte",
        equivalence_class=eq_class,
        bounded_max_hops=None,
        numeric_mode=ast.theory,
        source_sha256=source_sha256,
        caveats=tuple(caveats_list),
        numeric_contract=num_contract,
    )


# ---------------------------------------------------------------------------
# 5. AST Segment-Branch Decomposition (shared by Cypher, Spanner, ISO GQL)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _StepAlt:
    edge: EdgeAtom
    node: NodeAtom


@dataclass(frozen=True)
class _Segment:
    alternatives: tuple[_StepAlt, ...]
    min_reps: int
    max_reps: int | None


@dataclass(frozen=True)
class _SegmentBranch:
    start: NodeAtom
    segments: tuple[_Segment, ...]


def _relationship_pattern(body: str, inverse: bool | None) -> str:
    if inverse is None:
        return f"-[{body}]-"
    return f"<-[{body}]-" if inverse else f"-[{body}]->"


def _segment_direction(segment: _Segment) -> bool | None:
    directions = {alt.edge.inverse for alt in segment.alternatives}
    return next(iter(directions)) if len(directions) == 1 else None


def _as_step_alts(p: Pattern) -> tuple[_StepAlt, ...] | None:
    if isinstance(p, Seq) and len(p.items) == 2 and isinstance(p.items[0], EdgeAtom) and isinstance(p.items[1], NodeAtom):
        return (_StepAlt(p.items[0], p.items[1]),)
    if isinstance(p, Alt):
        out: list[_StepAlt] = []
        for br in p.branches:
            sub = _as_step_alts(br)
            if sub is None:
                return None
            out.extend(sub)
        return tuple(out)
    return None


def _pair_edge_node_items(items: Sequence[Pattern]) -> list[Pattern]:
    out: list[Pattern] = []
    i = 0
    while i < len(items):
        if i + 1 < len(items) and isinstance(items[i], EdgeAtom) and isinstance(items[i + 1], NodeAtom):
            out.append(Seq((items[i], items[i + 1])))
            i += 2
        else:
            out.append(items[i])
            i += 1
    return out


def _assert_homogeneous_segment(seg: _Segment) -> None:
    """Reject segments whose alternatives carry differing node guards/updates instead of silently dropping them."""
    if not seg.alternatives:
        raise ValueError("Empty segment alternatives")
    ref = seg.alternatives[0].node
    for alt in seg.alternatives[1:]:
        if alt.node.guard != ref.guard or alt.node.updates != ref.updates:
            raise NotImplementedError(
                "Segment alternatives with differing node guards or register updates are not supported"
            )


def _validate_supported_benchmark_automaton(auto: Automaton) -> None:
    """Fail fast if the parsed REMP uses features not supported by the benchmark emitter."""
    for step in auto.step_transitions:
        if step.edge.updates:
            raise NotImplementedError(
                "Edge register updates are not supported in compile_benchmark_remp"
            )
        if not (isinstance(step.edge.guard, BoolLit) and step.edge.guard.value):
            raise NotImplementedError(
                "Non-trivial edge guards are not supported in compile_benchmark_remp"
            )


def _decompose_to_segment_branches(pattern: Pattern) -> tuple[_SegmentBranch, ...]:
    """Decompose a flat REMP AST into an exact union of `(start_node, seg_0, ..., seg_{k-1})` branches."""
    def _expand(p: Pattern) -> list[tuple[NodeAtom | _Segment, ...]]:
        if isinstance(p, Eps):
            return [()]
        if isinstance(p, NodeAtom):
            return [(p,)]
        alts = _as_step_alts(p)
        if alts is not None:
            return [(_Segment(alts, 1, 1),)]
        if isinstance(p, Repeat):
            body_alts = _as_step_alts(p.body)
            if body_alts is None:
                raise ValueError(f"Non-flat Repeat body cannot be segment-decomposed: {p}")
            return [(_Segment(body_alts, p.min_reps, p.max_reps),)]
        if isinstance(p, Alt):
            out: list[tuple[NodeAtom | _Segment, ...]] = []
            for br in p.branches:
                out.extend(_expand(br))
            return out
        if isinstance(p, Seq):
            acc: list[tuple[NodeAtom | _Segment, ...]] = [()]
            for item in _pair_edge_node_items(p.items):
                sub = _expand(item)
                acc = [a + s for a in acc for s in sub]
            return acc
        raise ValueError(f"Unsupported pattern node in segment decomposition: {type(p).__name__}")

    raw_branches = _expand(pattern)
    result: list[_SegmentBranch] = []
    for raw in raw_branches:
        if not raw or not isinstance(raw[0], NodeAtom):
            raise ValueError(f"Segment branch does not start with a NodeAtom: {raw}")
        segs = tuple(x for x in raw[1:] if isinstance(x, _Segment))
        if len(segs) != len(raw) - 1:
            raise ValueError(f"Unexpected non-segment item in branch: {raw}")
        result.append(_SegmentBranch(start=raw[0], segments=segs))
    return tuple(result)


def _has_repeated_graph_segment(branches: tuple[_SegmentBranch, ...]) -> bool:
    return any(seg.min_reps != 1 or seg.max_reps != 1 for branch in branches for seg in branch.segments)


def _node_atom_pre_guard(atom: NodeAtom) -> Expr:
    if not atom.updates:
        return atom.guard
    reg_map = {u.reg: u.expr for u in atom.updates}
    return substitute_expr(atom.guard, regs=reg_map)


def _node_atom_req_props(atom: NodeAtom) -> frozenset[str]:
    props = set(collect_attrs(atom.guard))
    for u in atom.updates:
        props.update(collect_attrs(u.expr))
    return frozenset(props)


def _detect_rolling_chain(updates: tuple[RegAssign, ...], reg_alias: Mapping[str, str]) -> dict[str, tuple[str, str]]:
    """Detect rolling register pairs `old = cur, cur = attr` within a segment's updates.

    Returns `{old_canon: (cur_canon, attr_name)}`.
    """
    upd_map = {reg_alias.get(u.reg, u.reg): _canonicalize_regs(u.expr, reg_alias) for u in updates}
    rolling: dict[str, tuple[str, str]] = {}
    for r, rhs in upd_map.items():
        if isinstance(rhs, RegRef):
            src_r = rhs.name
            if src_r in upd_map and isinstance(upd_map[src_r], AttrRef):
                rolling[r] = (src_r, upd_map[src_r].name)
    return rolling


# ---------------------------------------------------------------------------
# 6. Cypher Compiler (Native Neo4j 5.26)
# ---------------------------------------------------------------------------

def _cypher_scalar_extrema(items: Sequence[str], *, high: bool) -> str:
    cmp = ">" if high else "<"
    return (
        f"reduce(m = null, z IN [{', '.join(items)}] | "
        f"CASE WHEN z IS NULL THEN m WHEN m IS NULL OR z {cmp} m THEN z ELSE m END)"
    )


def _cypher_seg_extrema(seg_var: str, elem_expr_fn, *, high: bool) -> str:
    cmp = ">" if high else "<"
    first = elem_expr_fn("0")
    step = elem_expr_fn("j")
    return (
        f"(CASE WHEN size({seg_var}) = 0 THEN null "
        f"ELSE reduce(acc = ({first}), j IN range(1, size({seg_var}) - 1) | "
        f"CASE WHEN ({step}) {cmp} acc THEN ({step}) ELSE acc END) END)"
    )


def _cypher_boolean_queries(queries: list[str]) -> tuple[str, ...]:
    if len(queries) <= 1:
        return tuple(queries)
    # Submit all alternatives together. The client must not choose a prefix.
    body = "\nUNION ALL\n".join(q.removesuffix("\nLIMIT 1") for q in queries)
    return (f"CALL () {{\n{body}\n}}\nRETURN 1 AS hit\nLIMIT 1",)


def _compile_cypher_star_free(
    ast: RempQuery,
    auto: Automaton,
    sem: _AutomatonSemantics,
    *,
    start_id: str | None,
    register_semantics: Literal["intended", "source"],
    source_sha256: str,
) -> BenchmarkTranslation:
    branches = unroll_star_free_branches(auto)
    reg_cast = lambda e: f"toInteger({e})" if (not sem.is_int and register_semantics == "source") else e

    if start_id is not None:
        start_lit = _cypher_literal(str(start_id))
    elif ast.start.kind == "const":
        start_lit = _cypher_literal(ast.start.name)
    else:
        start_lit = "$start_id"

    queries: list[str] = []
    for br in branches:
        lines: list[str] = []
        s_label = f":{_cypher_ident(br.start_node.label)}" if br.start_node.label else ""
        lines.append(f"MATCH (n0{s_label})")
        lines.append(f"WHERE n0.qm_id = {start_lit}")
        for idx, step in enumerate(br.steps, start=1):
            e_type = _cypher_ident(step.edge.label.lstrip(":"))
            n_label = f":{_cypher_ident(step.node.label)}" if step.node.label else ""
            relationship = _relationship_pattern(f":{e_type}", step.edge.direction == "in")
            lines.append(f"MATCH (n{idx - 1}){relationship}(n{idx}{n_label})")

        # Symbolically track registers across concrete nodes n0..nk
        reg_env: dict[str, str] = {}
        terms: list[str] = []
        p_los: list[str] = []
        p_his: list[str] = []
        u_los: list[str] = []
        u_his: list[str] = []
        v_los: list[str] = []
        v_his: list[str] = []

        all_nodes: list[NodeTransition] = [br.start_node] + [st.node for st in br.steps]
        for idx, nt in enumerate(all_nodes):
            nvar = f"n{idx}"

            def attr_fn(name: str, nv=nvar) -> str:
                return f"{nv}.{_cypher_ident(name)}"

            def reg_fn(name: str) -> str:
                return reg_env[sem.reg_alias.get(name, name)]

            for prop in sorted(nt.required_properties):
                ap = attr_fn(prop)
                terms.append(f"{ap} IS NOT NULL")
                if sem.is_int:
                    terms.append(f"{ap} = toInteger({ap})")

            ext = _extract_guard(nt.pre_guard, sem)
            for g in ext.non_param_guards:
                terms.append(_render_expr_cypher(g, attr_fn=attr_fn, reg_fn=reg_fn, is_int=sem.is_int))
            for e in ext.p_lowers:
                p_los.append(_render_expr_cypher(e, attr_fn=attr_fn, reg_fn=reg_fn, is_int=sem.is_int))
            for e in ext.p_uppers:
                p_his.append(_render_expr_cypher(e, attr_fn=attr_fn, reg_fn=reg_fn, is_int=sem.is_int))
            for e in ext.u_lowers:
                u_los.append(_render_expr_cypher(e, attr_fn=attr_fn, reg_fn=reg_fn, is_int=sem.is_int))
            for e in ext.u_uppers:
                u_his.append(_render_expr_cypher(e, attr_fn=attr_fn, reg_fn=reg_fn, is_int=sem.is_int))
            for e in ext.v_lowers:
                v_los.append(_render_expr_cypher(e, attr_fn=attr_fn, reg_fn=reg_fn, is_int=sem.is_int))
            for e in ext.v_uppers:
                v_his.append(_render_expr_cypher(e, attr_fn=attr_fn, reg_fn=reg_fn, is_int=sem.is_int))

            # Simultaneous register update
            new_env = dict(reg_env)
            for u in nt.updates:
                canon = sem.reg_alias.get(u.reg, u.reg)
                rendered = _render_expr_cypher(
                    _canonicalize_regs(u.expr, sem.reg_alias),
                    attr_fn=attr_fn,
                    reg_fn=reg_fn,
                    is_int=sem.is_int,
                )
                new_env[canon] = reg_cast(rendered)
            reg_env = new_env

        if sem.geometry:
            points = []
            for idx in range(len(all_nodes)):
                x, y = (f"n{idx}.{_cypher_ident(name)}" for name in sem.geometry.attributes)
                cast = "toInteger" if sem.geometry_integer else "toFloat"
                points.append((f"{cast}({x})", f"{cast}({y})"))
            terms.extend(f"({predicate})" for predicate in sem.geometry.predicates(points))

        if ast.end.kind == "const":
            end_var = f"n{len(br.steps)}"
            terms.append(f"{end_var}.qm_id = {_cypher_literal(ast.end.name)}")

        if p_los and p_his:
            for lo in p_los:
                for hi in p_his:
                    terms.append(f"({lo}) <= ({hi})")
        if u_los and u_his:
            for lo in u_los:
                for hi in u_his:
                    terms.append(f"({lo}) <= ({hi})")
        if v_los and v_his:
            for lo in v_los:
                for hi in v_his:
                    terms.append(f"({lo}) <= ({hi})")

        if terms:
            if not br.steps:
                lines[-1] = lines[-1] + "\n  AND " + "\n  AND ".join(terms)
            else:
                lines.append("WHERE " + "\n  AND ".join(terms))
        lines.append("RETURN 1 AS hit\nLIMIT 1")
        queries.append("\n".join(lines))

    caveats_list = [
        "Star-free query uses separate single-hop MATCH clauses, preserving exact WALK semantics on Neo4j 5.26.",
    ]
    if not sem.is_int and not sem.geometry_integer:
        caveats_list.append(
            "REAL arithmetic uses Neo4j IEEE-754 float64 (FLOAT); subject to binary64 rounding rather than infinite-precision real arithmetic."
        )
        if register_semantics == "source":
            caveats_list.append(
                "Opt-in register_semantics='source' truncates REAL register values to integers, altering semantics relative to MillenniumDB double registers."
            )
    return BenchmarkTranslation(
        queries=_cypher_boolean_queries(queries),
        setup_sql=None,
        params={},
        target="cypher",
        strategy="star_free_walk_match",
        equivalence_class="exact_unbounded" if sem.is_int or sem.geometry_integer else "exact_unbounded_float64",
        bounded_max_hops=None,
        numeric_mode=ast.theory,
        source_sha256=source_sha256,
        caveats=tuple(caveats_list),
        numeric_contract="exact_int64" if sem.is_int or sem.geometry_integer else "ieee754_float64",
    )


def _compile_cypher_benchmark(
    ast: RempQuery,
    auto: Automaton,
    sem: _AutomatonSemantics,
    *,
    start_id: str | None,
    register_semantics: Literal["intended", "source"],
    source_sha256: str,
) -> BenchmarkTranslation:
    if auto.is_star_free:
        return _compile_cypher_star_free(
            ast, auto, sem,
            start_id=start_id,
            register_semantics=register_semantics,
            source_sha256=source_sha256,
        )

    # Keep the source quantifiers even for Boolean queries with a free endpoint.
    seg_branches = _decompose_to_segment_branches(ast.pattern)
    has_repeat = _has_repeated_graph_segment(seg_branches)
    reg_cast = lambda e: f"toInteger({e})" if (not sem.is_int and register_semantics == "source") else e

    if start_id is not None:
        start_lit = _cypher_literal(str(start_id))
    elif ast.start.kind == "const":
        start_lit = _cypher_literal(ast.start.name)
    else:
        start_lit = "$start_id"

    queries: list[str] = []
    for br in seg_branches:
        s_label = f":{_cypher_ident(br.start.label)}" if br.start.label else ""
        lines: list[str] = [
            f"MATCH (n0{s_label})",
            f"WHERE n0.qm_id = {start_lit}",
        ]
        # Match each segment
        label_guards: list[str] = []
        seg_withs: list[str] = []
        for idx, seg in enumerate(br.segments):
            left = "n0" if idx == 0 else f"end{idx}"
            right = f"end{idx + 1}"
            edge_types = sorted({a.edge.label.lstrip(":") for a in seg.alternatives})
            type_str = "|".join(_cypher_ident(et) for et in edge_types)
            if seg.min_reps == 1 and seg.max_reps == 1:
                quant = ""
            else:
                hi_s = "" if seg.max_reps is None else str(seg.max_reps)
                quant = f"*{seg.min_reps}..{hi_s}"
            direction = _segment_direction(seg)
            relationship = _relationship_pattern(f":{type_str}{quant}", direction)
            lines.append(f"MATCH p{idx}=({left}){relationship}({right})")
            pair_checks = []
            for alt in seg.alternatives:
                ek = _cypher_literal(alt.edge.label.lstrip(":"))
                edge = f"relationships(p{idx})[j - 1]"
                target = f"nodes(p{idx})[j]"
                predicates = [f"type({edge}) = {ek}"]
                if alt.node.label:
                    predicates.append(f"{_cypher_literal(alt.node.label)} IN labels({target})")
                if direction is None:
                    endpoint = "startNode" if alt.edge.inverse else "endNode"
                    predicates.append(f"{endpoint}({edge}) = {target}")
                pair_checks.append("(" + " AND ".join(predicates) + ")")
            label_guards.append(f"all(j IN range(1, length(p{idx})) WHERE {' OR '.join(pair_checks)})")
            seg_withs.append(f"nodes(p{idx})[1..] AS seg{idx}")

        if ast.end.kind == "const":
            end_lit = _cypher_literal(ast.end.name)
            if br.segments:
                label_guards.append(f"end{len(br.segments)}.qm_id = {end_lit}")
            else:
                lines[-1] = lines[-1] + f" AND n0.qm_id = {end_lit}"

        if label_guards:
            lines.append("WHERE " + " AND ".join(label_guards))
            lines.append("WITH n0, " + ", ".join(seg_withs))

        # Track register expressions through start and each segment
        reg_env: dict[str, str] = {}
        terms: list[str] = []
        p_los: list[str] = []
        p_his: list[str] = []
        u_los: list[str] = []
        u_his: list[str] = []
        v_los: list[str] = []
        v_his: list[str] = []

        # Start node
        def start_attr(name: str) -> str:
            return f"n0.{_cypher_ident(name)}"

        def cur_reg(name: str) -> str:
            return reg_env[sem.reg_alias.get(name, name)]

        for prop in sorted(_node_atom_req_props(br.start)):
            ap = start_attr(prop)
            terms.append(f"{ap} IS NOT NULL")
            if sem.is_int:
                terms.append(f"{ap} = toInteger({ap})")

        s_ext = _extract_guard(_node_atom_pre_guard(br.start), sem)
        for g in s_ext.non_param_guards:
            terms.append(_render_expr_cypher(g, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.p_lowers:
            p_los.append(_render_expr_cypher(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.p_uppers:
            p_his.append(_render_expr_cypher(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.u_lowers:
            u_los.append(_render_expr_cypher(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.u_uppers:
            u_his.append(_render_expr_cypher(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.v_lowers:
            v_los.append(_render_expr_cypher(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.v_uppers:
            v_his.append(_render_expr_cypher(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))

        for u in br.start.updates:
            canon = sem.reg_alias.get(u.reg, u.reg)
            rendered = _render_expr_cypher(
                _canonicalize_regs(u.expr, sem.reg_alias),
                attr_fn=start_attr,
                reg_fn=cur_reg,
                is_int=sem.is_int,
            )
            reg_env[canon] = reg_cast(rendered)

        if sem.geometry:
            if sem.geometry.kind == "ratio":
                x, y = map(start_attr, sem.geometry.attributes)
                cast = "toInteger" if sem.geometry_integer else "toFloat"
                terms.append(f"({sem.geometry.single((f'{cast}({x})', f'{cast}({y})'))})")
            # Start-node conditions can be evaluated before expanding any path.
            if terms:
                lines[1] += "\n  AND " + "\n  AND ".join(terms)
                terms.clear()

        # Process each segment
        for idx, seg in enumerate(br.segments):
            _assert_homogeneous_segment(seg)
            seg_var = f"seg{idx}"
            # Representative node atom (all alternatives in a segment share guard/updates)
            rep_node = seg.alternatives[0].node
            req_props = set()
            for alt in seg.alternatives:
                req_props.update(_node_atom_req_props(alt.node))

            for prop in sorted(req_props):
                ap = f"v.{_cypher_ident(prop)}"
                terms.append(f"all(v IN {seg_var} WHERE {ap} IS NOT NULL)")
                if sem.is_int:
                    terms.append(f"all(v IN {seg_var} WHERE {ap} = toInteger({ap}))")

            rolling = _detect_rolling_chain(rep_node.updates, sem.reg_alias)
            upd_map = {
                sem.reg_alias.get(u.reg, u.reg): _canonicalize_regs(u.expr, sem.reg_alias)
                for u in rep_node.updates
            }
            pre_reg_env = dict(reg_env)

            def make_elem_fns(j_expr: str, sv=seg_var, pre_env=pre_reg_env, roll=rolling, umap=upd_map):
                def _attr(name: str) -> str:
                    return f"{sv}[{j_expr}].{_cypher_ident(name)}"

                def _reg(name: str) -> str:
                    canon = sem.reg_alias.get(name, name)
                    if canon in roll:
                        cur_r, cur_attr = roll[canon]
                        if j_expr == "0":
                            return pre_env[cur_r]
                        return f"(CASE WHEN {j_expr} = 0 THEN ({pre_env[cur_r]}) ELSE ({reg_cast(f'{sv}[{j_expr} - 1].{_cypher_ident(cur_attr)}')}) END)"
                    if canon in umap and isinstance(umap[canon], AttrRef):
                        # Pre-update read of a directly-updated register (e.g. `cur` in `old = cur, cur = attr`)
                        if j_expr == "0":
                            return pre_env[canon]
                        a_name = umap[canon].name
                        return f"(CASE WHEN {j_expr} = 0 THEN ({pre_env[canon]}) ELSE ({reg_cast(f'{sv}[{j_expr} - 1].{_cypher_ident(a_name)}')}) END)"
                    return pre_env[canon]

                return _attr, _reg

            ext = _extract_guard(_node_atom_pre_guard(rep_node), sem)
            if (
                idx == 0
                and sem.geometry
                and sem.geometry.kind in ("disk", "trend", "ratio")
                and (seg.min_reps != 1 or seg.max_reps != 1)
            ):
                # The start MATCH supplies n0 to each iteration. A register
                # still referenced after update substitution can be pushed
                # into the hop only if the segment never updates that register.
                repeated_checks = [f"geom_to.{_cypher_ident(prop)} IS NOT NULL" for prop in sorted(req_props)]
                geom_cast = "toInteger" if sem.geometry_integer else "toFloat"
                a, b = map(_cypher_ident, sem.geometry.attributes)
                start_point = (f"{geom_cast}(n0.{a})", f"{geom_cast}(n0.{b})")
                step_point = (f"{geom_cast}(geom_to.{a})", f"{geom_cast}(geom_to.{b})")
                repeated_checks.append(sem.geometry.pair(start_point, step_point))
                if sem.geometry.kind == "ratio":
                    repeated_checks.append(sem.geometry.single(step_point))
                for guard in ext.non_param_guards:
                    reads = set(collect_regs(guard))
                    if reads.isdisjoint(upd_map) and reads.issubset(pre_reg_env):
                        repeated_checks.append(_render_expr_cypher(
                            guard,
                            attr_fn=lambda p: f"geom_to.{_cypher_ident(p)}",
                            reg_fn=pre_reg_env.__getitem__,
                            is_int=sem.is_int,
                        ))
                labels = {alt.node.label for alt in seg.alternatives}
                node_label = f":{_cypher_ident(rep_node.label)}" if len(labels) == 1 and rep_node.label else ""
                kinds = sorted({alt.edge.label.lstrip(":") for alt in seg.alternatives})
                types = "|".join(_cypher_ident(k) for k in kinds)
                edge = _relationship_pattern(f":{types}", _segment_direction(seg))
                predicate = " AND ".join(f"({test})" for test in repeated_checks)
                hi = "" if seg.max_reps is None else str(seg.max_reps)
                lines[idx + 2] = (
                    f"MATCH p{idx}=(n0) ((geom_from){edge}(geom_to{node_label}) WHERE {predicate})"
                    f"{{{seg.min_reps},{hi}}} (end{idx + 1})"
                )
            if ext.non_param_guards:
                af, rf = make_elem_fns("j")
                g_strs = [_render_expr_cypher(g, attr_fn=af, reg_fn=rf, is_int=sem.is_int) for g in ext.non_param_guards]
                terms.append(f"all(j IN range(0, size({seg_var}) - 1) WHERE {' AND '.join(g_strs)})")

            for e in ext.p_lowers:
                p_los.append(_cypher_seg_extrema(
                    seg_var,
                    lambda j, expr=e, mf=make_elem_fns: _render_expr_cypher(expr, attr_fn=mf(j)[0], reg_fn=mf(j)[1], is_int=sem.is_int),
                    high=True,
                ))
            for e in ext.p_uppers:
                p_his.append(_cypher_seg_extrema(
                    seg_var,
                    lambda j, expr=e, mf=make_elem_fns: _render_expr_cypher(expr, attr_fn=mf(j)[0], reg_fn=mf(j)[1], is_int=sem.is_int),
                    high=False,
                ))
            for e in ext.u_lowers:
                u_los.append(_cypher_seg_extrema(
                    seg_var,
                    lambda j, expr=e, mf=make_elem_fns: _render_expr_cypher(expr, attr_fn=mf(j)[0], reg_fn=mf(j)[1], is_int=sem.is_int),
                    high=True,
                ))
            for e in ext.u_uppers:
                u_his.append(_cypher_seg_extrema(
                    seg_var,
                    lambda j, expr=e, mf=make_elem_fns: _render_expr_cypher(expr, attr_fn=mf(j)[0], reg_fn=mf(j)[1], is_int=sem.is_int),
                    high=False,
                ))
            for e in ext.v_lowers:
                v_los.append(_cypher_seg_extrema(
                    seg_var,
                    lambda j, expr=e, mf=make_elem_fns: _render_expr_cypher(expr, attr_fn=mf(j)[0], reg_fn=mf(j)[1], is_int=sem.is_int),
                    high=True,
                ))
            for e in ext.v_uppers:
                v_his.append(_cypher_seg_extrema(
                    seg_var,
                    lambda j, expr=e, mf=make_elem_fns: _render_expr_cypher(expr, attr_fn=mf(j)[0], reg_fn=mf(j)[1], is_int=sem.is_int),
                    high=False,
                ))

            # Advance register environment past seg_var
            new_env = dict(pre_reg_env)
            for canon, rhs in upd_map.items():
                if isinstance(rhs, AttrRef):
                    last_val = reg_cast(f"last({seg_var}).{_cypher_ident(rhs.name)}")
                    new_env[canon] = f"(CASE WHEN size({seg_var}) > 0 THEN ({last_val}) ELSE ({pre_reg_env[canon]}) END)"
                elif canon in rolling:
                    cur_r, cur_attr = rolling[canon]
                    prev_val = reg_cast(f"{seg_var}[size({seg_var}) - 2].{_cypher_ident(cur_attr)}")
                    new_env[canon] = (
                        f"(CASE WHEN size({seg_var}) >= 2 THEN ({prev_val}) "
                        f"WHEN size({seg_var}) = 1 THEN ({pre_reg_env[cur_r]}) "
                        f"ELSE ({pre_reg_env[canon]}) END)"
                    )
            reg_env = new_env

        if p_los and p_his:
            glo = _cypher_scalar_extrema(p_los, high=True)
            ghi = _cypher_scalar_extrema(p_his, high=False)
            terms.append(f"(({glo}) IS NULL OR ({ghi}) IS NULL OR ({glo}) <= ({ghi}))")
        if u_los and u_his:
            glo = _cypher_scalar_extrema(u_los, high=True)
            ghi = _cypher_scalar_extrema(u_his, high=False)
            terms.append(f"(({glo}) IS NULL OR ({ghi}) IS NULL OR ({glo}) <= ({ghi}))")
        if v_los and v_his:
            glo = _cypher_scalar_extrema(v_los, high=True)
            ghi = _cypher_scalar_extrema(v_his, high=False)
            terms.append(f"(({glo}) IS NULL OR ({ghi}) IS NULL OR ({glo}) <= ({ghi}))")

        if sem.geometry:
            def coords(node: str) -> str:
                fields = [f"{node}.{_cypher_ident(name)}" for name in sem.geometry.attributes]
                cast = "toInteger" if sem.geometry_integer else "toFloat"
                fields = [f"{cast}({value})" for value in fields]
                return f"[{', '.join(fields)}]"

            point_list = " + ".join(
                [f"[{coords('n0')}]"]
                + [f"[node IN seg{idx} | {coords('node')}]" for idx in range(len(br.segments))]
            )
            geom = sem.geometry.path_predicate(
                "size(points)",
                lambda i: (f"points[{i}][0]", f"points[{i}][1]"),
                lambda v, start, size, predicate: f"all({v} IN range({start}, {size} - 1) WHERE {predicate})",
            )
            terms.append(f"all(points IN [{point_list}] WHERE {geom})")

        if terms:
            if not label_guards:
                lines[-1] = lines[-1] + "\n  AND " + "\n  AND ".join(terms)
            else:
                lines.append("WHERE " + "\n  AND ".join(terms))
        lines.append("RETURN 1 AS hit\nLIMIT 1")
        queries.append("\n".join(lines))

    caveats_list = [(
        "Unbounded variable-length MATCH segments use Neo4j 5.26 per-segment TRAIL semantics; "
        "edges may repeat across distinct segments but not within a single variable-length segment."
        if has_repeat else
        "Each branch uses single-hop MATCH clauses and preserves Boolean WALK semantics."
    )]
    if not sem.is_int and not sem.geometry_integer:
        caveats_list.append(
            "REAL arithmetic uses Neo4j IEEE-754 float64 (FLOAT); subject to binary64 rounding rather than infinite-precision real arithmetic."
        )
        if register_semantics == "source":
            caveats_list.append(
                "Opt-in register_semantics='source' truncates REAL register values to integers, altering semantics relative to MillenniumDB double registers."
            )
    equivalence_class = "conditional_unbounded" if has_repeat else "exact_unbounded"
    if not sem.is_int and not sem.geometry_integer:
        equivalence_class += "_float64"
    return BenchmarkTranslation(
        queries=_cypher_boolean_queries(queries),
        setup_sql=None,
        params={},
        target="cypher",
        strategy="segment_trail_match" if has_repeat else "star_free_walk_match",
        equivalence_class=equivalence_class,
        bounded_max_hops=None,
        numeric_mode=ast.theory,
        source_sha256=source_sha256,
        caveats=tuple(caveats_list),
        numeric_contract="exact_int64" if sem.is_int or sem.geometry_integer else "ieee754_float64",
    )


# ---------------------------------------------------------------------------
# 7. Spanner GQL Compiler (Native Spanner Omni `GRAPH cpq_graph MATCH ANY`)
# ---------------------------------------------------------------------------

def _spanner_greatest(items: Sequence[str]) -> str:
    if len(items) == 1:
        return items[0]
    return f"GREATEST({', '.join(items)})"


def _spanner_least(items: Sequence[str]) -> str:
    if len(items) == 1:
        return items[0]
    return f"LEAST({', '.join(items)})"


def _expand_nonempty_segment_branches(branches: tuple[_SegmentBranch, ...]) -> list[_SegmentBranch]:
    """Split every segment with `min_reps == 0` into {omitted, min_reps=1} for Spanner QPP `{1,N}`."""
    out: list[_SegmentBranch] = []
    seen: set[_SegmentBranch] = set()
    for br in branches:
        choices: list[list[_Segment | None]] = []
        for seg in br.segments:
            if seg.min_reps == 0:
                nonempty = _Segment(seg.alternatives, 1, seg.max_reps)
                choices.append([None, nonempty])
            else:
                choices.append([seg])
        for combo in itertools.product(*choices):
            kept = tuple(s for s in combo if s is not None)
            cand = _SegmentBranch(start=br.start, segments=kept)
            if cand not in seen:
                seen.add(cand)
                out.append(cand)
    return out


def _spanner_disk_predicate(geometry: Geometry, points: list[tuple[str, str]]) -> str:
    """Share the coordinate casts, distances and areas inside one fixed path.

    Inlining every occurrence in every triple exceeds Omni's 1000-function
    limit for a disjunction of optional steps. Both bindings are singletons.
    """
    assert geometry.radius_squared is not None
    indices = range(len(points))
    coordinates = ", ".join(f"{x} AS x{i}, {y} AS y{i}" for i, (x, y) in enumerate(points))
    refs = [(f"pt.x{i}", f"pt.y{i}") for i in indices]
    fields, checks = [], []
    bound = 4 * geometry.radius_squared
    for i, j in itertools.combinations(indices, 2):
        fields.append(f"{_distance_squared(refs[i], refs[j])} AS d{i}_{j}")
        checks.append(geometry._scaled_bound(f"tri.d{i}_{j}", bound, "1"))
    for i, j, k in itertools.combinations(indices, 3):
        area = f"area{i}_{j}_{k}"
        fields.append(f"{cross(refs[i], refs[j], refs[k])} AS {area}")
        a, b, c = f"tri.d{i}_{j}", f"tri.d{j}_{k}", f"tri.d{i}_{k}"
        radius = geometry._scaled_bound(f"{a} * {b} * {c}", bound, f"tri.{area} * tri.{area}")
        checks.append(f"({a} >= {b} + {c} OR {b} >= {a} + {c} OR {c} >= {a} + {b} OR {radius})")
    return (
        f"ARRAY_LENGTH(ARRAY_FILTER([STRUCT({coordinates})], pt -> "
        f"ARRAY_LENGTH(ARRAY_FILTER([STRUCT({', '.join(fields)})], tri -> "
        f"{' AND '.join(checks)})) = 1)) = 1"
    )


def _compile_spanner_benchmark(
    ast: RempQuery,
    auto: Automaton,
    sem: _AutomatonSemantics,
    *,
    start_id: str | None,
    spanner_max_hops: int,
    register_semantics: Literal["intended", "source"],
    source_sha256: str,
) -> BenchmarkTranslation:
    if not isinstance(spanner_max_hops, int) or isinstance(spanner_max_hops, bool) or not 1 <= spanner_max_hops <= 100:
        raise ValueError("spanner_max_hops must be an integer in 1..100")

    # Keep every REMP alternative. A nullable segment contributes both its
    # empty case and its full nonempty range, even with RETURN 1 LIMIT 1.
    seg_branches = _expand_nonempty_segment_branches(_decompose_to_segment_branches(ast.pattern))
    reg_cast = lambda e: f"CAST({e} AS INT64)" if (not sem.is_int and register_semantics == "source") else e

    def label_predicate(node: str, label: str) -> str:
        # Spanner imports a lowercase label property, retaining the separator
        # between source labels for the Leaks graph.
        if sem.packed_node_labels:
            literal = _sql_literal(f":{label.lower()}:")
            return f"STRPOS(CONCAT(':', {node}.label, ':'), {literal}) > 0"
        return f"{node}.label = {_sql_literal(label.lower())}"

    def coords(node: str) -> tuple[str, str]:
        assert sem.geometry is not None
        typ = "INT64" if sem.geometry_integer else "FLOAT64"
        a, b = sem.geometry.attributes
        return (f"CAST({node}.{sem.attr_to_col[a]} AS {typ})",
                f"CAST({node}.{sem.attr_to_col[b]} AS {typ})")

    if start_id is not None:
        start_lit = _sql_literal(str(start_id))
    elif ast.start.kind == "const":
        start_lit = _sql_literal(ast.start.name)
    else:
        start_lit = "@start_id"

    def initial_repeat_filter(branch: _SegmentBranch, seg: _Segment, node: str) -> str:
        assert sem.geometry is not None
        rep = seg.alternatives[0].node
        _assert_homogeneous_segment(seg)
        updated = {sem.reg_alias.get(u.reg, u.reg) for u in rep.updates}
        start_values = {
            sem.reg_alias.get(u.reg, u.reg): u.expr
            for u in branch.start.updates
            if not collect_regs(u.expr) and not collect_params(u.expr)
        }
        frozen_guards = []
        attrs = set(sem.geometry.attributes)
        for guard in _extract_guard(_node_atom_pre_guard(rep), sem).non_param_guards:
            reads = set(collect_regs(guard))
            if reads.isdisjoint(updated) and reads.issubset(start_values):
                frozen_guards.append(guard)
                for reg in reads:
                    attrs.update(collect_attrs(start_values[reg]))

        # A quantified Spanner subpath cannot see the outer node variable s.
        # Read each needed attribute once by the benchmark's unique qm_id and
        # bind the resulting start values inside this subpath's node predicate.
        columns = sorted({sem.attr_to_col[attr] for attr in attrs})
        lookups = ", ".join(
            f"(SELECT {col} FROM cpq_nodes WHERE qm_id = {start_lit}) AS {col}"
            for col in columns
        )

        def start_attr(attr: str) -> str:
            return f"geom_start.{sem.attr_to_col[attr]}"

        def start_reg(reg: str) -> str:
            return reg_cast(_render_expr_spanner(
                start_values[reg], attr_fn=start_attr, reg_fn=start_reg, is_int=sem.is_int
            ))

        start_point = coords("geom_start")
        current_point = coords(node)
        constraints = [sem.geometry.pair(start_point, current_point)]
        if sem.geometry.kind == "ratio":
            constraints.append(sem.geometry.single(start_point))
        constraints.extend(
            _render_expr_spanner(
                guard, attr_fn=lambda a: f"{node}.{sem.attr_to_col[a]}",
                reg_fn=start_reg, is_int=sem.is_int,
            )
            for guard in frozen_guards
        )
        guard = " AND ".join(f"({condition})" for condition in constraints)
        return (
            f"ARRAY_LENGTH(ARRAY_FILTER([STRUCT({lookups})], "
            f"geom_start -> NOT IFNULL(({guard}), FALSE))) = 0"
        )

    matches: list[str] = []
    for br in seg_branches:
        # Build MATCH ANY path pattern
        if not br.segments:
            match_pat = "(s)"
        else:
            pieces = ["(s)"]
            for idx, seg in enumerate(br.segments):
                end_node = "t" if idx == len(br.segments) - 1 else f"m{idx + 1}"
                direction = _segment_direction(seg)
                edge_var = f"e{idx}"
                relationship = _relationship_pattern(edge_var, direction)
                if seg.min_reps == 1 and seg.max_reps == 1:
                    pieces.append(f"{relationship}({end_node})")
                else:
                    hi = spanner_max_hops if seg.max_reps is None else min(seg.max_reps, spanner_max_hops)
                    u, v = f"u{idx}", f"v{idx}"
                    destination = v
                    pair_guard = ""
                    if sem.geometry and sem.geometry.kind in ("disk", "trend", "ratio"):
                        # These tests are necessary for the complete walk and
                        # mention only the singleton variables of this hop.
                        kinds = sorted({alt.edge.label.lstrip(":").lower() for alt in seg.alternatives})
                        if len(kinds) == 1:
                            edge_filter = f"{edge_var}.kind = {_sql_literal(kinds[0])}"
                        else:
                            edge_filter = f"{edge_var}.kind IN ({', '.join(map(_sql_literal, kinds))})"
                        relationship = _relationship_pattern(f"{edge_var} WHERE {edge_filter}", direction)
                        props = sorted({p for alt in seg.alternatives for p in _node_atom_req_props(alt.node)})
                        node_tests = [f"{v}.{sem.attr_to_col[prop]} IS NOT NULL" for prop in props]
                        labels = {alt.node.label for alt in seg.alternatives}
                        if None not in labels:
                            node_tests.append("(" + " OR ".join(label_predicate(v, label) for label in sorted(labels)) + ")")
                        if sem.geometry.kind == "ratio":
                            node_tests.append(f"({sem.geometry.single(coords(v))})")
                        if idx == 0:
                            node_tests.append(initial_repeat_filter(br, seg, v))
                        destination += " WHERE " + " AND ".join(node_tests)
                        pair_guard = f" WHERE ({sem.geometry.pair(coords(u), coords(v))})"
                    pieces.append(
                        f"(({u}){relationship}({destination}){pair_guard})"
                        f"{{{seg.min_reps},{hi}}}({end_node})"
                    )
            match_pat = "(" + "".join(pieces) + ")"

        where_terms: list[str] = [f"s.qm_id = {start_lit}"]
        if ast.end.kind == "const":
            end_var = "t" if br.segments else "s"
            where_terms.append(f"{end_var}.qm_id = {_sql_literal(ast.end.name)}")
        if br.start.label:
            where_terms.append(label_predicate("s", br.start.label))

        reg_env: dict[str, str] = {}
        p_los: list[str] = []
        p_his: list[str] = []
        u_los: list[str] = []
        u_his: list[str] = []
        v_los: list[str] = []
        v_his: list[str] = []

        def start_attr(name: str) -> str:
            return f"s.{sem.attr_to_col[name]}"

        def cur_reg(name: str) -> str:
            return reg_env[sem.reg_alias.get(name, name)]

        for prop in sorted(_node_atom_req_props(br.start)):
            ap = start_attr(prop)
            where_terms.append(f"{ap} IS NOT NULL")

        s_ext = _extract_guard(_node_atom_pre_guard(br.start), sem)
        for g in s_ext.non_param_guards:
            where_terms.append(_render_expr_spanner(g, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.p_lowers:
            p_los.append(_render_expr_spanner(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.p_uppers:
            p_his.append(_render_expr_spanner(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.u_lowers:
            u_los.append(_render_expr_spanner(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.u_uppers:
            u_his.append(_render_expr_spanner(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.v_lowers:
            v_los.append(_render_expr_spanner(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.v_uppers:
            v_his.append(_render_expr_spanner(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))

        for u in br.start.updates:
            canon = sem.reg_alias.get(u.reg, u.reg)
            rendered = _render_expr_spanner(
                _canonicalize_regs(u.expr, sem.reg_alias),
                attr_fn=start_attr,
                reg_fn=cur_reg,
                is_int=sem.is_int,
            )
            reg_env[canon] = reg_cast(rendered)

        for idx, seg in enumerate(br.segments):
            _assert_homogeneous_segment(seg)
            is_single = seg.min_reps == 1 and seg.max_reps == 1
            end_node = "t" if idx == len(br.segments) - 1 else f"m{idx + 1}"
            rep_node = seg.alternatives[0].node
            req_props = set()
            for alt in seg.alternatives:
                req_props.update(_node_atom_req_props(alt.node))

            rolling = _detect_rolling_chain(rep_node.updates, sem.reg_alias)
            upd_map = {
                sem.reg_alias.get(u.reg, u.reg): _canonicalize_regs(u.expr, sem.reg_alias)
                for u in rep_node.updates
            }
            pre_reg_env = dict(reg_env)
            ext = _extract_guard(_node_atom_pre_guard(rep_node), sem)
            mixed_direction = _segment_direction(seg) is None

            def pair_predicate(alt: _StepAlt, edge: str, target: str) -> str:
                predicates = [f"{edge}.kind = {_sql_literal(alt.edge.label.lstrip(':').lower())}"]
                if alt.node.label:
                    predicates.append(label_predicate(target, alt.node.label))
                if mixed_direction:
                    endpoint = "src" if alt.edge.inverse else "dst"
                    predicates.append(f"{edge}.{endpoint} = {target}.id")
                return "(" + " AND ".join(predicates) + ")"

            if is_single:
                pair_checks = [pair_predicate(alt, f"e{idx}", end_node) for alt in seg.alternatives]
                where_terms.append("(" + " OR ".join(pair_checks) + ")")

                def s_attr(name: str, en=end_node) -> str:
                    return f"{en}.{sem.attr_to_col[name]}"

                def s_reg(name: str, pe=pre_reg_env) -> str:
                    return pe[sem.reg_alias.get(name, name)]

                for prop in sorted(req_props):
                    where_terms.append(f"{s_attr(prop)} IS NOT NULL")
                for g in ext.non_param_guards:
                    where_terms.append(_render_expr_spanner(g, attr_fn=s_attr, reg_fn=s_reg, is_int=sem.is_int))
                for e in ext.p_lowers:
                    p_los.append(_render_expr_spanner(e, attr_fn=s_attr, reg_fn=s_reg, is_int=sem.is_int))
                for e in ext.p_uppers:
                    p_his.append(_render_expr_spanner(e, attr_fn=s_attr, reg_fn=s_reg, is_int=sem.is_int))
                for e in ext.u_lowers:
                    u_los.append(_render_expr_spanner(e, attr_fn=s_attr, reg_fn=s_reg, is_int=sem.is_int))
                for e in ext.u_uppers:
                    u_his.append(_render_expr_spanner(e, attr_fn=s_attr, reg_fn=s_reg, is_int=sem.is_int))
                for e in ext.v_lowers:
                    v_los.append(_render_expr_spanner(e, attr_fn=s_attr, reg_fn=s_reg, is_int=sem.is_int))
                for e in ext.v_uppers:
                    v_his.append(_render_expr_spanner(e, attr_fn=s_attr, reg_fn=s_reg, is_int=sem.is_int))

                new_env = dict(pre_reg_env)
                for canon, rhs in upd_map.items():
                    rendered = _render_expr_spanner(rhs, attr_fn=s_attr, reg_fn=s_reg, is_int=sem.is_int)
                    new_env[canon] = reg_cast(rendered)
                reg_env = new_env
            else:
                e_arr = f"e{idx}"
                v_arr = f"v{idx}"
                # Edge kind + target node label checks
                if len(seg.alternatives) == 1:
                    alt = seg.alternatives[0]
                    ek = _sql_literal(alt.edge.label.lstrip(":").lower())
                    where_terms.append(f"ARRAY_LENGTH(ARRAY_FILTER({e_arr}, x -> x.kind <> {ek})) = 0")
                    if alt.node.label:
                        label_check = label_predicate("x", alt.node.label)
                        where_terms.append(f"ARRAY_LENGTH(ARRAY_FILTER({v_arr}, x -> NOT ({label_check}))) = 0")
                else:
                    pair_checks = [
                        pair_predicate(alt, f"{e_arr}[SAFE_OFFSET(i)]", f"{v_arr}[SAFE_OFFSET(i)]")
                        for alt in seg.alternatives
                    ]
                    where_terms.append(
                        f"ARRAY_LENGTH(ARRAY_FILTER(GENERATE_ARRAY(0, ARRAY_LENGTH({e_arr}) - 1), "
                        f"i -> NOT IFNULL({' OR '.join(pair_checks)}, FALSE))) = 0"
                    )

                for prop in sorted(req_props):
                    col = sem.attr_to_col[prop]
                    where_terms.append(f"ARRAY_LENGTH(ARRAY_FILTER({v_arr}, z -> z.{col} IS NULL)) = 0")

                def make_arr_fns(va=v_arr, pre_env=pre_reg_env, roll=rolling, umap=upd_map):
                    def _attr(name: str) -> str:
                        return f"z.{sem.attr_to_col[name]}"

                    def _reg(name: str) -> str:
                        canon = sem.reg_alias.get(name, name)
                        if canon in roll:
                            cur_r, cur_attr = roll[canon]
                            col = sem.attr_to_col[cur_attr]
                            return f"IF(i = 0, ({pre_env[cur_r]}), ({reg_cast(f'{va}[SAFE_OFFSET(i - 1)].{col}')}))"
                        if canon in umap and isinstance(umap[canon], AttrRef):
                            col = sem.attr_to_col[umap[canon].name]
                            return f"IF(i = 0, ({pre_env[canon]}), ({reg_cast(f'{va}[SAFE_OFFSET(i - 1)].{col}')}))"
                        return pre_env[canon]

                    return _attr, _reg

                af, rf = make_arr_fns()
                if ext.non_param_guards:
                    g_strs = [_render_expr_spanner(g, attr_fn=af, reg_fn=rf, is_int=sem.is_int) for g in ext.non_param_guards]
                    where_terms.append(
                        f"ARRAY_LENGTH(ARRAY_FILTER({v_arr}, (z, i) -> NOT IFNULL({' AND '.join(g_strs)}, FALSE))) = 0"
                    )

                for e in ext.p_lowers:
                    expr_s = _render_expr_spanner(e, attr_fn=af, reg_fn=rf, is_int=sem.is_int)
                    p_los.append(f"ARRAY_MAX(ARRAY_TRANSFORM({v_arr}, (z, i) -> {expr_s}))")
                for e in ext.p_uppers:
                    expr_s = _render_expr_spanner(e, attr_fn=af, reg_fn=rf, is_int=sem.is_int)
                    p_his.append(f"ARRAY_MIN(ARRAY_TRANSFORM({v_arr}, (z, i) -> {expr_s}))")
                for e in ext.u_lowers:
                    expr_s = _render_expr_spanner(e, attr_fn=af, reg_fn=rf, is_int=sem.is_int)
                    u_los.append(f"ARRAY_MAX(ARRAY_TRANSFORM({v_arr}, (z, i) -> {expr_s}))")
                for e in ext.u_uppers:
                    expr_s = _render_expr_spanner(e, attr_fn=af, reg_fn=rf, is_int=sem.is_int)
                    u_his.append(f"ARRAY_MIN(ARRAY_TRANSFORM({v_arr}, (z, i) -> {expr_s}))")
                for e in ext.v_lowers:
                    expr_s = _render_expr_spanner(e, attr_fn=af, reg_fn=rf, is_int=sem.is_int)
                    v_los.append(f"ARRAY_MAX(ARRAY_TRANSFORM({v_arr}, (z, i) -> {expr_s}))")
                for e in ext.v_uppers:
                    expr_s = _render_expr_spanner(e, attr_fn=af, reg_fn=rf, is_int=sem.is_int)
                    v_his.append(f"ARRAY_MIN(ARRAY_TRANSFORM({v_arr}, (z, i) -> {expr_s}))")

                # Advance register environment past guaranteed-nonempty v_arr
                new_env = dict(pre_reg_env)
                for canon, rhs in upd_map.items():
                    if isinstance(rhs, AttrRef):
                        col = sem.attr_to_col[rhs.name]
                        new_env[canon] = reg_cast(f"ARRAY_LAST({v_arr}).{col}")
                    elif canon in rolling:
                        cur_r, cur_attr = rolling[canon]
                        col = sem.attr_to_col[cur_attr]
                        new_env[canon] = (
                            f"IF(ARRAY_LENGTH({v_arr}) >= 2, "
                            f"({reg_cast(f'{v_arr}[SAFE_OFFSET(ARRAY_LENGTH({v_arr}) - 2)].{col}')}), "
                            f"({pre_reg_env[cur_r]}))"
                        )
                reg_env = new_env

        start_geometry = ""
        if sem.geometry:
            def point_struct(node: str) -> str:
                x, y = coords(node)
                return f"STRUCT({x} AS x, {y} AS y)"

            ends = [f"m{idx}" for idx in range(1, len(br.segments))]
            if br.segments:
                ends.append("t")
            if all(seg.min_reps == seg.max_reps == 1 for seg in br.segments):
                points = [coords(node) for node in ("s", *ends)]
                if sem.geometry.kind == "disk" and len(points) >= 3:
                    where_terms.append(_spanner_disk_predicate(sem.geometry, points))
                else:
                    where_terms.extend(f"({predicate})" for predicate in sem.geometry.predicates(points))
            else:
                point_arrays = [f"[{point_struct('s')}]"]
                for idx, (seg, end) in enumerate(zip(br.segments, ends)):
                    if seg.min_reps == seg.max_reps == 1:
                        point_arrays.append(f"[{point_struct(end)}]")
                    else:
                        point_arrays.append(
                            f"ARRAY_TRANSFORM(v{idx}, geom_node -> {point_struct('geom_node')})"
                        )
                # Bind the point array once inside the pattern predicate so that
                # MATCH ANY considers only paths satisfying the shared constraint.
                points = f"ARRAY_CONCAT({', '.join(point_arrays)})"
                if sem.geometry_integer and sem.geometry.kind in ("disk", "trend"):
                    # Repeated coordinates add an identical disk/strip. Compact
                    # just this unordered conjunction before the cubic test.
                    # Labels, registers and null checks still see every visit.
                    points = (
                        f"ARRAY(SELECT DISTINCT AS STRUCT pt.x AS x, pt.y AS y "
                        f"FROM UNNEST({points}) AS pt)"
                    )
                predicate = sem.geometry.path_predicate(
                    "ARRAY_LENGTH(geom.points)",
                    lambda i: (f"geom.points[SAFE_OFFSET({i})].x", f"geom.points[SAFE_OFFSET({i})].y"),
                    lambda v, start, size, guard: (
                        f"ARRAY_LENGTH(ARRAY_FILTER(GENERATE_ARRAY({start}, {size} - 1), "
                        f"{v} -> NOT IFNULL(({guard}), FALSE))) = 0"
                    ),
                )
                where_terms.append(
                    f"ARRAY_LENGTH(ARRAY_FILTER([STRUCT({points} AS points)], "
                    f"geom -> NOT IFNULL(({predicate}), FALSE))) = 0"
                )
                start_tests = [f"s.qm_id = {start_lit}"]
                if br.start.label:
                    start_tests.append(label_predicate("s", br.start.label))
                for attr in sem.geometry.attributes:
                    start_tests.append(f"s.{sem.attr_to_col[attr]} IS NOT NULL")
                if sem.geometry.kind == "ratio":
                    start_tests.append(f"({sem.geometry.single(coords('s'))})")
                start_geometry = " AND ".join(start_tests)

        if p_los and p_his:
            where_terms.append(f"({_spanner_greatest(p_los)}) <= ({_spanner_least(p_his)})")
        if u_los and u_his:
            where_terms.append(f"({_spanner_greatest(u_los)}) <= ({_spanner_least(u_his)})")
        if v_los and v_his:
            where_terms.append(f"({_spanner_greatest(v_los)}) <= ({_spanner_least(v_his)})")

        if not br.segments:
            matches.append(f"MATCH ANY (s WHERE {' AND '.join(where_terms)})")
        else:
            inner_pat = match_pat[1:-1]
            if start_geometry:
                # Push conditions known at the first node into its pattern.
                inner_pat = inner_pat.replace("(s)", f"(s WHERE {start_geometry})", 1)
            matches.append(f"MATCH ANY ({inner_pat} WHERE {' AND '.join(where_terms)})")

    # A nullable QPP needs separate empty and nonempty patterns. Keep them
    # in the same request so the engine receives the complete disjunction.
    if len(matches) > 1:
        body = "\nUNION ALL\n".join(f"{match}\nRETURN 1 AS hit" for match in matches)
        queries = [f"GRAPH cpq_graph\n{body}\nNEXT\nRETURN 1 AS hit\nLIMIT 1"]
    else:
        queries = [f"GRAPH cpq_graph\n{match}\nRETURN 1 AS hit\nLIMIT 1" for match in matches]

    is_exact = not _has_repeated_graph_segment(seg_branches)
    caveats_list = [
        "Exact star-free WALK query on Spanner Omni cpq_graph."
        if is_exact
        else f"Bounded approximation on Spanner Omni cpq_graph with QPP cap {{1,{spanner_max_hops}}} per unbounded segment.",
    ]
    if not sem.is_int and not sem.geometry_integer:
        caveats_list.append(
            "REAL arithmetic uses Spanner IEEE-754 FLOAT64; subject to binary64 rounding rather than infinite-precision real arithmetic."
        )
        if register_semantics == "source":
            caveats_list.append(
                "Opt-in register_semantics='source' truncates REAL register values to integers, altering semantics relative to MillenniumDB double registers."
            )
    if sem.is_int or sem.geometry_integer:
        eq_class = "exact_unbounded" if is_exact else "bounded_approximation"
    else:
        eq_class = "exact_unbounded_float64" if is_exact else "bounded_approximation_float64"
    return BenchmarkTranslation(
        queries=tuple(queries),
        setup_sql=None,
        params={},
        target="spanner",
        strategy="spanner_exact_walk" if is_exact else "spanner_bounded_qpp_walk",
        equivalence_class=eq_class,
        bounded_max_hops=None if is_exact else spanner_max_hops,
        numeric_mode=ast.theory,
        source_sha256=source_sha256,
        caveats=tuple(caveats_list),
        numeric_contract="exact_int64" if sem.is_int or sem.geometry_integer else "ieee754_float64",
    )


# ---------------------------------------------------------------------------
# 8. Pure ISO/IEC 39075 GQL Compiler (Zero Hop Caps!)
# ---------------------------------------------------------------------------

def _compile_iso_gql_benchmark(
    ast: RempQuery,
    auto: Automaton,
    sem: _AutomatonSemantics,
    *,
    start_id: str | None,
    register_semantics: Literal["intended", "source"],
    source_sha256: str,
) -> BenchmarkTranslation:
    """Delegate to `remp.gql_iso.compile_iso_gql(ast)` when supported cleanly; otherwise emit
    exact zero-hop-cap ISO/IEC 39075 `MATCH WALK` unbounded QPP queries with full AST-derived
    data predicates, register propagation, and parameter-eliminated bounds.
    """
    can_delegate_id_prop = "id_prop" in inspect.signature(compile_iso_gql).parameters
    start_matches_ast = (
        start_id is None
        or (ast.start.kind == "const" and ast.start.name == str(start_id))
    )
    if (
        can_delegate_id_prop
        and start_matches_ast
        and (sem.is_int or register_semantics == "intended")
        and auto.is_star_free
        and sem.param_mode in ("none", "interval_1d")
    ):
        try:
            iso = compile_iso_gql(ast, id_prop="qm_id")
            if iso.bounded_max_hops is None and len(iso.query) <= 200_000:
                iso_eq = iso.equivalence_class
                iso_caveats = list(iso.caveats)
                if not sem.is_int and not iso_eq.endswith("_float64"):
                    iso_eq = f"{iso_eq}_float64"
                    iso_caveats.append(
                        "REAL arithmetic assumes IEEE-754 float64 semantics on target ISO GQL engines."
                    )
                return BenchmarkTranslation(
                    queries=(iso.query,),
                    setup_sql=None,
                    params=dict(iso.params),
                    target="iso_gql",
                    strategy=iso.strategy,
                    equivalence_class=iso_eq,
                    bounded_max_hops=None,
                    numeric_mode=ast.theory,
                    source_sha256=source_sha256,
                    caveats=tuple(iso_caveats),
                    numeric_contract="exact_int" if sem.is_int else "ieee754_float64",
                )
        except NotImplementedError:
            pass

    # AST-driven pure ISO/IEC 39075 GQL emitter with FULL data predicates and ZERO hop caps!
    seg_branches = _expand_nonempty_segment_branches(_decompose_to_segment_branches(ast.pattern))
    reg_cast = lambda e: f"CAST({e} AS INTEGER)" if (not sem.is_int and register_semantics == "source") else e

    if start_id is not None:
        start_lit = _sql_literal(str(start_id))
    elif ast.start.kind == "const":
        start_lit = _sql_literal(ast.start.name)
    else:
        start_lit = "$start_id"

    queries: list[str] = []
    for br in seg_branches:
        s_lbl = f":{_gql_ident(br.start.label)}" if br.start.label else ""
        if not br.segments:
            match_pat = f"(s{s_lbl})"
        else:
            pieces = [f"(s{s_lbl})"]
            for idx, seg in enumerate(br.segments):
                _assert_homogeneous_segment(seg)
                end_node = "t" if idx == len(br.segments) - 1 else f"m{idx + 1}"
                distinct_node_labels = {a.node.label for a in seg.alternatives}
                direction = _segment_direction(seg)
                if len(distinct_node_labels) <= 1 and direction is not None:
                    edge_types = "|".join(_gql_ident(a.edge.label.lstrip(":")) for a in seg.alternatives)
                    relationship = _relationship_pattern(f"e{idx}:{edge_types}", direction)
                    only_lbl = next(iter(distinct_node_labels), None)
                    n_lbl = f":{_gql_ident(only_lbl)}" if only_lbl else ""
                    if seg.min_reps == 1 and seg.max_reps == 1:
                        pieces.append(f"{relationship}({end_node}{n_lbl})")
                    elif seg.min_reps == 1 and seg.max_reps is None:
                        pieces.append(f"((u{idx}){relationship}(v{idx}{n_lbl}))+({end_node})")
                    else:
                        hi = "" if seg.max_reps is None else str(seg.max_reps)
                        pieces.append(f"((u{idx}){relationship}(v{idx}{n_lbl})){{{seg.min_reps},{hi}}}({end_node})")
                else:
                    # Preserve each edge label, direction, and target label as a path alternative.
                    alternatives = []
                    for alt in seg.alternatives:
                        edge_type = _gql_ident(alt.edge.label.lstrip(":"))
                        relationship = _relationship_pattern(f"e{idx}:{edge_type}", alt.edge.inverse)
                        target = f":{_gql_ident(alt.node.label)}" if alt.node.label else ""
                        alternatives.append(f"(u{idx}){relationship}(v{idx}{target})")
                    alt_pats = " | ".join(alternatives)
                    if seg.min_reps == 1 and seg.max_reps == 1:
                        pieces.append(f"({alt_pats}){{1,1}}({end_node})")
                    elif seg.min_reps == 1 and seg.max_reps is None:
                        pieces.append(f"({alt_pats})+({end_node})")
                    else:
                        hi = "" if seg.max_reps is None else str(seg.max_reps)
                        pieces.append(f"({alt_pats}){{{seg.min_reps},{hi}}}({end_node})")
            match_pat = "".join(pieces)

        where_terms: list[str] = [f"s.qm_id = {start_lit}"]
        reg_env: dict[str, str] = {}
        p_los: list[str] = []
        p_his: list[str] = []
        u_los: list[str] = []
        u_his: list[str] = []
        v_los: list[str] = []
        v_his: list[str] = []

        def start_attr(name: str) -> str:
            return f"s.{_gql_ident(name)}"

        def cur_reg(name: str) -> str:
            return reg_env[sem.reg_alias.get(name, name)]

        for prop in sorted(_node_atom_req_props(br.start)):
            where_terms.append(f"{start_attr(prop)} IS NOT NULL")

        s_ext = _extract_guard(_node_atom_pre_guard(br.start), sem)
        for g in s_ext.non_param_guards:
            where_terms.append(_render_expr_spanner(g, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.p_lowers:
            p_los.append(_render_expr_spanner(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.p_uppers:
            p_his.append(_render_expr_spanner(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.u_lowers:
            u_los.append(_render_expr_spanner(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.u_uppers:
            u_his.append(_render_expr_spanner(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.v_lowers:
            v_los.append(_render_expr_spanner(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))
        for e in s_ext.v_uppers:
            v_his.append(_render_expr_spanner(e, attr_fn=start_attr, reg_fn=cur_reg, is_int=sem.is_int))

        for u in br.start.updates:
            canon = sem.reg_alias.get(u.reg, u.reg)
            rendered = _render_expr_spanner(
                _canonicalize_regs(u.expr, sem.reg_alias),
                attr_fn=start_attr,
                reg_fn=cur_reg,
                is_int=sem.is_int,
            )
            reg_env[canon] = reg_cast(rendered)

        for idx, seg in enumerate(br.segments):
            is_single = seg.min_reps == 1 and seg.max_reps == 1
            end_node = "t" if idx == len(br.segments) - 1 else f"m{idx + 1}"
            rep_node = seg.alternatives[0].node
            req_props = set()
            for alt in seg.alternatives:
                req_props.update(_node_atom_req_props(alt.node))

            rolling = _detect_rolling_chain(rep_node.updates, sem.reg_alias)
            upd_map = {
                sem.reg_alias.get(u.reg, u.reg): _canonicalize_regs(u.expr, sem.reg_alias)
                for u in rep_node.updates
            }
            pre_reg_env = dict(reg_env)
            ext = _extract_guard(_node_atom_pre_guard(rep_node), sem)

            if is_single:
                def s_attr(name: str, en=end_node) -> str:
                    return f"{en}.{_gql_ident(name)}"

                def s_reg(name: str, pe=pre_reg_env) -> str:
                    return pe[sem.reg_alias.get(name, name)]

                for prop in sorted(req_props):
                    where_terms.append(f"{s_attr(prop)} IS NOT NULL")
                for g in ext.non_param_guards:
                    where_terms.append(_render_expr_spanner(g, attr_fn=s_attr, reg_fn=s_reg, is_int=sem.is_int))
                for e in ext.p_lowers:
                    p_los.append(_render_expr_spanner(e, attr_fn=s_attr, reg_fn=s_reg, is_int=sem.is_int))
                for e in ext.p_uppers:
                    p_his.append(_render_expr_spanner(e, attr_fn=s_attr, reg_fn=s_reg, is_int=sem.is_int))
                for e in ext.u_lowers:
                    u_los.append(_render_expr_spanner(e, attr_fn=s_attr, reg_fn=s_reg, is_int=sem.is_int))
                for e in ext.u_uppers:
                    u_his.append(_render_expr_spanner(e, attr_fn=s_attr, reg_fn=s_reg, is_int=sem.is_int))
                for e in ext.v_lowers:
                    v_los.append(_render_expr_spanner(e, attr_fn=s_attr, reg_fn=s_reg, is_int=sem.is_int))
                for e in ext.v_uppers:
                    v_his.append(_render_expr_spanner(e, attr_fn=s_attr, reg_fn=s_reg, is_int=sem.is_int))

                new_env = dict(pre_reg_env)
                for canon, rhs in upd_map.items():
                    rendered = _render_expr_spanner(rhs, attr_fn=s_attr, reg_fn=s_reg, is_int=sem.is_int)
                    new_env[canon] = reg_cast(rendered)
                reg_env = new_env
            else:
                v_arr = f"v{idx}"
                for prop in sorted(req_props):
                    where_terms.append(f"ALL(z IN {v_arr} WHERE z.{_gql_ident(prop)} IS NOT NULL)")

                def make_iso_fns(va=v_arr, pre_env=pre_reg_env, roll=rolling, umap=upd_map):
                    def _attr(name: str) -> str:
                        return f"{va}[i].{_gql_ident(name)}"

                    def _reg(name: str) -> str:
                        canon = sem.reg_alias.get(name, name)
                        if canon in roll:
                            cur_r, cur_attr = roll[canon]
                            return f"CASE WHEN i = 0 THEN ({pre_env[cur_r]}) ELSE ({reg_cast(f'{va}[i - 1].{_gql_ident(cur_attr)}')}) END"
                        if canon in umap and isinstance(umap[canon], AttrRef):
                            return f"CASE WHEN i = 0 THEN ({pre_env[canon]}) ELSE ({reg_cast(f'{va}[i - 1].{_gql_ident(umap[canon].name)}')}) END"
                        return pre_env[canon]

                    return _attr, _reg

                af, rf = make_iso_fns()
                if ext.non_param_guards:
                    g_strs = [_render_expr_spanner(g, attr_fn=af, reg_fn=rf, is_int=sem.is_int) for g in ext.non_param_guards]
                    where_terms.append(
                        f"ALL(i IN RANGE(0, CARDINALITY({v_arr}) - 1) WHERE {' AND '.join(g_strs)})"
                    )
                for e in ext.p_lowers:
                    expr_s = _render_expr_spanner(e, attr_fn=af, reg_fn=rf, is_int=sem.is_int)
                    p_los.append(f"MAX([i IN RANGE(0, CARDINALITY({v_arr}) - 1) | {expr_s}])")
                for e in ext.p_uppers:
                    expr_s = _render_expr_spanner(e, attr_fn=af, reg_fn=rf, is_int=sem.is_int)
                    p_his.append(f"MIN([i IN RANGE(0, CARDINALITY({v_arr}) - 1) | {expr_s}])")
                for e in ext.u_lowers:
                    expr_s = _render_expr_spanner(e, attr_fn=af, reg_fn=rf, is_int=sem.is_int)
                    u_los.append(f"MAX([i IN RANGE(0, CARDINALITY({v_arr}) - 1) | {expr_s}])")
                for e in ext.u_uppers:
                    expr_s = _render_expr_spanner(e, attr_fn=af, reg_fn=rf, is_int=sem.is_int)
                    u_his.append(f"MIN([i IN RANGE(0, CARDINALITY({v_arr}) - 1) | {expr_s}])")
                for e in ext.v_lowers:
                    expr_s = _render_expr_spanner(e, attr_fn=af, reg_fn=rf, is_int=sem.is_int)
                    v_los.append(f"MAX([i IN RANGE(0, CARDINALITY({v_arr}) - 1) | {expr_s}])")
                for e in ext.v_uppers:
                    expr_s = _render_expr_spanner(e, attr_fn=af, reg_fn=rf, is_int=sem.is_int)
                    v_his.append(f"MIN([i IN RANGE(0, CARDINALITY({v_arr}) - 1) | {expr_s}])")

                new_env = dict(pre_reg_env)
                for canon, rhs in upd_map.items():
                    if isinstance(rhs, AttrRef):
                        new_env[canon] = reg_cast(f"{v_arr}[CARDINALITY({v_arr}) - 1].{_gql_ident(rhs.name)}")
                    elif canon in rolling:
                        cur_r, cur_attr = rolling[canon]
                        new_env[canon] = (
                            f"CASE WHEN CARDINALITY({v_arr}) >= 2 "
                            f"THEN ({reg_cast(f'{v_arr}[CARDINALITY({v_arr}) - 2].{_gql_ident(cur_attr)}')}) "
                            f"ELSE ({pre_reg_env[cur_r]}) END"
                        )
                reg_env = new_env

        if p_los and p_his:
            where_terms.append(f"({_spanner_greatest(p_los)}) <= ({_spanner_least(p_his)})")
        if u_los and u_his:
            where_terms.append(f"({_spanner_greatest(u_los)}) <= ({_spanner_least(u_his)})")
        if v_los and v_his:
            where_terms.append(f"({_spanner_greatest(v_los)}) <= ({_spanner_least(v_his)})")

        queries.append(
            f"MATCH WALK {match_pat}\n"
            f"WHERE {' AND '.join(where_terms)}\n"
            "RETURN 1 AS hit\n"
            "LIMIT 1"
        )

    caveats_list = [
        "Pure ISO/IEC 39075 GQL using unbounded WALK quantified path patterns with full AST-derived data predicates and QE bounds (zero hop caps).",
    ]
    if not sem.is_int:
        caveats_list.append(
            "REAL arithmetic assumes IEEE-754 float64 semantics on target ISO GQL engines."
        )
        if register_semantics == "source":
            caveats_list.append(
                "Opt-in register_semantics='source' truncates REAL register values to integers, altering semantics relative to MillenniumDB double registers."
            )
    return BenchmarkTranslation(
        queries=tuple(queries),
        setup_sql=None,
        params={},
        target="iso_gql",
        strategy="iso_gql_unbounded_walk_qpp",
        equivalence_class="exact_unbounded" if sem.is_int else "exact_unbounded_float64",
        bounded_max_hops=None,
        numeric_mode=ast.theory,
        source_sha256=source_sha256,
        caveats=tuple(caveats_list),
        numeric_contract="exact_int" if sem.is_int else "ieee754_float64",
    )


# ---------------------------------------------------------------------------
# 9. Public Entrypoint: compile_benchmark_remp
# ---------------------------------------------------------------------------

def compile_benchmark_remp(
    mql_source: str,
    target: BenchmarkTarget,
    *,
    spec: Any = None,
    start_id: str | None = None,
    spanner_max_hops: int = 100,
    register_semantics: Literal["intended", "source"] = "intended",
    batch_starts: bool = False,
) -> BenchmarkTranslation:
    """Parse `mql_source` through `remp.parser` + `remp.automaton` and compile to `target`.

    Derives every label, edge type, attribute, threshold, register update, guard,
    zero-hop branch, and parameter elimination predicate purely from the parsed AST/Automaton.
    With `batch_starts`, DuckDB returns all matching IDs from the caller's
    temporary `cpq_verification_starts(start_id)` table for semantic validation.
    """
    if target not in ("cypher", "sqlpgq", "sql", "spanner", "iso_gql"):
        raise ValueError(f"Unsupported benchmark target: {target!r}")
    if register_semantics not in ("intended", "source"):
        raise ValueError(f"Invalid register_semantics: {register_semantics!r}")

    source_sha256 = hashlib.sha256(mql_source.encode("utf-8")).hexdigest()
    ast = parse_remp(mql_source)
    if batch_starts and (target not in ("sql", "sqlpgq") or start_id is not None
                         or ast.start.kind == "const" or ast.end.kind == "const"):
        raise ValueError("Batch verification requires SQL and a variable start and endpoint")
    if ast.outer_where is not None:
        raise NotImplementedError("compile_benchmark_remp does not support outer WHERE clauses")
    auto = compile_automaton(ast.pattern)
    _validate_supported_benchmark_automaton(auto)
    sem = _analyze_automaton_semantics(ast, auto, spec=spec)

    if sem.geometry and register_semantics != "intended":
        raise NotImplementedError("Geometry requires intended register semantics")
    if sem.geometry and target == "iso_gql":
        raise NotImplementedError("Geometry translation to ISO GQL is unavailable")

    if target in ("sql", "sqlpgq"):
        return _compile_sql_benchmark(
            ast, auto, sem,
            dialect=target,
            start_id=start_id,
            register_semantics=register_semantics,
            source_sha256=source_sha256,
            batch_starts=batch_starts,
        )
    if target == "cypher":
        return _compile_cypher_benchmark(
            ast, auto, sem,
            start_id=start_id,
            register_semantics=register_semantics,
            source_sha256=source_sha256,
        )
    if target == "spanner":
        return _compile_spanner_benchmark(
            ast, auto, sem,
            start_id=start_id,
            spanner_max_hops=spanner_max_hops,
            register_semantics=register_semantics,
            source_sha256=source_sha256,
        )
    return _compile_iso_gql_benchmark(
        ast, auto, sem,
        start_id=start_id,
        register_semantics=register_semantics,
        source_sha256=source_sha256,
    )


__all__ = [
    "BenchmarkTarget",
    "BenchmarkTranslation",
    "SQLPGQ_ADJACENCY_SETUP_SQL",
    "build_source_remp",
    "compile_benchmark_remp",
]
