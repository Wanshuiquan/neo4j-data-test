"""Compile-time parameter analysis, quantifier elimination, and verified D1-D12 exact predicates.

Implements:
  1. General compile-time parameter analysis (`analyze_parameters`) over an `Automaton`
     or guard sequence, producing a structured `ParamPlan` (equality bindings, linear
     lower/upper bounds, coupled linear differences, modulo/nonlinear residual checks,
     witness extraction rules, and explicit definedness atoms preserved before any
     algebraic simplification so `0 * NULL` is never dropped).
  2. Exact pure-Python quantifier elimination & canonical witness solver
     (`solve_ground_constraints`) using exact `Fraction` / `int` arithmetic (matching
     Z3 simplex tight-boundary witnesses for equality & linear-interval parameters).
  3. Exact verified D1-D12 path-level parameter elimination formulas (`d1_exact`..`d12_exact`)
     per `Translate/expressiveness-formal-semantics-and-experiment-translation.md` §§5.3-5.4,
     fixing discrepancies C1-C7.
  4. Formal specification record (`RealPolyCellCoveringSpec`) documenting the general
     real-polynomial cell-covering QE construction (`Translate/unbounded-remp-native-query-translation.md` §§3-4).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
import math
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
    StrLit,
    UnaryOp,
    collect_attrs,
    collect_params,
    collect_regs,
    conjuncts,
    substitute_expr,
)
from .automaton import Automaton


Theory = Literal["INT", "REAL"]
ParamKind = Literal[
    "equality",
    "lower_bounded",
    "upper_bounded",
    "interval",
    "coupled_linear",
    "nonlinear",
    "unconstrained",
]
WitnessRule = Literal[
    "equality",
    "tight_lower",
    "tight_upper",
    "midpoint",
    "zero",
    "solver_required",
]


@dataclass(frozen=True)
class BoundSpec:
    """A single bound `param >= expr` / `>` / `<=` / `<` extracted from a guard."""
    expr: Expr
    strict: bool
    source_slot: int = 0
    on_start: bool = False
    on_loop: bool = False


@dataclass(frozen=True)
class DefinednessAtom:
    """Required attributes and registers on a transition slot before any simplification."""
    source_slot: int
    required_attrs: frozenset[str]
    required_regs: frozenset[str]


@dataclass(frozen=True)
class TaggedConstraint:
    """A constraint annotated with its source transition slot and loop/start provenance."""
    source_slot: int
    on_start: bool
    on_loop: bool
    expr: Expr


@dataclass(frozen=True)
class ParamSpec:
    """Compile-time analysis summary for one existential parameter `?name`."""
    name: str
    theory: Theory
    kind: ParamKind
    equality_expr: Expr | None = None
    equality_slot: int | None = None
    extra_equalities: tuple[Expr, ...] = ()
    equality_on_start: bool = False
    lower_bounds: tuple[BoundSpec, ...] = ()
    upper_bounds: tuple[BoundSpec, ...] = ()
    neq_bounds: tuple[Expr, ...] = ()
    extra_constraints: tuple[Expr, ...] = ()
    witness_rule: WitnessRule = "zero"
    definedness_attrs: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ParamPlan:
    """Whole-query or branch-level parameter analysis & quantifier-elimination plan."""
    theory: Theory
    params: dict[str, ParamSpec]
    elimination_order: tuple[str, ...]
    residual_constraints: tuple[Expr, ...]
    tagged_residuals: tuple[TaggedConstraint, ...]
    definedness_atoms: tuple[DefinednessAtom, ...]
    eliminated_without_solver: bool


# ---------------------------------------------------------------------------
# Linear Expression Extraction (exact affine decomposition in parameters)
# ---------------------------------------------------------------------------

def _as_rational(expr: Expr) -> Fraction | None:
    if isinstance(expr, IntLit):
        return Fraction(expr.value)
    if isinstance(expr, FloatLit):
        return Fraction(repr(float(expr.value)))
    if isinstance(expr, UnaryOp):
        inner = _as_rational(expr.operand)
        if inner is None:
            return None
        if expr.op == "-":
            return -inner
        if expr.op == "+":
            return inner
    return None


def _scale_expr(expr: Expr, factor: Fraction) -> Expr:
    if factor == 1:
        return expr
    if factor == 0:
        return IntLit(0)
    rat_expr = _as_rational(expr)
    if rat_expr is not None:
        prod = rat_expr * factor
        if prod.denominator == 1:
            return IntLit(prod.numerator)
        return BinOp("/", IntLit(prod.numerator), IntLit(prod.denominator))
    if factor == -1:
        return UnaryOp("-", expr)
    if factor.denominator == 1:
        return BinOp("*", IntLit(factor.numerator), expr)
    num_expr = expr if factor.numerator == 1 else (
        UnaryOp("-", expr) if factor.numerator == -1 else BinOp("*", IntLit(factor.numerator), expr)
    )
    return BinOp("/", num_expr, IntLit(factor.denominator))


def _add_exprs(a: Expr | None, b: Expr | None) -> Expr:
    if a is None:
        return b if b is not None else IntLit(0)
    if b is None:
        return a
    if isinstance(a, IntLit) and a.value == 0:
        return b
    if isinstance(b, IntLit) and b.value == 0:
        return a
    return BinOp("+", a, b)


def _sub_exprs(a: Expr | None, b: Expr | None) -> Expr:
    if b is None or (isinstance(b, IntLit) and b.value == 0):
        return a if a is not None else IntLit(0)
    if a is None or (isinstance(a, IntLit) and a.value == 0):
        return UnaryOp("-", b)
    return BinOp("-", a, b)


def decompose_linear_in_params(expr: Expr) -> tuple[dict[str, Fraction], Expr] | None:
    """Decompose `expr` as `sum(coeff[p] * ?p) + rest_expr` where `rest_expr` has no params.

    Returns `None` if `expr` is nonlinear in parameters (e.g. `age * ?p`, `?p * ?q`, `?p % 11`).
    """
    if isinstance(expr, ParamRef):
        return {expr.name: Fraction(1)}, IntLit(0)
    if not collect_params(expr):
        return {}, expr
    if isinstance(expr, UnaryOp):
        if expr.op not in ("+", "-"):
            return None
        sub = decompose_linear_in_params(expr.operand)
        if sub is None:
            return None
        coeffs, rest = sub
        if expr.op == "+":
            return coeffs, rest
        return {k: -v for k, v in coeffs.items()}, _scale_expr(rest, Fraction(-1))
    if isinstance(expr, BinOp):
        if expr.op in ("+", "-"):
            left = decompose_linear_in_params(expr.left)
            right = decompose_linear_in_params(expr.right)
            if left is None or right is None:
                return None
            lc, lr = left
            rc, rr = right
            out = dict(lc)
            sign = Fraction(1) if expr.op == "+" else Fraction(-1)
            for k, v in rc.items():
                nv = out.get(k, Fraction(0)) + sign * v
                if nv == 0:
                    out.pop(k, None)
                else:
                    out[k] = nv
            rest = _add_exprs(lr, rr) if expr.op == "+" else _sub_exprs(lr, rr)
            return out, rest
        if expr.op == "*":
            l_rat = _as_rational(expr.left)
            r_rat = _as_rational(expr.right)
            if l_rat is not None:
                sub = decompose_linear_in_params(expr.right)
                if sub is None:
                    return None
                coeffs, rest = sub
                return (
                    {k: v * l_rat for k, v in coeffs.items() if v * l_rat != 0},
                    _scale_expr(rest, l_rat),
                )
            if r_rat is not None:
                sub = decompose_linear_in_params(expr.left)
                if sub is None:
                    return None
                coeffs, rest = sub
                return (
                    {k: v * r_rat for k, v in coeffs.items() if v * r_rat != 0},
                    _scale_expr(rest, r_rat),
                )
            return None
        if expr.op == "/":
            r_rat = _as_rational(expr.right)
            if r_rat is not None and r_rat != 0:
                inv = Fraction(1) / r_rat
                sub = decompose_linear_in_params(expr.left)
                if sub is None:
                    return None
                coeffs, rest = sub
                return (
                    {k: v * inv for k, v in coeffs.items() if v * inv != 0},
                    _scale_expr(rest, inv),
                )
            return None
    return None


def _simplify_trivial_zero(expr: Expr) -> Expr:
    """Simplify trivial arithmetic identities (`+0`, `-0`, `--x`, `-(a-b)`) without erasing attrs/regs."""
    if isinstance(expr, UnaryOp) and expr.op == "-":
        inner = _simplify_trivial_zero(expr.operand)
        if isinstance(inner, IntLit):
            return IntLit(-inner.value)
        if isinstance(inner, FloatLit):
            return FloatLit(-inner.value)
        if isinstance(inner, UnaryOp) and inner.op == "-":
            return inner.operand
        if isinstance(inner, BinOp) and inner.op == "-":
            # `-(a - b) == b - a`; if `a` is `-x`, `-((-x) - b) == x + b`
            if isinstance(inner.left, UnaryOp) and inner.left.op == "-":
                return _simplify_trivial_zero(BinOp("+", inner.left.operand, inner.right))
            return _simplify_trivial_zero(BinOp("-", inner.right, inner.left))
        if isinstance(inner, BinOp) and inner.op == "+":
            if isinstance(inner.left, UnaryOp) and inner.left.op == "-":
                return _simplify_trivial_zero(BinOp("-", inner.left.operand, inner.right))
        return UnaryOp("-", inner)
    if isinstance(expr, BinOp):
        l = _simplify_trivial_zero(expr.left)
        r = _simplify_trivial_zero(expr.right)
        if expr.op == "+":
            if isinstance(l, IntLit) and l.value == 0:
                return r
            if isinstance(r, IntLit) and r.value == 0:
                return l
            if isinstance(l, IntLit) and isinstance(r, IntLit):
                return IntLit(l.value + r.value)
            if isinstance(r, IntLit) and r.value < 0:
                return BinOp("-", l, IntLit(-r.value))
        elif expr.op == "-":
            if isinstance(r, IntLit) and r.value == 0:
                return l
            if isinstance(l, IntLit) and l.value == 0:
                return _simplify_trivial_zero(UnaryOp("-", r))
            if isinstance(l, IntLit) and isinstance(r, IntLit):
                return IntLit(l.value - r.value)
            if isinstance(r, IntLit) and r.value < 0:
                return BinOp("+", l, IntLit(-r.value))
        elif expr.op == "*":
            if isinstance(l, IntLit) and l.value == 1:
                return r
            if isinstance(r, IntLit) and r.value == 1:
                return l
        return BinOp(expr.op, l, r)
    if isinstance(expr, IntCeilDiv):
        return IntCeilDiv(_simplify_trivial_zero(expr.num), _simplify_trivial_zero(expr.den))
    if isinstance(expr, IntFloorDiv):
        return IntFloorDiv(_simplify_trivial_zero(expr.num), _simplify_trivial_zero(expr.den))
    return expr


def _flip_cmp(op: Literal["==", "!=", "<", "<=", ">", ">="]) -> Literal["==", "!=", "<", "<=", ">", ">="]:
    return {
        "==": "==",
        "!=": "!=",
        "<": ">",
        "<=": ">=",
        ">": "<",
        ">=": "<=",
    }[op]  # type: ignore[return-value]


def _isolate_single_param(
    cmp_expr: Cmp, target_param: str, *, theory: Theory = "REAL"
) -> tuple[Literal["==", "!=", "<", "<=", ">", ">="], Expr] | None:
    """Try to rewrite `cmp_expr` into `ParamRef(target_param) <op> rhs` (rhs free of `target_param`).

    For `theory == "INT"` with non-unit coefficient `|c| > 1`:
      - Normalizes to positive integer `a > 0` by negating both sides and flipping `<op>` if `c < 0`.
      - `a * ?p >= rhs`  -> `?p >= IntCeilDiv(rhs, IntLit(a))`
      - `a * ?p >  rhs`  -> `?p >= BinOp("+", IntFloorDiv(rhs, IntLit(a)), IntLit(1))`
      - `a * ?p <= rhs`  -> `?p <= IntFloorDiv(rhs, IntLit(a))`
      - `a * ?p <  rhs`  -> `?p <= BinOp("-", IntCeilDiv(rhs, IntLit(a)), IntLit(1))`
      - `a * ?p == rhs`  -> `?p == IntFloorDiv(rhs, IntLit(a))` (original equality kept as divisibility check)
    """
    # Compute `lhs - rhs` linearly in parameters
    diff_dec = decompose_linear_in_params(BinOp("-", cmp_expr.left, cmp_expr.right))
    if diff_dec is None:
        return None
    coeffs, rest = diff_dec
    if target_param not in coeffs:
        return None
    c = coeffs[target_param]
    if c == 0:
        return None

    # `c * ?p + sum_{q!=p} c_q * ?q + rest <op> 0`
    # => `c * ?p <op> -(sum_{q!=p} c_q * ?q + rest)`
    other_expr: Expr = rest
    for q, cq in coeffs.items():
        if q == target_param:
            continue
        other_expr = _add_exprs(other_expr, _scale_expr(ParamRef(q), cq))

    if theory == "INT":
        # Clear rational denominator of `c = p_num / p_den` (`p_den > 0`):
        # `p_num * ?p <op> (-p_den) * other_expr`
        p_num = c.numerator
        p_den = c.denominator
        if p_num < 0:
            a = -p_num
            rhs_raw = _simplify_trivial_zero(_scale_expr(other_expr, Fraction(p_den)))
            op = _flip_cmp(cmp_expr.op)
        else:
            a = p_num
            rhs_raw = _simplify_trivial_zero(_scale_expr(other_expr, Fraction(-p_den)))
            op = cmp_expr.op

        if a == 1:
            return op, rhs_raw
        den_lit = IntLit(a)
        if op == ">=":
            return ">=", IntCeilDiv(rhs_raw, den_lit)
        if op == ">":
            return ">=", BinOp("+", IntFloorDiv(rhs_raw, den_lit), IntLit(1))
        if op == "<=":
            return "<=", IntFloorDiv(rhs_raw, den_lit)
        if op == "<":
            return "<=", BinOp("-", IntCeilDiv(rhs_raw, den_lit), IntLit(1))
        if op == "==":
            return "==", IntFloorDiv(rhs_raw, den_lit)
        # `a * ?p != rhs` with `a > 1` cannot be reduced to `?p != floor(rhs / a)`
        return None

    rhs = _scale_expr(other_expr, Fraction(-1) / c)
    op = cmp_expr.op if c > 0 else _flip_cmp(cmp_expr.op)
    return op, _simplify_trivial_zero(rhs)


# ---------------------------------------------------------------------------
# Compile-time Parameter Analysis (`analyze_parameters`)
# ---------------------------------------------------------------------------

def _loop_state_set(automaton: Automaton) -> set[int]:
    """Identify automaton states belonging to any directed cycle in `step_transitions`."""
    adj: dict[int, list[int]] = {}
    for st in automaton.step_transitions:
        adj.setdefault(st.src, []).append(st.dst)
    loop_states: set[int] = set()
    for state in automaton.edge_states:
        # Check if `state` can reach itself in >= 1 step
        stack = list(adj.get(state, ()))
        seen: set[int] = set()
        while stack:
            cur = stack.pop()
            if cur == state:
                loop_states.add(state)
                break
            if cur not in seen:
                seen.add(cur)
                stack.extend(adj.get(cur, ()))
    return loop_states


def analyze_parameters(automaton: Automaton, theory: Theory) -> ParamPlan:
    """Analyze all existential parameters across an `Automaton` and produce a `ParamPlan`."""
    loop_states = _loop_state_set(automaton)
    start_dsts = {nt.dst for nt in automaton.start_transitions}

    tagged_guards: list[tuple[int, bool, bool, Expr]] = []  # (slot, on_start, on_loop, guard)
    def_atoms: list[DefinednessAtom] = []
    seen_def: set[DefinednessAtom] = set()

    for nt in automaton.node_transitions:
        da = DefinednessAtom(nt.source_slot, nt.required_properties, nt.required_registers)
        if da not in seen_def:
            seen_def.add(da)
            def_atoms.append(da)
        on_start = nt.src == automaton.start_state
        on_loop = nt.dst in loop_states
        for c in conjuncts(nt.guard):
            tagged_guards.append((nt.source_slot, on_start, on_loop, c))

    for et in automaton.edge_transitions:
        da = DefinednessAtom(et.source_slot, et.required_properties, et.required_registers)
        if da not in seen_def:
            seen_def.add(da)
            def_atoms.append(da)
        on_loop = et.src in loop_states
        for c in conjuncts(et.guard):
            tagged_guards.append((et.source_slot, False, on_loop, c))

    return _build_param_plan(
        all_params=sorted(automaton.parameters),
        tagged_guards=tagged_guards,
        def_atoms=tuple(def_atoms),
        theory=theory,
        start_dsts=start_dsts,
    )


def analyze_guard_list(
    guards: Sequence[tuple[int, Expr]],
    theory: Theory,
    *,
    start_slots: frozenset[int] = frozenset(),
    loop_slots: frozenset[int] = frozenset(),
) -> ParamPlan:
    """Analyze a flat list of `(source_slot, guard_expr)` pairs into a `ParamPlan`."""
    tagged: list[tuple[int, bool, bool, Expr]] = []
    def_atoms: list[DefinednessAtom] = []
    params: set[str] = set()
    for slot, g in guards:
        def_atoms.append(DefinednessAtom(slot, collect_attrs(g), collect_regs(g)))
        params.update(collect_params(g))
        for c in conjuncts(g):
            tagged.append((slot, slot in start_slots, slot in loop_slots, c))
    return _build_param_plan(
        all_params=sorted(params),
        tagged_guards=tagged,
        def_atoms=tuple(def_atoms),
        theory=theory,
        start_dsts=set(),
    )


def _build_param_plan(
    *,
    all_params: list[str],
    tagged_guards: list[tuple[int, bool, bool, Expr]],
    def_atoms: tuple[DefinednessAtom, ...],
    theory: Theory,
    start_dsts: set[int],
) -> ParamPlan:
    del start_dsts
    # Pass 1: discover direct single-parameter equalities `?p == expr` (expr param-free)
    # Record `(expr, slot, on_start_non_loop)`.
    eq_map: dict[str, list[tuple[Expr, int, bool]]] = {p: [] for p in all_params}
    for slot, on_start, on_loop, c in tagged_guards:
        if not isinstance(c, Cmp) or c.op != "==":
            continue
        ps = collect_params(c)
        if len(ps) == 1:
            p = next(iter(ps))
            iso = _isolate_single_param(c, p, theory=theory)
            if iso is not None and iso[0] == "==":
                eq_map[p].append((iso[1], slot, on_start and not on_loop))

    # Iterative substitution of equality-bound parameters, respecting slot scoping:
    # A constant/attr-free equality can be substituted into ANY slot; an attr-referencing
    # equality is only substituted within the SAME `source_slot` so start.age is never
    # aliased with cur.age on a different transition!
    resolved_eq: dict[str, tuple[Expr, int, bool]] = {}

    def _scope_safe_sub_for_slot(target_slot: int) -> dict[str, Expr]:
        out: dict[str, Expr] = {}
        for k, (eq_e, eq_slot, _) in resolved_eq.items():
            if (not collect_attrs(eq_e) and not collect_regs(eq_e)) or eq_slot == target_slot:
                out[k] = eq_e
        return out

    changed = True
    while changed:
        changed = False
        for p in all_params:
            if p in resolved_eq:
                continue
            for expr, eq_slot, on_s in eq_map[p]:
                if not collect_params(expr):
                    resolved_eq[p] = (expr, eq_slot, on_s)
                    changed = True
                    break
        if not changed:
            for slot, on_start, on_loop, c in tagged_guards:
                if not isinstance(c, Cmp) or c.op != "==":
                    continue
                sub_dict = _scope_safe_sub_for_slot(slot)
                c_sub = substitute_expr(c, params=sub_dict) if sub_dict else c
                ps = collect_params(c_sub)
                if len(ps) == 1:
                    p = next(iter(ps))
                    if p not in resolved_eq:
                        iso = _isolate_single_param(c_sub, p, theory=theory)
                        if iso is not None and iso[0] == "==":
                            resolved_eq[p] = (iso[1], slot, on_start and not on_loop)
                            eq_map[p].append((iso[1], slot, on_start and not on_loop))
                            changed = True

    # Pass 2: classify all constraints for each parameter after scope-safe equality substitution
    lower_bounds: dict[str, list[BoundSpec]] = {p: [] for p in all_params}
    upper_bounds: dict[str, list[BoundSpec]] = {p: [] for p in all_params}
    neq_bounds: dict[str, list[Expr]] = {p: [] for p in all_params}
    extra_constraints: dict[str, list[Expr]] = {p: [] for p in all_params}
    def_attrs_by_param: dict[str, set[str]] = {p: set() for p in all_params}
    residual: list[Expr] = []
    tagged_residuals: list[TaggedConstraint] = []
    has_uneliminated_nonlinear = False
    has_uneliminated_coupled = False

    def _add_residual(slot: int, on_start: bool, on_loop: bool, expr: Expr) -> None:
        residual.append(expr)
        tagged_residuals.append(TaggedConstraint(slot, on_start, on_loop, expr))

    for slot, on_start, on_loop, c in tagged_guards:
        orig_ps = collect_params(c)
        for p in orig_ps:
            def_attrs_by_param[p].update(collect_attrs(c))

        if not orig_ps:
            _add_residual(slot, on_start, on_loop, c)
            continue

        sub_dict = _scope_safe_sub_for_slot(slot)
        c_sub = substitute_expr(c, params=sub_dict) if sub_dict else c
        rem_ps = collect_params(c_sub)

        if not rem_ps:
            # All parameters in this constraint were eliminated via scope-safe equality substitution!
            if isinstance(c_sub, Cmp) and c_sub.op == "==" and c_sub.left == c_sub.right:
                continue
            _add_residual(slot, on_start, on_loop, c_sub)
            for p in orig_ps:
                if c_sub not in extra_constraints[p]:
                    extra_constraints[p].append(c_sub)
            continue

        if len(rem_ps) == 1 and isinstance(c_sub, Cmp):
            p = next(iter(rem_ps))
            iso = _isolate_single_param(c_sub, p, theory=theory)
            if iso is not None:
                op, rhs = iso
                if op == ">=":
                    lower_bounds[p].append(BoundSpec(rhs, strict=False, source_slot=slot, on_start=on_start, on_loop=on_loop))
                    continue
                if op == ">":
                    lower_bounds[p].append(BoundSpec(rhs, strict=True, source_slot=slot, on_start=on_start, on_loop=on_loop))
                    continue
                if op == "<=":
                    upper_bounds[p].append(BoundSpec(rhs, strict=False, source_slot=slot, on_start=on_start, on_loop=on_loop))
                    continue
                if op == "<":
                    upper_bounds[p].append(BoundSpec(rhs, strict=True, source_slot=slot, on_start=on_start, on_loop=on_loop))
                    continue
                if op == "!=":
                    neq_bounds[p].append(rhs)
                    continue
                if op == "==" and p in resolved_eq:
                    extra_constraints[p].append(c_sub)
                    _add_residual(slot, on_start, on_loop, c_sub)
                    continue
            # Nonlinear or modulo in single remaining parameter `p`
            extra_constraints[p].append(c_sub)
            if p not in resolved_eq:
                has_uneliminated_nonlinear = True
            _add_residual(slot, on_start, on_loop, c_sub)
            continue

        # Multiple remaining parameters (or non-Cmp expression):
        # If all remaining parameters except ONE are equality-bound (cross-slot), we can still
        # isolate the single non-equality parameter as a dependent bound!
        non_eq_ps = [p for p in sorted(rem_ps) if p not in resolved_eq]
        if len(non_eq_ps) == 1 and isinstance(c_sub, Cmp):
            target = non_eq_ps[0]
            iso = _isolate_single_param(c_sub, target, theory=theory)
            if iso is not None:
                op, rhs = iso
                if op == ">=":
                    lower_bounds[target].append(BoundSpec(rhs, strict=False, source_slot=slot, on_start=on_start, on_loop=on_loop))
                    continue
                if op == ">":
                    lower_bounds[target].append(BoundSpec(rhs, strict=True, source_slot=slot, on_start=on_start, on_loop=on_loop))
                    continue
                if op == "<=":
                    upper_bounds[target].append(BoundSpec(rhs, strict=False, source_slot=slot, on_start=on_start, on_loop=on_loop))
                    continue
                if op == "<":
                    upper_bounds[target].append(BoundSpec(rhs, strict=True, source_slot=slot, on_start=on_start, on_loop=on_loop))
                    continue
                if op == "!=":
                    neq_bounds[target].append(rhs)
                    continue

        dec = decompose_linear_in_params(BinOp("-", c_sub.left, c_sub.right)) if isinstance(c_sub, Cmp) else None
        if dec is not None:
            if non_eq_ps:
                has_uneliminated_coupled = True
        else:
            if non_eq_ps:
                has_uneliminated_nonlinear = True
        for p in rem_ps:
            extra_constraints[p].append(c_sub)
        _add_residual(slot, on_start, on_loop, c_sub)

    param_specs: dict[str, ParamSpec] = {}
    for p in all_params:
        lbs = tuple(lower_bounds[p])
        ubs = tuple(upper_bounds[p])
        neqs = tuple(neq_bounds[p])
        extras = tuple(extra_constraints[p])
        if p in resolved_eq:
            eq_expr, eq_slot, eq_on_start = resolved_eq[p]
            other_eqs = tuple(e for e, _, _ in eq_map[p] if e != eq_expr)
            param_specs[p] = ParamSpec(
                name=p,
                theory=theory,
                kind="equality",
                equality_expr=eq_expr,
                equality_slot=eq_slot,
                extra_equalities=other_eqs,
                equality_on_start=eq_on_start,
                lower_bounds=lbs,
                upper_bounds=ubs,
                neq_bounds=neqs,
                extra_constraints=extras,
                witness_rule="equality",
                definedness_attrs=frozenset(def_attrs_by_param[p]),
            )
            continue

        has_nonlin_for_p = any(
            not (isinstance(ec, Cmp) and decompose_linear_in_params(BinOp("-", ec.left, ec.right)) is not None)
            for ec in extras
            if p in collect_params(ec)
        )
        has_coupled_for_p = any(
            len([q for q in collect_params(ec) if q not in resolved_eq]) > 1
            for ec in extras
            if p in collect_params(ec)
        )

        if has_nonlin_for_p:
            kind: ParamKind = "nonlinear"
            wrule: WitnessRule = "solver_required"
        elif has_coupled_for_p:
            kind = "coupled_linear"
            wrule = "solver_required"
        elif lbs and ubs:
            kind = "interval"
            wrule = "tight_lower" if not any(b.strict for b in lbs) or theory == "INT" else "midpoint"
        elif lbs:
            kind = "lower_bounded"
            wrule = "tight_lower"
        elif ubs:
            kind = "upper_bounded"
            wrule = "tight_upper"
        else:
            kind = "unconstrained"
            wrule = "zero"

        param_specs[p] = ParamSpec(
            name=p,
            theory=theory,
            kind=kind,
            equality_expr=None,
            equality_slot=None,
            extra_equalities=(),
            equality_on_start=False,
            lower_bounds=lbs,
            upper_bounds=ubs,
            neq_bounds=neqs,
            extra_constraints=extras,
            witness_rule=wrule,
            definedness_attrs=frozenset(def_attrs_by_param[p]),
        )

    # Elimination order: equality-bound params first, then independent linear bounds, then others
    eq_order = [p for p in all_params if param_specs[p].kind == "equality"]
    lin_order = [
        p for p in all_params
        if param_specs[p].kind in ("lower_bounded", "upper_bounded", "interval", "unconstrained")
    ]
    rem_order = [p for p in all_params if p not in eq_order and p not in lin_order]
    order = tuple(eq_order + lin_order + rem_order)

    eliminated = not has_uneliminated_nonlinear and not has_uneliminated_coupled and all(
        param_specs[p].witness_rule != "solver_required" for p in all_params
    )

    return ParamPlan(
        theory=theory,
        params=param_specs,
        elimination_order=order,
        residual_constraints=tuple(residual),
        tagged_residuals=tuple(tagged_residuals),
        definedness_atoms=def_atoms,
        eliminated_without_solver=eliminated,
    )


# ---------------------------------------------------------------------------
# Exact Ground Constraint Solver (for Oracle & Runtime Witness Verification)
# ---------------------------------------------------------------------------

def _eval_ground_value(expr: Expr, env: Mapping[str, Any], theory: Theory) -> Any:
    """Evaluate an attribute/register-free expression given parameter assignments `env`."""
    if isinstance(expr, BoolLit):
        return expr.value
    if isinstance(expr, IntLit):
        return int(expr.value) if theory == "INT" else Fraction(expr.value)
    if isinstance(expr, FloatLit):
        return int(expr.value) if theory == "INT" else Fraction(repr(float(expr.value)))
    if isinstance(expr, StrLit):
        return expr.value
    if isinstance(expr, ParamRef):
        if expr.name not in env:
            raise KeyError(f"Unassigned parameter ?{expr.name}")
        return env[expr.name]
    if isinstance(expr, UnaryOp):
        v = _eval_ground_value(expr.operand, env, theory)
        if v is None:
            return False if expr.op == "not" else None
        if expr.op == "not":
            return not bool(v)
        if expr.op == "-":
            return -v
        return +v
    if isinstance(expr, BinOp):
        l = _eval_ground_value(expr.left, env, theory)
        r = _eval_ground_value(expr.right, env, theory)
        if l is None or r is None:
            return None
        if expr.op == "+":
            return l + r
        if expr.op == "-":
            return l - r
        if expr.op == "*":
            return l * r
        if expr.op == "/":
            if r == 0:
                return None
            return int(l // r) if theory == "INT" else Fraction(l, r)
        if expr.op == "%":
            if r == 0:
                return None
            return int(l) % int(r)
    if isinstance(expr, IntCeilDiv):
        num = _eval_ground_value(expr.num, env, theory)
        den = _eval_ground_value(expr.den, env, theory)
        if num is None or den is None or den == 0:
            return None
        return -(-int(num) // int(den))
    if isinstance(expr, IntFloorDiv):
        num = _eval_ground_value(expr.num, env, theory)
        den = _eval_ground_value(expr.den, env, theory)
        if num is None or den is None or den == 0:
            return None
        return int(num) // int(den)
    if isinstance(expr, Cmp):
        l = _eval_ground_value(expr.left, env, theory)
        r = _eval_ground_value(expr.right, env, theory)
        if l is None or r is None:
            return False
        if expr.op == "==":
            return l == r
        if expr.op == "!=":
            return l != r
        if expr.op == "<":
            return l < r
        if expr.op == "<=":
            return l <= r
        if expr.op == ">":
            return l > r
        if expr.op == ">=":
            return l >= r
    if isinstance(expr, LogicOp):
        if expr.op == "and":
            return all(bool(_eval_ground_value(o, env, theory)) for o in expr.operands)
        return any(bool(_eval_ground_value(o, env, theory)) for o in expr.operands)
    raise TypeError(f"Cannot evaluate non-ground expression node: {expr!r}")


def _to_fraction(val: Any) -> Fraction:
    if isinstance(val, Fraction):
        return val
    if isinstance(val, int):
        return Fraction(val)
    if isinstance(val, float):
        return Fraction(repr(float(val)))
    raise TypeError(f"Expected numeric value, got {val!r}")


def _to_public_number(val: Fraction | int, theory: Theory) -> int | float:
    if theory == "INT":
        if isinstance(val, int):
            return val
        assert val.denominator == 1
        return int(val.numerator)
    if isinstance(val, int):
        return val
    if val.denominator == 1:
        return int(val.numerator)
    return float(val)


_NEGATED_CMP_OP: dict[str, Literal["==", "!=", "<", "<=", ">", ">="]] = {
    "==": "!=",
    "!=": "==",
    "<": ">=",
    "<=": ">",
    ">": "<=",
    ">=": "<",
}


def _negate_bool_expr(expr: Expr) -> Expr:
    """Push boolean negation inward (De Morgan + comparison complement)."""
    if isinstance(expr, BoolLit):
        return BoolLit(not expr.value)
    if isinstance(expr, UnaryOp) and expr.op == "not":
        return expr.operand
    if isinstance(expr, Cmp):
        return Cmp(_NEGATED_CMP_OP[expr.op], expr.left, expr.right)
    if isinstance(expr, LogicOp):
        dual_op: Literal["and", "or"] = "or" if expr.op == "and" else "and"
        return LogicOp(dual_op, tuple(_negate_bool_expr(o) for o in expr.operands))
    return UnaryOp("not", expr)


def _expand_dnf_branches(exprs: Sequence[Expr], *, max_branches: int = 256) -> list[list[Expr]]:
    """Expand a conjunction of boolean expressions into DNF conjunction branches."""
    branches: list[list[Expr]] = [[]]
    queue: list[Expr] = list(exprs)
    while queue:
        cur = queue.pop(0)
        if isinstance(cur, BoolLit):
            if not cur.value:
                return []
            continue
        if isinstance(cur, UnaryOp) and cur.op == "not":
            neg = _negate_bool_expr(cur.operand)
            if not (isinstance(neg, UnaryOp) and neg.op == "not"):
                queue.insert(0, neg)
                continue
        if isinstance(cur, LogicOp) and cur.op == "and":
            queue = list(cur.operands) + queue
            continue
        if isinstance(cur, LogicOp) and cur.op == "or":
            next_branches: list[list[Expr]] = []
            for base in branches:
                for opt in cur.operands:
                    sub_branches = _expand_dnf_branches([opt], max_branches=max_branches)
                    for sb in sub_branches:
                        next_branches.append(base + sb)
                        if len(next_branches) > max_branches:
                            return next_branches
            branches = next_branches
            if not branches:
                return []
            continue
        for b in branches:
            b.append(cur)
    return branches


def solve_ground_constraints(
    constraints: Sequence[Expr],
    params: Sequence[str],
    theory: Theory,
) -> dict[str, int | float] | None:
    """Solve a conjunction of ground-attribute parameter constraints over `INT` or `REAL`.

    Uses exact `Fraction`/`int` arithmetic with:
      0. DNF branch search for disjunctive (`or`) / negated boolean parameter constraints,
      1. Equality propagation (iteratively solving single-variable linear equalities),
      2. Exact 1D interval projection + Fourier-Motzkin elimination for multi-variable LRA/LIA,
      3. Canonical tight-lower-bound witness extraction (matching Z3 simplex vertices),
      4. Full verification of all residual modulo / nonlinear / `!=` constraints.

    Returns a witness dict `{param_name: value}` if satisfiable, else `None`.
    """
    flat: list[Expr] = []
    for c in constraints:
        flat.extend(conjuncts(c))

    # Immediate check of parameter-free constraints
    param_constraints: list[Expr] = []
    for c in flat:
        if not collect_params(c):
            if not _eval_ground_value(c, {}, theory):
                return None
        else:
            param_constraints.append(c)

    # Handle disjunctive / negated boolean parameter constraints via DNF branch search
    has_disj_or_not = any(
        (isinstance(c, LogicOp) and c.op == "or")
        or (isinstance(c, UnaryOp) and c.op == "not")
        for c in param_constraints
    )
    if has_disj_or_not:
        for branch in _expand_dnf_branches(param_constraints):
            sol = _solve_conjunctive_ground_constraints(branch, params, theory)
            if sol is not None:
                return sol
        return None

    return _solve_conjunctive_ground_constraints(param_constraints, params, theory)


def _solve_conjunctive_ground_constraints(
    flat: Sequence[Expr],
    params: Sequence[str],
    theory: Theory,
) -> dict[str, int | float] | None:
    remaining: list[Expr] = []
    for c in flat:
        if not collect_params(c):
            if not _eval_ground_value(c, {}, theory):
                return None
        else:
            remaining.append(c)

    env: dict[str, Any] = {}
    all_params = list(dict.fromkeys(params))

    # Step 1: Iterative equality propagation
    def _num_lit(val: Fraction) -> Expr:
        if val.denominator == 1:
            return IntLit(val.numerator)
        return BinOp("/", IntLit(val.numerator), IntLit(val.denominator))

    changed = True
    while changed:
        changed = False
        next_rem: list[Expr] = []
        for c in remaining:
            sub_map = {k: _num_lit(_to_fraction(v)) for k, v in env.items()}
            c_sub = substitute_expr(c, params=sub_map) if sub_map else c
            ps = collect_params(c_sub)
            if not ps:
                if not _eval_ground_value(c_sub, {}, theory):
                    return None
                continue
            if len(ps) == 1 and isinstance(c_sub, Cmp) and c_sub.op == "==":
                p = next(iter(ps))
                dec = decompose_linear_in_params(BinOp("-", c_sub.left, c_sub.right))
                if dec is not None and p in dec[0] and dec[0][p] != 0:
                    coeff = dec[0][p]
                    rest_val = _to_fraction(_eval_ground_value(dec[1], {}, "REAL"))
                    val = -rest_val / coeff
                    if theory == "INT":
                        if val.denominator != 1:
                            return None
                        env[p] = int(val.numerator)
                    else:
                        env[p] = val
                    changed = True
                    continue
            next_rem.append(c_sub)
        remaining = next_rem

    unassigned = [p for p in all_params if p not in env]
    if not unassigned:
        # Verify all constraints against `env`
        for c in flat:
            if not _eval_ground_value(c, env, theory):
                return None
        return {p: _to_public_number(env[p], theory) for p in all_params}

    # Step 2: Separate linear inequalities on unassigned params vs extra (modulo/nonlinear/neq)
    # Represent each linear inequality as `(coeffs: dict[str, Fraction], rhs: Fraction, strict: bool)`
    # meaning `sum(c[p] * p) <= rhs` (or `< rhs` if strict).
    linear_ineqs: list[tuple[dict[str, Fraction], Fraction, bool]] = []
    neq_constraints: list[tuple[str, Fraction]] = []
    extra_checks: list[Expr] = []

    for c in remaining:
        if isinstance(c, Cmp):
            dec = decompose_linear_in_params(BinOp("-", c.left, c.right))
            if dec is not None:
                coeffs, rest = dec
                rest_val = _to_fraction(_eval_ground_value(rest, {}, "REAL"))
                # Constraint is `sum(coeffs[p] * p) + rest_val <op> 0`
                # i.e. `sum(coeffs[p] * p) <op> -rest_val`
                rhs = -rest_val
                if c.op == "<=":
                    linear_ineqs.append((coeffs, rhs, False))
                    continue
                if c.op == "<":
                    linear_ineqs.append((coeffs, rhs, True))
                    continue
                if c.op == ">=":
                    linear_ineqs.append(({k: -v for k, v in coeffs.items()}, -rhs, False))
                    continue
                if c.op == ">":
                    linear_ineqs.append(({k: -v for k, v in coeffs.items()}, -rhs, True))
                    continue
                if c.op == "==":
                    linear_ineqs.append((coeffs, rhs, False))
                    linear_ineqs.append(({k: -v for k, v in coeffs.items()}, -rhs, False))
                    continue
                if c.op == "!=" and len(coeffs) == 1:
                    k, v = next(iter(coeffs.items()))
                    neq_constraints.append((k, rhs / v))
                    continue
        extra_checks.append(c)

    # Step 3: Solve linear system by Fourier-Motzkin elimination + back-substitution
    solved_lin = _solve_linear_fm(linear_ineqs, neq_constraints, unassigned, theory)
    if solved_lin is None:
        return None
    env.update(solved_lin)

    # Step 4: Verify all original constraints (including any extra modulo/nonlinear checks)
    for c in flat:
        if not _eval_ground_value(c, env, theory):
            return None
    return {p: _to_public_number(env[p], theory) for p in all_params}


def _ceil_strict(x: Fraction) -> int:
    """Smallest integer strictly greater than `x`."""
    return math.floor(x) + 1


def _floor_strict(x: Fraction) -> int:
    """Largest integer strictly less than `x`."""
    return math.ceil(x) - 1


def _pick_1d_witness(
    lbs: list[tuple[Fraction, bool]],
    ubs: list[tuple[Fraction, bool]],
    forbidden: set[Fraction],
    theory: Theory,
) -> Fraction | int | None:
    """Pick a canonical witness in `[max_lb, min_ub]` respecting strictness & `forbidden`."""
    if theory == "INT":
        lo: int | None = None
        for val, strict in lbs:
            cand = _ceil_strict(val) if strict else math.ceil(val)
            lo = cand if lo is None else max(lo, cand)
        hi: int | None = None
        for val, strict in ubs:
            cand = _floor_strict(val) if strict else math.floor(val)
            hi = cand if hi is None else min(hi, cand)
        if lo is not None and hi is not None and lo > hi:
            return None
        forb_int = {int(f.numerator) for f in forbidden if f.denominator == 1}
        if lo is not None:
            w = lo
            while w in forb_int:
                w += 1
                if hi is not None and w > hi:
                    return None
            return w
        if hi is not None:
            w = hi
            while w in forb_int:
                w -= 1
            return w
        w = 0
        while w in forb_int:
            w += 1
        return w

    # REAL theory (exact Fraction)
    best_lb: tuple[Fraction, bool] | None = None
    for val, strict in lbs:
        if best_lb is None or val > best_lb[0] or (val == best_lb[0] and strict and not best_lb[1]):
            best_lb = (val, strict)
    best_ub: tuple[Fraction, bool] | None = None
    for val, strict in ubs:
        if best_ub is None or val < best_ub[0] or (val == best_ub[0] and strict and not best_ub[1]):
            best_ub = (val, strict)

    if best_lb is not None and best_ub is not None:
        if best_lb[0] > best_ub[0]:
            return None
        if best_lb[0] == best_ub[0]:
            if best_lb[1] or best_ub[1] or best_lb[0] in forbidden:
                return None
            return best_lb[0]
        # Non-empty open/closed interval (best_lb[0] < best_ub[0])
        if not best_lb[1] and best_lb[0] not in forbidden:
            return best_lb[0]
        if not best_ub[1] and best_ub[0] not in forbidden:
            return best_ub[0]
        mid = (best_lb[0] + best_ub[0]) / 2
        while mid in forbidden:
            mid = (mid + best_ub[0]) / 2
        return mid

    if best_lb is not None:
        w = best_lb[0] if not best_lb[1] else best_lb[0] + 1
        while w in forbidden:
            w += 1
        return w

    if best_ub is not None:
        w = best_ub[0] if not best_ub[1] else best_ub[0] - 1
        while w in forbidden:
            w -= 1
        return w

    w = Fraction(0)
    while w in forbidden:
        w += 1
    return w


def _solve_linear_fm(
    ineqs: list[tuple[dict[str, Fraction], Fraction, bool]],
    neqs: list[tuple[str, Fraction]],
    variables: list[str],
    theory: Theory,
) -> dict[str, Fraction | int] | None:
    """Fourier-Motzkin elimination with back-substitution for exact linear feasibility."""
    if not variables:
        for coeffs, rhs, strict in ineqs:
            assert not coeffs
            if strict:
                if not (Fraction(0) < rhs):
                    return None
            else:
                if not (Fraction(0) <= rhs):
                    return None
        return {}

    var = variables[-1]
    rest_vars = variables[:-1]

    pos: list[tuple[dict[str, Fraction], Fraction, bool]] = []  # var <= rhs - sum
    neg: list[tuple[dict[str, Fraction], Fraction, bool]] = []  # var >= sum - rhs
    zero: list[tuple[dict[str, Fraction], Fraction, bool]] = []

    for coeffs, rhs, strict in ineqs:
        c = coeffs.get(var, Fraction(0))
        if c == 0:
            zero.append((coeffs, rhs, strict))
        elif c > 0:
            norm = {k: v / c for k, v in coeffs.items() if k != var}
            pos.append((norm, rhs / c, strict))
        else:
            ac = -c
            norm = {k: v / ac for k, v in coeffs.items() if k != var}
            neg.append((norm, rhs / ac, strict))

    # Project out `var`
    projected = list(zero)
    for p_c, p_r, p_s in pos:
        for n_c, n_r, n_s in neg:
            comb: dict[str, Fraction] = dict(p_c)
            for k, v in n_c.items():
                nv = comb.get(k, Fraction(0)) + v
                if nv == 0:
                    comb.pop(k, None)
                else:
                    comb[k] = nv
            projected.append((comb, p_r + n_r, p_s or n_s))

    sub_sol = _solve_linear_fm(projected, neqs, rest_vars, theory)
    if sub_sol is None:
        return None

    # Substitute `sub_sol` into bounds for `var`
    ubs: list[tuple[Fraction, bool]] = []
    for p_c, p_r, p_s in pos:
        val = p_r - sum((v * _to_fraction(sub_sol[k]) for k, v in p_c.items()), Fraction(0))
        ubs.append((val, p_s))

    lbs: list[tuple[Fraction, bool]] = []
    for n_c, n_r, n_s in neg:
        # `-var + sum(n_c * x) <= n_r` => `var >= sum(n_c * x) - n_r`
        val = sum((v * _to_fraction(sub_sol[k]) for k, v in n_c.items()), Fraction(0)) - n_r
        lbs.append((val, n_s))

    forbidden = {fv for fk, fv in neqs if fk == var}
    w = _pick_1d_witness(lbs, ubs, forbidden, theory)
    if w is None:
        return None
    sub_sol[var] = w
    return sub_sol


# ---------------------------------------------------------------------------
# Exact Verified D1-D12 Parameter Elimination Formulas (Fixes C1-C7)
# Ref: Translate/expressiveness-formal-semantics-and-experiment-translation.md §§5.3-5.4
# ---------------------------------------------------------------------------

def d1_exact(
    points: Sequence[tuple[float | None, float | None]],
    C: float,
    *,
    R: float | None = None,
    complex_profile: bool = False,
    center_indices: Sequence[int] | None = None,
) -> bool:
    """D1 (LRA): Manhattan center `(x, y)` within radius `C` (+ optional complex drift `R`)."""
    if not points:
        raise ValueError("A graph path must contain its start node")
    a0, b0 = points[0]
    if a0 is None or b0 is None:
        return False
    if center_indices is None:
        # complex start node only initializes registers (??sx, ??sy); simple checks start too
        idxs = list(range(1 if complex_profile else 0, len(points)))
    else:
        idxs = list(center_indices)
    if complex_profile:
        if R is None:
            raise ValueError("D1 complex_profile requires R (range_threshold)")
        for a, b in points[1:]:
            if a is None or b is None:
                return False
            if abs(a - a0) + abs(b - b0) > R:
                return False
    if not idxs:
        return True
    us: list[float] = []
    vs: list[float] = []
    for i in idxs:
        a, b = points[i]
        if a is None or b is None:
            return False
        us.append(a + b)
        vs.append(a - b)
    return (max(us) - min(us) <= 2 * C) and (max(vs) - min(vs) <= 2 * C)


def d2_exact(
    points: Sequence[tuple[float | None, float | None]],
    C: float,
    *,
    R: float | None = None,
    complex_profile: bool = False,
) -> bool:
    """D2 (LRA, parameter-free): Start register `(A0, B0)`, `a_i != A0`, Manhattan <= C."""
    if not points:
        raise ValueError("A graph path must contain its start node")
    a0, b0 = points[0]
    if a0 is None or b0 is None:
        return False
    for a, b in points[1:]:
        if a is None or b is None:
            return False
        if a == a0 or abs(a - a0) + abs(b - b0) > C:
            return False
        if complex_profile:
            if R is None:
                raise ValueError("D2 complex_profile requires R")
            if abs(a - a0) > R or abs(b - b0) > R:
                return False
    return True


def d3_exact(
    a_values: Sequence[float | None],
    S: float,
    E: float,
    *,
    R: float | None = None,
    complex_profile: bool = False,
    center_indices: Sequence[int] | None = None,
    end_indices: Sequence[int] | None = None,
) -> bool:
    """D3 (LRA): Interval center `x` with `|a_i - x| <= S` (i in I) and `x <= a_j - E` (j in J)."""
    if not a_values:
        raise ValueError("A graph path must contain its start node")
    a0 = a_values[0]
    if a0 is None:
        return False
    I = list(range(len(a_values))) if center_indices is None else list(center_indices)
    J = list(end_indices) if end_indices is not None else []
    if complex_profile:
        if R is None:
            raise ValueError("D3 complex_profile requires R")
        for a in a_values[1:]:
            if a is None or abs(a - a0) > R:
                return False
    lowers: list[float] = []
    uppers: list[float] = []
    for i in I:
        ai = a_values[i]
        if ai is None:
            return False
        lowers.append(ai - S)
        uppers.append(ai + S)
    for j in J:
        aj = a_values[j]
        if aj is None:
            return False
        uppers.append(aj - E)
    if not lowers or not uppers:
        return True
    return max(lowers) <= min(uppers)


def d4_exact(
    a_values: Sequence[int | None],
    R: int,
    *,
    complex_profile: bool = False,
) -> bool:
    """D4 (LIA): Exact integer parameter elimination (fixes C1 and C3).

    Requires `n >= 1`, `L = max(1, max |a_i - a_{i-1}|) <= R`, `2 * L <= |a_n - a_0|`,
    all `|a_i - a_0| <= R`, and (for complex) `a_i >= a_{i-1}`.
    """
    if not a_values:
        raise ValueError("A graph path must contain its start node")
    if any(v is None for v in a_values):
        return False
    vals = [int(v) for v in a_values]  # type: ignore[arg-type]
    if len(vals) < 2:
        return False
    deltas = [abs(b - a) for a, b in zip(vals, vals[1:])]
    lower = max([1] + deltas)
    return (
        all(abs(v - vals[0]) <= R for v in vals[1:])
        and (not complex_profile or all(a <= b for a, b in zip(vals, vals[1:])))
        and lower <= R
        and 2 * lower <= abs(vals[-1] - vals[0])
    )


def d5_exact(
    diffs: Sequence[int | None],
    R: int,
    S: int,
    E: int,
    *,
    complex_profile: bool = False,
) -> bool:
    """D5 (LIA): Exact integer parameter elimination (fixes C4 and C7).

    Does NOT add any spurious `|d_i - d_0| <= R` drift constraint.
    `E` must be the exact endpoint gap from the source formula (scaled or unscaled per mode).
    """
    if not diffs:
        raise ValueError("A graph path must contain its start node")
    if any(d is None for d in diffs):
        return False
    ds = [int(d) for d in diffs]  # type: ignore[arg-type]
    lo = max([1] + [d - R for d in ds])
    hi = min([R] + [d + R for d in ds])
    return (
        all(abs(b - a) <= S for a, b in zip(ds, ds[1:]))
        and (not complex_profile or all(d >= ds[0] for d in ds[1:]))
        and (lo <= min(hi, ds[-1] - E) or max(lo, ds[-1] + E) <= hi)
    )


def d6_exact(
    a_values: Sequence[int | None],
    *,
    Rp: int,
    Es: int,
    R: int,
    E: int,
    slot3_indices: Sequence[int] = (),
    complex_profile: bool = False,
) -> bool:
    """D6 (LIA): Exact integer target crossing elimination across `c in {1..n}`."""
    if not a_values:
        raise ValueError("A graph path must contain its start node")
    if any(v is None for v in a_values):
        return False
    vals = [int(v) for v in a_values]  # type: ignore[arg-type]
    n = len(vals) - 1
    if n < 1:
        return False
    if complex_profile and any(abs(v - vals[0]) > R for v in vals[1:]):
        return False
    J = set(slot3_indices)
    for c in range(1, n + 1):
        # Monotonicity before/after crossing `c`
        if any(vals[i - 1] > vals[i] for i in range(1, c)):
            continue
        if any(vals[i] > vals[i - 1] for i in range(c + 1, n + 1)):
            continue
        lowers = [1, vals[0], vals[c - 1], vals[c] - E, vals[n] - E]
        lowers.extend(vals[i] for i in range(1, c))
        lowers.extend(vals[i] - Es for i in J if i != c)
        uppers = [Rp, vals[c], vals[n] + E]
        uppers.extend(vals[i] for i in range(c + 1, n + 1))
        uppers.extend(vals[i] + Es for i in J if i != c)
        if max(lowers) <= min(uppers):
            return True
    return False


def _check_slot_mono(
    values: Sequence[float | None],
    slots: Sequence[int],
    R: float,
) -> bool:
    """Exact complex-profile slot-indexed monotonic register check (`M0..M3`, fixes C2)."""
    if not values or values[0] is None:
        return False
    m0 = values[0]
    m = {0: m0, 1: m0, 2: m0, 3: m0}
    for v, s in zip(values[1:], slots):
        if v is None:
            return False
        if s in (1, 2, 3):
            m[s] = v
            if m[s] < m[s - 1] or (m[s] - m[0]) > R:
                return False
    return True


def d7_exact(
    points: Sequence[tuple[float | None, float | None]],
    *,
    R: float | None = None,
    slots: Sequence[int] = (),
    complex_profile: bool = False,
) -> bool:
    """D7 (NRA): `(a - A0)^2 + (b - B0)^2 <= g^2`, always SAT for defined `(a, b)`."""
    if not points or any(a is None or b is None for a, b in points):
        return False
    if complex_profile:
        if R is None:
            raise ValueError("D7 complex_profile requires R")
        return (
            _check_slot_mono([p[0] for p in points], slots, R)
            and _check_slot_mono([p[1] for p in points], slots, R)
        )
    return True


def d8_exact(
    points: Sequence[tuple[float | None, float | None]],
    *,
    R: float | None = None,
    slots: Sequence[int] = (),
    complex_profile: bool = False,
) -> bool:
    """D8 (NRA): `a * b <= g * A0`; SAT iff `A0 != 0` or every step has `a * b <= 0`."""
    if not points or any(a is None or b is None for a, b in points):
        return False
    a0 = points[0][0]
    assert a0 is not None
    if a0 == 0:
        if any((a * b) > 0 for a, b in points[1:]):  # type: ignore[operator]
            return False
    if complex_profile:
        if R is None:
            raise ValueError("D8 complex_profile requires R")
        return (
            _check_slot_mono([p[0] for p in points], slots, R)
            and _check_slot_mono([p[1] for p in points], slots, R)
        )
    return True


def d9_exact(
    points: Sequence[tuple[float | None, float | None]],
    *,
    R: float | None = None,
    slots: Sequence[int] = (),
    complex_profile: bool = False,
) -> bool:
    """D9 (NRA): `(a - A0)^2 <= g * B0` (fixes C5: `b_i` for `i >= 1` is NOT required!)."""
    if not points:
        return False
    a0, b0 = points[0]
    if a0 is None or b0 is None:
        return False
    if any(p[0] is None for p in points[1:]):
        return False
    if b0 == 0 and any(p[0] != a0 for p in points[1:]):
        return False
    if complex_profile:
        if R is None:
            raise ValueError("D9 complex_profile requires R")
        return _check_slot_mono([p[0] for p in points], slots, R)
    return True


def d10_exact(
    a_values: Sequence[int | None],
    *,
    R: int | None = None,
    slots: Sequence[int] = (),
    complex_profile: bool = False,
) -> bool:
    """D10 (NIA): `(a - A0)^2 <= g^2`, `g in Z` (fixes C2 and C6: `b` is NOT required!)."""
    if not a_values or any(a is None for a in a_values):
        return False
    if complex_profile:
        if R is None:
            raise ValueError("D10 complex_profile requires R")
        return _check_slot_mono(a_values, slots, R)
    return True


def d11_exact(a_values: Sequence[int | None]) -> bool:
    """D11 (NIA): `a * A0 <= g * t`, `g, t in Z`; always SAT for defined `a` (`t=1`)."""
    return bool(a_values) and all(a is not None for a in a_values)


def d12_exact(
    points: Sequence[tuple[int | None, int | None]],
    *,
    R: int | None = None,
    slots: Sequence[int] = (),
    complex_profile: bool = False,
) -> bool:
    """D12 (NIA): `a * b + A0 * g <= t * B0`, `g, t in Z`; SAT iff `(A0, B0) != (0, 0)` or `a*b <= 0`."""
    if not points or any(a is None or b is None for a, b in points):
        return False
    a0, b0 = points[0]
    if a0 == 0 and b0 == 0:
        if any((a * b) > 0 for a, b in points[1:]):  # type: ignore[operator]
            return False
    if complex_profile:
        if R is None:
            raise ValueError("D12 complex_profile requires R")
        return (
            _check_slot_mono([p[0] for p in points], slots, R)
            and _check_slot_mono([p[1] for p in points], slots, R)
        )
    return True


# ---------------------------------------------------------------------------
# General Real-Polynomial Cell-Covering QE Specification Record
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RealPolyCellCoveringSpec:
    """Formal specification of the general real-polynomial cell-covering QE construction.

    Ref: `Translate/unbounded-remp-native-query-translation.md` §§3-4.
    For any real-polynomial REMP with parameter vector `p in R^k` and guard family `G`:
      1. Every finite graph induces a finite family of sign-invariant CAD/sample cells
         partitioning `R^k` (real closed field QE / Collins-Basu-Pollack-Roy).
      2. A path `pi` is accepted iff there exists a single cell `C` (equivalently a single
         algebraic sample point `mu_C in C`) such that all guards along `pi` hold at `mu_C`.
      3. This reduces unbounded real-polynomial REMP evaluation to finite-state reachability
         parameterized by the finite cell/sign-condition summary (NL data complexity for fixed
         query, though compile-time CAD blowup is doubly exponential in `k` and IEEE-754
         float64 products do not automatically realize exact RCF arithmetic).
      4. Does NOT directly apply to general NIA (undecidable by Hilbert's 10th problem).
    """
    theory: Literal["LRA", "NRA"]
    parameter_count: int
    guard_count: int
    decidable: bool = True
    exact_float64_safe: bool = False
    reference: str = "Translate/unbounded-remp-native-query-translation.md §§3-4"


__all__ = [
    "Theory",
    "ParamKind",
    "WitnessRule",
    "BoundSpec",
    "DefinednessAtom",
    "TaggedConstraint",
    "ParamSpec",
    "ParamPlan",
    "RealPolyCellCoveringSpec",
    "decompose_linear_in_params",
    "analyze_parameters",
    "analyze_guard_list",
    "solve_ground_constraints",
    "d1_exact",
    "d2_exact",
    "d3_exact",
    "d4_exact",
    "d5_exact",
    "d6_exact",
    "d7_exact",
    "d8_exact",
    "d9_exact",
    "d10_exact",
    "d11_exact",
    "d12_exact",
]
