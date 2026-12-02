"""General REMP -> Native Read-Only Cypher Compiler (Neo4j 5.26 compatible).

Grounded in:
  - `Translate/unbounded-remp-native-query-translation.md` §7 (Theorem B: native
    list/`reduce()` fixed-point closure with graph-derived round bound, zero hardcoded
    hop cap, and NULL-free canonical state keys).
  - `Translate/expressiveness-formal-semantics-and-experiment-translation.md` §5.1 & §6.3
    (Provenance Invariant, definedness preservation prior to algebraic simplification,
    and separate single-hop `MATCH` clauses for star-free WALK semantics on Neo4j 5.26).

Design invariants:
  - Reads ONLY the parsed `RempQuery`, `Automaton`, and `ParamPlan`.
  - ZERO case-name matching, ZERO oracle/CSV access, ZERO hardcoded hop caps.
  - Emits pure read-only native Cypher: NO APOC, NO UDF, NO CREATE/MERGE/SET.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import re
from typing import Any, Callable, Literal, Sequence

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
    RegAssign,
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
from .qe import (
    ParamPlan,
    ParamSpec,
    _isolate_single_param,
    analyze_parameters,
    decompose_linear_in_params,
)


Theory = Literal["INT", "REAL"]

_SIMPLE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CYPHER_RESERVED = frozenset({
    "ALL", "AND", "ANY", "AS", "ASC", "ASCENDING", "BY", "CALL", "CASE", "CONTAINS",
    "CREATE", "DELETE", "DESC", "DESCENDING", "DETACH", "DISTINCT", "ELSE", "END",
    "ENDS", "EXISTS", "FALSE", "IN", "IS", "LIMIT", "MATCH", "MERGE", "NONE", "NOT",
    "NULL", "ON", "OPTIONAL", "OR", "ORDER", "REMOVE", "RETURN", "SET", "SINGLE",
    "SKIP", "STARTS", "THEN", "TRUE", "UNION", "UNWIND", "WHEN", "WHERE", "WITH",
    "XOR", "YIELD",
})


@dataclass(frozen=True)
class CypherTranslation:
    """Result of compiling a `RempQuery` to pure read-only native Cypher."""
    query: str
    params: dict[str, Any]
    columns: list[str]
    strategy: str
    equivalence_class: str
    caveats: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Cypher Lexical & Expression Helpers
# ---------------------------------------------------------------------------

def _ident(name: str) -> str:
    """Backtick-escape a Cypher label, relationship type, or property identifier."""
    return "`" + name.replace("`", "``") + "`"


def _alias(name: str) -> str:
    """Format a Cypher RETURN column alias."""
    if _SIMPLE_IDENT_RE.fullmatch(name) and name.upper() not in _CYPHER_RESERVED:
        return name
    return _ident(name)


def _str_lit(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f"'{escaped}'"


def _node_pattern(var: str, label: str) -> str:
    if label:
        return f"({var}:{_ident(label)})"
    return f"({var}:__Node)"


def _edge_pattern(var: str, label: str, direction: Literal["out", "in"]) -> str:
    rel = f"[{var}:{_ident(label)}]" if label else f"[{var}]"
    return f"-{rel}->" if direction == "out" else f"<-{rel}-"


def _is_non_numeric_lit(expr: Expr) -> bool:
    return isinstance(expr, (StrLit, BoolLit))


def _expr_contains_non_numeric(expr: Expr) -> bool:
    if isinstance(expr, (StrLit, BoolLit)):
        return True
    if isinstance(expr, UnaryOp):
        return expr.op == "not" or _expr_contains_non_numeric(expr.operand)
    if isinstance(expr, LogicOp):
        return True
    return False


def _collect_divisors(expr: Expr) -> list[Expr]:
    out: list[Expr] = []
    if isinstance(expr, UnaryOp):
        out.extend(_collect_divisors(expr.operand))
    elif isinstance(expr, BinOp):
        out.extend(_collect_divisors(expr.left))
        out.extend(_collect_divisors(expr.right))
        if expr.op in ("/", "%"):
            out.append(expr.right)
    elif isinstance(expr, (IntCeilDiv, IntFloorDiv)):
        out.extend(_collect_divisors(expr.num))
        out.extend(_collect_divisors(expr.den))
        out.append(expr.den)
    elif isinstance(expr, Cmp):
        out.extend(_collect_divisors(expr.left))
        out.extend(_collect_divisors(expr.right))
    elif isinstance(expr, LogicOp):
        for op in expr.operands:
            out.extend(_collect_divisors(op))
    return out


def _expr_to_cypher(
    expr: Expr,
    theory: Theory,
    *,
    attr_resolver: Callable[[str], str],
    param_resolver: Callable[[str], str] | None = None,
    reg_resolver: Callable[[str], str] | None = None,
    numeric_ctx: bool = False,
) -> str:
    """Compile a REMP `Expr` AST to a native Cypher scalar/boolean expression."""
    if isinstance(expr, BoolLit):
        return "true" if expr.value else "false"
    if isinstance(expr, IntLit):
        return str(int(expr.value))
    if isinstance(expr, FloatLit):
        if theory == "INT":
            return str(int(expr.value))
        val = float(expr.value)
        s = repr(val)
        return s if ("." in s or "e" in s or "E" in s) else f"{s}.0"
    if isinstance(expr, StrLit):
        return _str_lit(expr.value)
    if isinstance(expr, AttrRef):
        raw = attr_resolver(expr.name)
        if theory == "INT" and numeric_ctx:
            return f"toInteger({raw})"
        return raw
    if isinstance(expr, ParamRef):
        if param_resolver is None:
            raise ValueError(f"Unbound parameter ?{expr.name} during Cypher emission")
        return param_resolver(expr.name)
    if isinstance(expr, RegRef):
        if reg_resolver is None:
            raise ValueError(f"Unbound register ??{expr.name} during Cypher emission")
        return reg_resolver(expr.name)
    if isinstance(expr, UnaryOp):
        if expr.op == "not":
            inner = _expr_to_cypher(
                expr.operand, theory,
                attr_resolver=attr_resolver, param_resolver=param_resolver,
                reg_resolver=reg_resolver, numeric_ctx=False,
            )
            return f"(NOT {inner})"
        inner = _expr_to_cypher(
            expr.operand, theory,
            attr_resolver=attr_resolver, param_resolver=param_resolver,
            reg_resolver=reg_resolver, numeric_ctx=True,
        )
        return f"({expr.op}{inner})"
    if isinstance(expr, BinOp):
        l = _expr_to_cypher(
            expr.left, theory,
            attr_resolver=attr_resolver, param_resolver=param_resolver,
            reg_resolver=reg_resolver, numeric_ctx=True,
        )
        r = _expr_to_cypher(
            expr.right, theory,
            attr_resolver=attr_resolver, param_resolver=param_resolver,
            reg_resolver=reg_resolver, numeric_ctx=True,
        )
        if expr.op in ("+", "-", "*"):
            return f"({l} {expr.op} {r})"
        if expr.op == "/":
            if theory == "INT":
                return (
                    f"(CASE WHEN ({r}) = 0 THEN null "
                    f"WHEN (({l}) % ({r})) <> 0 AND ((({l}) < 0) <> (({r}) < 0)) THEN (({l}) / ({r})) - 1 "
                    f"ELSE (({l}) / ({r})) END)"
                )
            return f"(toFloat({l}) / toFloat({r}))"
        if expr.op == "%":
            # Euclidean modulo matching Python / Z3 LIA for both positive and negative dividends
            return f"(((toInteger({l}) % toInteger({r})) + abs(toInteger({r}))) % abs(toInteger({r})))"
        raise ValueError(f"Unsupported BinOp: {expr.op!r}")
    if isinstance(expr, IntFloorDiv):
        n = _expr_to_cypher(
            expr.num, theory,
            attr_resolver=attr_resolver, param_resolver=param_resolver,
            reg_resolver=reg_resolver, numeric_ctx=True,
        )
        d = _expr_to_cypher(
            expr.den, theory,
            attr_resolver=attr_resolver, param_resolver=param_resolver,
            reg_resolver=reg_resolver, numeric_ctx=True,
        )
        return f"(CASE WHEN ({d}) = 0 THEN null WHEN (({n}) % ({d})) < 0 THEN (({n}) / ({d})) - 1 ELSE (({n}) / ({d})) END)"
    if isinstance(expr, IntCeilDiv):
        n = _expr_to_cypher(
            expr.num, theory,
            attr_resolver=attr_resolver, param_resolver=param_resolver,
            reg_resolver=reg_resolver, numeric_ctx=True,
        )
        d = _expr_to_cypher(
            expr.den, theory,
            attr_resolver=attr_resolver, param_resolver=param_resolver,
            reg_resolver=reg_resolver, numeric_ctx=True,
        )
        return f"(CASE WHEN ({d}) = 0 THEN null WHEN (({n}) % ({d})) > 0 THEN (({n}) / ({d})) + 1 ELSE (({n}) / ({d})) END)"
    if isinstance(expr, Cmp):
        is_num = not (_expr_contains_non_numeric(expr.left) or _expr_contains_non_numeric(expr.right))
        l = _expr_to_cypher(
            expr.left, theory,
            attr_resolver=attr_resolver, param_resolver=param_resolver,
            reg_resolver=reg_resolver, numeric_ctx=is_num,
        )
        r = _expr_to_cypher(
            expr.right, theory,
            attr_resolver=attr_resolver, param_resolver=param_resolver,
            reg_resolver=reg_resolver, numeric_ctx=is_num,
        )
        op_map = {"==": "=", "!=": "<>", "<": "<", "<=": "<=", ">": ">", ">=": ">="}
        return f"({l} {op_map[expr.op]} {r})"
    if isinstance(expr, LogicOp):
        parts = [
            _expr_to_cypher(
                o, theory,
                attr_resolver=attr_resolver, param_resolver=param_resolver,
                reg_resolver=reg_resolver, numeric_ctx=False,
            )
            for o in expr.operands
        ]
        joiner = " AND " if expr.op == "and" else " OR "
        return "(" + joiner.join(parts) + ")"
    raise TypeError(f"Unsupported Expr node: {type(expr).__name__}")


def _cypher_real_step(val_expr: str) -> str:
    """Return a positive binary64 step strictly exceeding ULP(|val_expr|)."""
    return f"(CASE WHEN abs(toFloat({val_expr})) > 1e12 THEN abs(toFloat({val_expr})) * 1e-12 ELSE 1.0 END)"


def _cypher_max(items: Sequence[str]) -> str:
    if not items:
        raise ValueError("Cannot take max of empty sequence")
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        a, b = items
        return f"(CASE WHEN {a} >= {b} THEN {a} ELSE {b} END)"
    first = items[0]
    rest = ", ".join(items[1:])
    return f"reduce(_m = {first}, _v IN [{rest}] | CASE WHEN _v > _m THEN _v ELSE _m END)"


def _cypher_min(items: Sequence[str]) -> str:
    if not items:
        raise ValueError("Cannot take min of empty sequence")
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        a, b = items
        return f"(CASE WHEN {a} <= {b} THEN {a} ELSE {b} END)"
    first = items[0]
    rest = ", ".join(items[1:])
    return f"reduce(_m = {first}, _v IN [{rest}] | CASE WHEN _v < _m THEN _v ELSE _m END)"


def _empty_result_query(q: RempQuery) -> str:
    ret_parts = [f"null AS {_alias(item.alias)}" for item in q.return_items]
    return "UNWIND [] AS _empty\nRETURN " + ", ".join(ret_parts)


def _literal_return_expr(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return _str_lit(s[1:-1])
    low = s.lower()
    if low in ("true", "false"):
        return low
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", s):
        return s
    return _str_lit(s)


# ---------------------------------------------------------------------------
# Strategy A: Star-Free REMP -> Separate Single-Hop WALK MATCH Clauses
# ---------------------------------------------------------------------------

def _scope_attr_name(var: str, attr: str) -> str:
    return f"{var}\x00{attr}"


def _resolve_scoped_attr(scoped: str) -> str:
    var, attr = scoped.split("\x00", 1)
    return f"{var}.{_ident(attr)}"


def _subst_token_expr(expr: Expr, var: str, reg_env: dict[str, Expr]) -> Expr:
    """Simultaneously replace `AttrRef` with scoped `var\\x00attr` and `RegRef` with provenance `Expr`."""
    if isinstance(expr, AttrRef):
        return AttrRef(_scope_attr_name(var, expr.name))
    if isinstance(expr, RegRef):
        return reg_env[expr.name]
    if isinstance(expr, UnaryOp):
        return UnaryOp(expr.op, _subst_token_expr(expr.operand, var, reg_env))
    if isinstance(expr, BinOp):
        return BinOp(
            expr.op,
            _subst_token_expr(expr.left, var, reg_env),
            _subst_token_expr(expr.right, var, reg_env),
        )
    if isinstance(expr, IntCeilDiv):
        return IntCeilDiv(
            _subst_token_expr(expr.num, var, reg_env),
            _subst_token_expr(expr.den, var, reg_env),
        )
    if isinstance(expr, IntFloorDiv):
        return IntFloorDiv(
            _subst_token_expr(expr.num, var, reg_env),
            _subst_token_expr(expr.den, var, reg_env),
        )
    if isinstance(expr, Cmp):
        return Cmp(
            expr.op,
            _subst_token_expr(expr.left, var, reg_env),
            _subst_token_expr(expr.right, var, reg_env),
        )
    if isinstance(expr, LogicOp):
        return LogicOp(expr.op, tuple(_subst_token_expr(o, var, reg_env) for o in expr.operands))
    return expr


def _int_effective_lower(expr: Expr, strict: bool) -> Expr:
    """Normalize an INT lower bound `p >= expr` / `p > expr` to non-strict integer lower bound."""
    if not strict:
        return expr
    if isinstance(expr, IntLit):
        return IntLit(expr.value + 1)
    return BinOp("+", expr, IntLit(1))


def _int_effective_upper(expr: Expr, strict: bool) -> Expr:
    """Normalize an INT upper bound `p <= expr` / `p < expr` to non-strict integer upper bound."""
    if not strict:
        return expr
    if isinstance(expr, IntLit):
        return IntLit(expr.value - 1)
    return BinOp("-", expr, IntLit(1))


def _eliminate_branch_params(
    guards: Sequence[Expr],
    params: Sequence[str],
    theory: Theory,
    attr_resolver: Callable[[str], str],
) -> tuple[bool, list[str], dict[str, str]]:
    """Eliminate existential parameters on a single unrolled branch.

    Returns `(satisfiable, residual_cypher_predicates, witness_cypher_exprs)`.
    """
    active: list[Expr] = []
    for g in guards:
        for c in conjuncts(g):
            if isinstance(c, BoolLit):
                if not c.value:
                    return False, [], {}
                continue
            active.append(c)

    remaining_params = list(params)
    # Elimination stack: `(param_name, witness_kind, payload)` for reverse back-substitution
    elim_stack: list[tuple[str, str, Any]] = []

    # Phase 1: Iterative linear equality elimination
    changed = True
    while changed and remaining_params:
        changed = False
        for idx, c in enumerate(active):
            if not isinstance(c, Cmp) or c.op != "==":
                continue
            c_ps = [p for p in remaining_params if p in collect_params(c)]
            if not c_ps:
                continue
            # Prefer isolating a parameter appearing linearly (prefer unit coefficient first)
            chosen: tuple[str, Expr, bool] | None = None
            fallback: tuple[str, Expr, bool] | None = None
            for cand in c_ps:
                iso = _isolate_single_param(c, cand, theory=theory)
                if iso is not None and iso[0] == "==":
                    dec = decompose_linear_in_params(BinOp("-", c.left, c.right))
                    needs_div_check = False
                    if theory == "INT" and dec is not None:
                        coeff = dec[0].get(cand, Fraction(0))
                        if coeff not in (Fraction(1), Fraction(-1)):
                            needs_div_check = True
                    if not needs_div_check:
                        chosen = (cand, iso[1], False)
                        break
                    if fallback is None:
                        fallback = (cand, iso[1], True)
            if chosen is None:
                chosen = fallback
            if chosen is not None:
                p_name, rhs, needs_div_check = chosen
                remaining_params.remove(p_name)
                elim_stack.append((p_name, "eq", rhs))
                new_active: list[Expr] = []
                for j, other in enumerate(active):
                    if j == idx and not needs_div_check:
                        continue
                    sub = substitute_expr(other, params={p_name: rhs})
                    if isinstance(sub, Cmp) and sub.op == "==" and sub.left == sub.right:
                        continue
                    new_active.append(sub)
                active = new_active
                changed = True
                break

    # Phase 2: Fourier-Motzkin elimination on remaining linear inequality parameters
    while remaining_params:
        eliminated_one = False
        for p_name in list(remaining_params):
            p_constraints = [c for c in active if p_name in collect_params(c)]
            other_constraints = [c for c in active if p_name not in collect_params(c)]

            lowers: list[tuple[Expr, bool]] = []
            uppers: list[tuple[Expr, bool]] = []
            neqs: list[Expr] = []
            all_linear = True
            for c in p_constraints:
                if not isinstance(c, Cmp):
                    all_linear = False
                    break
                iso = _isolate_single_param(c, p_name, theory=theory)
                if iso is None:
                    all_linear = False
                    break
                op, rhs = iso
                if op == ">=":
                    lowers.append((rhs, False))
                elif op == ">":
                    lowers.append((rhs, True))
                elif op == "<=":
                    uppers.append((rhs, False))
                elif op == "<":
                    uppers.append((rhs, True))
                elif op == "!=":
                    neqs.append(rhs)
                else:
                    all_linear = False
                    break

            if not all_linear:
                continue

            # Add pairwise Fourier-Motzkin projection constraints
            proj: list[Expr] = []
            for l_expr, l_strict in lowers:
                for u_expr, u_strict in uppers:
                    if theory == "INT":
                        le = _int_effective_lower(l_expr, l_strict)
                        ue = _int_effective_upper(u_expr, u_strict)
                        proj.append(Cmp("<=", le, ue))
                    else:
                        op_cmp: Literal["<", "<="] = "<" if (l_strict or u_strict) else "<="
                        proj.append(Cmp(op_cmp, l_expr, u_expr))

            remaining_params.remove(p_name)
            elim_stack.append((p_name, "bounds", (lowers, uppers, neqs)))
            active = other_constraints + proj
            eliminated_one = True
            break

        if not eliminated_one:
            raise NotImplementedError(
                f"Cypher star-free compiler cannot eliminate non-linear/unsolved parameters: {remaining_params}"
            )

    # Phase 3: Reconstruct parameter-free Cypher witness expressions in reverse elimination order
    witness_cypher: dict[str, str] = {}
    extra_neq_preds: list[str] = []

    def _p_res(name: str) -> str:
        return witness_cypher[name]

    for p_name, kind, payload in reversed(elim_stack):
        if kind == "eq":
            rhs_expr: Expr = payload
            witness_cypher[p_name] = _expr_to_cypher(
                rhs_expr, theory, attr_resolver=attr_resolver, param_resolver=_p_res, numeric_ctx=True,
            )
            continue

        lowers, uppers, neqs = payload
        neq_cyphers = [
            _expr_to_cypher(
                neq_e, theory, attr_resolver=attr_resolver, param_resolver=_p_res, numeric_ctx=True,
            )
            for neq_e in neqs
        ]
        excl_list = "[" + ", ".join(neq_cyphers) + "]"
        k_neq = len(neq_cyphers)

        if theory == "INT":
            if lowers and uppers:
                eff_lo = _cypher_max([
                    _expr_to_cypher(
                        _int_effective_lower(e, s), theory,
                        attr_resolver=attr_resolver, param_resolver=_p_res, numeric_ctx=True,
                    )
                    for e, s in lowers
                ])
                eff_hi = _cypher_min([
                    _expr_to_cypher(
                        _int_effective_upper(e, s), theory,
                        attr_resolver=attr_resolver, param_resolver=_p_res, numeric_ctx=True,
                    )
                    for e, s in uppers
                ])
                if k_neq == 0:
                    w_expr = eff_lo
                else:
                    # By Pigeonhole Principle, [eff_lo, eff_hi] \ excl is non-empty iff one of
                    # eff_lo + 0 .. eff_lo + k_neq lies in [eff_lo, eff_hi] and is not in excl.
                    cands = (
                        f"[_off IN range(0, {k_neq}) "
                        f"WHERE ({eff_lo} + _off) <= {eff_hi} "
                        f"AND NOT (({eff_lo} + _off) IN {excl_list}) "
                        f"| ({eff_lo} + _off)]"
                    )
                    w_expr = f"head({cands})"
                    extra_neq_preds.append(f"(size({cands}) > 0)")
            elif lowers:
                eff_lo = _cypher_max([
                    _expr_to_cypher(
                        _int_effective_lower(e, s), theory,
                        attr_resolver=attr_resolver, param_resolver=_p_res, numeric_ctx=True,
                    )
                    for e, s in lowers
                ])
                if k_neq == 0:
                    w_expr = eff_lo
                else:
                    w_expr = (
                        f"head([_off IN range(0, {k_neq}) "
                        f"WHERE NOT (({eff_lo} + _off) IN {excl_list}) "
                        f"| ({eff_lo} + _off)])"
                    )
            elif uppers:
                eff_hi = _cypher_min([
                    _expr_to_cypher(
                        _int_effective_upper(e, s), theory,
                        attr_resolver=attr_resolver, param_resolver=_p_res, numeric_ctx=True,
                    )
                    for e, s in uppers
                ])
                if k_neq == 0:
                    w_expr = eff_hi
                else:
                    w_expr = (
                        f"head([_off IN range(0, {k_neq}) "
                        f"WHERE NOT (({eff_hi} - _off) IN {excl_list}) "
                        f"| ({eff_hi} - _off)])"
                    )
            else:
                if k_neq == 0:
                    w_expr = "0"
                else:
                    w_expr = (
                        f"head([_off IN range(0, {k_neq}) "
                        f"WHERE NOT (_off IN {excl_list}) "
                        f"| _off])"
                    )
        else:
            ns_lowers = [
                _expr_to_cypher(e, theory, attr_resolver=attr_resolver, param_resolver=_p_res, numeric_ctx=True)
                for e, s in lowers if not s
            ]
            s_lowers = [
                _expr_to_cypher(e, theory, attr_resolver=attr_resolver, param_resolver=_p_res, numeric_ctx=True)
                for e, s in lowers if s
            ]
            ns_uppers = [
                _expr_to_cypher(e, theory, attr_resolver=attr_resolver, param_resolver=_p_res, numeric_ctx=True)
                for e, s in uppers if not s
            ]
            s_uppers = [
                _expr_to_cypher(e, theory, attr_resolver=attr_resolver, param_resolver=_p_res, numeric_ctx=True)
                for e, s in uppers if s
            ]
            all_lowers = ns_lowers + s_lowers
            all_uppers = ns_uppers + s_uppers

            if all_lowers and not all_uppers:
                if ns_lowers and not s_lowers:
                    w0 = _cypher_max(ns_lowers)
                    step = _cypher_real_step(w0)
                elif s_lowers and not ns_lowers:
                    m_s = _cypher_max(s_lowers)
                    step = _cypher_real_step(m_s)
                    w0 = f"(toFloat({m_s}) + {step})"
                else:
                    m_ns = _cypher_max(ns_lowers)
                    m_s = _cypher_max(s_lowers)
                    step = _cypher_real_step(m_s)
                    w0 = f"(CASE WHEN {m_ns} > {m_s} THEN {m_ns} ELSE toFloat({m_s}) + {step} END)"
                if k_neq == 0:
                    w_expr = w0
                else:
                    w_expr = (
                        f"head([_off IN range(0, {k_neq}) "
                        f"WHERE NOT ((toFloat({w0}) + toFloat(_off) * {step}) IN {excl_list}) "
                        f"| (toFloat({w0}) + toFloat(_off) * {step})])"
                    )
            elif all_uppers and not all_lowers:
                if ns_uppers and not s_uppers:
                    w0 = _cypher_min(ns_uppers)
                    step = _cypher_real_step(w0)
                elif s_uppers and not ns_uppers:
                    m_s = _cypher_min(s_uppers)
                    step = _cypher_real_step(m_s)
                    w0 = f"(toFloat({m_s}) - {step})"
                else:
                    m_ns = _cypher_min(ns_uppers)
                    m_s = _cypher_min(s_uppers)
                    step = _cypher_real_step(m_s)
                    w0 = f"(CASE WHEN {m_ns} < {m_s} THEN {m_ns} ELSE toFloat({m_s}) - {step} END)"
                if k_neq == 0:
                    w_expr = w0
                else:
                    w_expr = (
                        f"head([_off IN range(0, {k_neq}) "
                        f"WHERE NOT ((toFloat({w0}) - toFloat(_off) * {step}) IN {excl_list}) "
                        f"| (toFloat({w0}) - toFloat(_off) * {step})])"
                    )
            elif all_lowers and all_uppers:
                lo_all = _cypher_max(all_lowers)
                hi_all = _cypher_min(all_uppers)
                if not s_lowers:
                    w0 = lo_all
                elif not s_uppers:
                    w0 = hi_all
                elif not ns_lowers and not ns_uppers:
                    w0 = f"((toFloat({lo_all}) + toFloat({hi_all})) / 2.0)"
                else:
                    case_branches: list[str] = []
                    if ns_lowers:
                        m_ns_l = _cypher_max(ns_lowers)
                        m_s_l = _cypher_max(s_lowers)
                        case_branches.append(f"WHEN {m_ns_l} > {m_s_l} THEN {m_ns_l}")
                    if ns_uppers:
                        m_ns_u = _cypher_min(ns_uppers)
                        m_s_u = _cypher_min(s_uppers)
                        case_branches.append(f"WHEN {m_ns_u} < {m_s_u} THEN {m_ns_u}")
                    w0 = f"(CASE {' '.join(case_branches)} ELSE (toFloat({lo_all}) + toFloat({hi_all})) / 2.0 END)"
                if k_neq == 0:
                    w_expr = w0
                else:
                    # For REAL interval [lo_all, hi_all]:
                    # - If lo_all < hi_all, (lo_all, hi_all) has infinitely many reals, so at least one of
                    #   k_neq + 1 strictly interior points is not in excl.
                    # - If lo_all = hi_all, satisfiable iff lo_all is not in excl (strictness already enforced by FM).
                    interior_cand = (
                        f"head([_i IN range(1, {k_neq + 1}) "
                        f"WHERE NOT ((toFloat({lo_all}) + (toFloat({hi_all}) - toFloat({lo_all})) * toFloat(_i) / {k_neq + 2}.0) IN {excl_list}) "
                        f"| (toFloat({lo_all}) + (toFloat({hi_all}) - toFloat({lo_all})) * toFloat(_i) / {k_neq + 2}.0)])"
                    )
                    neq_cases: list[str] = []
                    if ns_lowers:
                        m_ns_l = _cypher_max(ns_lowers)
                        if s_lowers:
                            m_s_l = _cypher_max(s_lowers)
                            neq_cases.append(f"WHEN {m_ns_l} > {m_s_l} AND NOT ({m_ns_l} IN {excl_list}) THEN {m_ns_l}")
                        else:
                            neq_cases.append(f"WHEN NOT ({m_ns_l} IN {excl_list}) THEN {m_ns_l}")
                    if ns_uppers:
                        m_ns_u = _cypher_min(ns_uppers)
                        if s_uppers:
                            m_s_u = _cypher_min(s_uppers)
                            neq_cases.append(f"WHEN {m_ns_u} < {m_s_u} AND NOT ({m_ns_u} IN {excl_list}) THEN {m_ns_u}")
                        else:
                            neq_cases.append(f"WHEN NOT ({m_ns_u} IN {excl_list}) THEN {m_ns_u}")
                    if neq_cases:
                        w_expr = f"(CASE {' '.join(neq_cases)} ELSE {interior_cand} END)"
                    else:
                        w_expr = f"(CASE WHEN NOT ({w0} IN {excl_list}) THEN {w0} ELSE {interior_cand} END)"
                    extra_neq_preds.append(f"(({lo_all} < {hi_all}) OR NOT ({lo_all} IN {excl_list}))")
            else:
                if k_neq == 0:
                    w_expr = "0"
                else:
                    w_expr = (
                        f"head([_off IN range(0, {k_neq}) "
                        f"WHERE NOT (_off IN {excl_list}) "
                        f"| _off])"
                    )
            for sl in s_lowers:
                extra_neq_preds.append(f"({w_expr} > {sl})")
            for su in s_uppers:
                extra_neq_preds.append(f"({w_expr} < {su})")

        witness_cypher[p_name] = w_expr

    # Phase 4: Compile all parameter-free residual predicates
    preds: list[str] = []
    for c in active:
        for div in _collect_divisors(c):
            div_c = _expr_to_cypher(div, theory, attr_resolver=attr_resolver, numeric_ctx=True)
            preds.append(f"({div_c} <> 0)")
        preds.append(_expr_to_cypher(c, theory, attr_resolver=attr_resolver))
    preds.extend(extra_neq_preds)

    return True, preds, witness_cypher


def _format_star_free_path_expr(branch: UnrolledBranch) -> str:
    parts = ["'(' + n0._id + ')'"]
    for k, step in enumerate(branch.steps, 1):
        lbl = step.edge.label
        if step.edge.direction == "out":
            parts.append(f"{_str_lit(f'-[:{lbl}]->(')} + n{k}._id + ')'")
        else:
            parts.append(f"{_str_lit(f'<-[:{lbl}]-(')} + n{k}._id + ')'")
    return "'[' + " + " + ".join(parts) + " + ']'"


def _compile_star_free_branch(
    q: RempQuery,
    branch: UnrolledBranch,
    branch_idx: int,
    all_params: Sequence[str],
) -> str | None:
    """Compile one finite `UnrolledBranch` into a Cypher sub-query using separate single-hop MATCH clauses."""
    m = branch.num_hops
    lines: list[str] = []

    # Separate single-hop MATCH clauses so Neo4j's per-clause TRAIL never blocks repeated-edge WALKs!
    lines.append(f"MATCH {_node_pattern('n0', branch.start_node.label)}")
    for k, step in enumerate(branch.steps, 1):
        edge_pat = _edge_pattern(f"e{k}", step.edge.label, step.edge.direction)
        node_pat = _node_pattern(f"n{k}", step.node.label)
        lines.append(f"MATCH (n{k - 1}){edge_pat}{node_pat}")

    where_preds: list[str] = []
    seen_def: set[str] = set()

    def _add_def(pred: str) -> None:
        if pred not in seen_def:
            seen_def.add(pred)
            where_preds.append(pred)

    # Endpoint constraints
    if q.start.kind == "const":
        where_preds.append(f"n0._id = {_str_lit(q.start.name)}")
    if q.is_same_var_endpoints:
        if m > 0:
            where_preds.append(f"n{m}._id = n0._id")
    elif q.end.kind == "const":
        where_preds.append(f"n{m}._id = {_str_lit(q.end.name)}")

    # Provenance propagation & pre-simplification definedness checks
    reg_env: dict[str, Expr] = {}
    branch_guards: list[Expr] = []

    tokens: list[tuple[str, NodeTransition | EdgeTransition]] = [("n0", branch.start_node)]
    for k, step in enumerate(branch.steps, 1):
        tokens.append((f"e{k}", step.edge))
        tokens.append((f"n{k}", step.node))

    for var, trans in tokens:
        # 1. Assignment RHS definedness (MDB rhs_missing_fails=True) & simultaneous update
        new_env = dict(reg_env)
        for upd in trans.updates:
            for attr in sorted(collect_attrs(upd.expr)):
                _add_def(f"{var}.{_ident(attr)} IS NOT NULL")
            for reg in collect_regs(upd.expr):
                if reg not in reg_env:
                    return None  # Statically UNSAT: reading undefined register in RHS
            for div in _collect_divisors(upd.expr):
                div_scoped = _subst_token_expr(div, var, reg_env)
                div_c = _expr_to_cypher(div_scoped, q.theory, attr_resolver=_resolve_scoped_attr, numeric_ctx=True)
                _add_def(f"({div_c} <> 0)")
            new_env[upd.reg] = _subst_token_expr(upd.expr, var, reg_env)
        reg_env = new_env

        # 2. Post-update guard definedness (recorded BEFORE any simplification!)
        for attr in sorted(collect_attrs(trans.guard)):
            _add_def(f"{var}.{_ident(attr)} IS NOT NULL")
        for reg in collect_regs(trans.guard):
            if reg not in reg_env:
                return None  # Statically UNSAT: reading undefined register in guard
        branch_guards.append(_subst_token_expr(trans.guard, var, reg_env))

    # Eliminate branch parameters symbolically
    sat, guard_preds, witness_map = _eliminate_branch_params(
        branch_guards, all_params, q.theory, _resolve_scoped_attr
    )
    if not sat:
        return None
    where_preds.extend(guard_preds)

    if q.outer_where is not None:
        def _ow_param_res(name: str) -> str:
            if q.start.kind == "var" and name == q.start.name:
                return "n0._id"
            if q.end.kind == "var" and name == q.end.name:
                return f"n{m}._id"
            if name in witness_map:
                return witness_map[name]
            raise KeyError(f"Outer WHERE variable ?{name} not bound by query")

        def _ow_attr_res(name: str) -> str:
            raise ValueError(f"Unsupported unqualified attribute {name!r} in outer WHERE")

        for div in _collect_divisors(q.outer_where):
            div_c = _expr_to_cypher(
                div, "REAL", attr_resolver=_ow_attr_res, param_resolver=_ow_param_res, numeric_ctx=True,
            )
            where_preds.append(f"({div_c} <> 0)")
        where_preds.append(
            _expr_to_cypher(
                q.outer_where, "REAL", attr_resolver=_ow_attr_res, param_resolver=_ow_param_res,
            )
        )

    if where_preds:
        lines.append("WHERE " + "\n  AND ".join(where_preds))

    path_expr = _format_star_free_path_expr(branch)
    ret_fields: list[str] = [
        "n0._id AS _s_id",
        f"n{m}._id AS _t_id",
        f"{m} AS _hops",
        f"{branch_idx} AS _bidx",
    ]
    for idx, item in enumerate(q.return_items):
        if item.is_literal:
            val_expr = _literal_return_expr(item.var_name)
        elif q.start.kind == "var" and item.var_name == q.start.name:
            val_expr = "n0._id"
        elif q.end.kind == "var" and item.var_name == q.end.name:
            val_expr = f"n{m}._id"
        elif q.path_var is not None and item.var_name == q.path_var:
            val_expr = path_expr
        elif item.var_name in witness_map:
            val_expr = witness_map[item.var_name]
        else:
            raise KeyError(f"RETURN variable ?{item.var_name} not bound by query")
        ret_fields.append(f"{val_expr} AS _c{idx}")

    lines.append("RETURN " + ", ".join(ret_fields))
    return "\n".join(lines)


def _compile_star_free(q: RempQuery, automaton: Automaton) -> CypherTranslation:
    branches = unroll_star_free_branches(automaton)
    all_params = sorted(automaton.parameters)
    subqueries: list[str] = []
    for bi, br in enumerate(branches):
        sq = _compile_star_free_branch(q, br, bi, all_params)
        if sq is not None:
            subqueries.append(sq)

    cols = [item.alias for item in q.return_items]
    if not subqueries:
        return CypherTranslation(
            query=_empty_result_query(q),
            params={},
            columns=cols,
            strategy="star_free_empty",
            equivalence_class="exact_unbounded",
            caveats=(),
        )

    col_map_entries = ", ".join(f"c{i}: _c{i}" for i in range(len(q.return_items)))
    final_ret = ", ".join(
        f"_w.c{i} AS {_alias(item.alias)}" for i, item in enumerate(q.return_items)
    )
    limit_clause = f"\nLIMIT {q.limit}" if q.limit is not None else ""

    if len(subqueries) == 1:
        # Replace final RETURN with WITH so we can deduplicate per (_s_id, _t_id) cleanly
        sq = subqueries[0]
        body, ret_line = sq.rsplit("\nRETURN ", 1)
        query = (
            f"{body}\n"
            f"WITH {ret_line}\n"
            f"ORDER BY _hops ASC, _bidx ASC\n"
            f"WITH _s_id, _t_id, head(collect({{{col_map_entries}}})) AS _w\n"
            f"RETURN {final_ret}{limit_clause}"
        )
    else:
        union_body = "\nUNION ALL\n".join(subqueries)
        indented = "\n".join("  " + ln for ln in union_body.splitlines())
        query = (
            f"CALL () {{\n{indented}\n}}\n"
            f"WITH _s_id, _t_id, _hops, _bidx, "
            + ", ".join(f"_c{i}" for i in range(len(q.return_items)))
            + "\n"
            f"ORDER BY _hops ASC, _bidx ASC\n"
            f"WITH _s_id, _t_id, head(collect({{{col_map_entries}}})) AS _w\n"
            f"RETURN {final_ret}{limit_clause}"
        )

    return CypherTranslation(
        query=query,
        params={},
        columns=cols,
        strategy="star_free_walk_match",
        equivalence_class="exact_unbounded",
        caveats=(
            "Separate single-hop MATCH clauses preserve WALK semantics (edge reuse across hops) on Neo4j 5.26.",
        ),
    )


# ---------------------------------------------------------------------------
# Strategy B: Unbounded `+`/`*` REMP -> Theorem B Native `reduce()` Closure
# ---------------------------------------------------------------------------

@dataclass
class _ParamTrack:
    """State-carrying representation of one existential parameter in Theorem B `reduce()`."""
    name: str
    mode: Literal["const_eq", "start_eq", "dynamic_eq", "bounded"]
    const_expr: Expr | None = None
    has_lo: bool = False
    has_hi: bool = False
    in_dedup_key: bool = False


@dataclass
class _GuardClassification:
    """Per-transition decomposition of a guard into eq bindings, bounds, and concrete checks."""
    eq_bindings: list[tuple[str, Expr]]               # (param_name, rhs_expr)
    lower_bounds: list[tuple[str, Expr, bool]]        # (param_name, rhs_expr, strict)
    upper_bounds: list[tuple[str, Expr, bool]]        # (param_name, rhs_expr, strict)
    concrete_guards: list[Expr]                       # param-free or eq-param-only guards


def _classify_transition_guard(
    guard: Expr,
    tracks: dict[str, _ParamTrack],
    *,
    is_start: bool,
    theory: Theory,
) -> _GuardClassification:
    """Classify every conjunct of `guard` against parameter tracking modes."""
    const_subs = {p: tr.const_expr for p, tr in tracks.items() if tr.mode == "const_eq" and tr.const_expr is not None}
    g = substitute_expr(guard, params=const_subs) if const_subs else guard

    eq_bindings: list[tuple[str, Expr]] = []
    lower_bounds: list[tuple[str, Expr, bool]] = []
    upper_bounds: list[tuple[str, Expr, bool]] = []
    concrete_guards: list[Expr] = []

    for c in conjuncts(g):
        if isinstance(c, BoolLit) and c.value:
            continue
        ps = collect_params(c)
        if not ps:
            concrete_guards.append(c)
            continue

        # Check if this conjunct defines a `start_eq` or `dynamic_eq` parameter
        eq_handled = False
        if isinstance(c, Cmp) and c.op == "==":
            for p in sorted(ps):
                tr = tracks[p]
                if (tr.mode == "start_eq" and is_start) or tr.mode == "dynamic_eq":
                    iso = _isolate_single_param(c, p, theory=theory)
                    if iso is not None and iso[0] == "==":
                        rhs_ps = collect_params(iso[1])
                        # RHS may only depend on already-bound start_eq params (not bounded params)
                        if all(tracks[rp].mode in ("start_eq", "const_eq") for rp in rhs_ps):
                            dec = decompose_linear_in_params(BinOp("-", c.left, c.right))
                            needs_div_check = (
                                theory == "INT"
                                and dec is not None
                                and dec[0].get(p, Fraction(0)) not in (Fraction(1), Fraction(-1))
                            )
                            if tr.mode == "start_eq" and is_start:
                                eq_bindings.append((p, iso[1]))
                                if needs_div_check:
                                    concrete_guards.append(c)
                                eq_handled = True
                                break
                            if tr.mode == "dynamic_eq":
                                eq_bindings.append((p, iso[1]))
                                if needs_div_check:
                                    concrete_guards.append(c)
                                eq_handled = True
                                break
        if eq_handled:
            continue

        # Check if all referenced params are already-bound equality params -> concrete guard!
        if all(tracks[p].mode in ("start_eq", "dynamic_eq") for p in ps):
            concrete_guards.append(c)
            continue

        # Check if exactly ONE remaining param is `bounded` (others are `start_eq`/`dynamic_eq`)
        bounded_ps = [p for p in sorted(ps) if tracks[p].mode == "bounded"]
        if len(bounded_ps) == 1 and isinstance(c, Cmp):
            target = bounded_ps[0]
            iso = _isolate_single_param(c, target, theory=theory)
            if iso is not None:
                op, rhs = iso
                if op == ">=":
                    lower_bounds.append((target, rhs, False))
                    continue
                if op == ">":
                    lower_bounds.append((target, rhs, True))
                    continue
                if op == "<=":
                    upper_bounds.append((target, rhs, False))
                    continue
                if op == "<":
                    upper_bounds.append((target, rhs, True))
                    continue

        raise NotImplementedError(
            f"Unbounded Cypher compiler does not support complex coupled/nonlinear guard: {c!r}"
        )

    return _GuardClassification(
        eq_bindings=eq_bindings,
        lower_bounds=lower_bounds,
        upper_bounds=upper_bounds,
        concrete_guards=concrete_guards,
    )


def _merge_lower_cypher(
    cur_set: str,
    cur_val: str,
    cur_strict: str | None,
    new_val: str,
    new_strict: bool,
    theory: Theory,
) -> tuple[str, str, str | None]:
    """Return `(next_set, next_val, next_strict)` Cypher expressions merging a new lower bound."""
    if theory == "INT":
        eff_new = f"({new_val} + 1)" if new_strict else new_val
        nxt_val = f"(CASE WHEN NOT {cur_set} THEN {eff_new} WHEN {eff_new} > {cur_val} THEN {eff_new} ELSE {cur_val} END)"
        return "true", nxt_val, None
    assert cur_strict is not None
    ns_lit = "true" if new_strict else "false"
    nxt_val = f"(CASE WHEN NOT {cur_set} THEN {new_val} WHEN {new_val} > {cur_val} THEN {new_val} ELSE {cur_val} END)"
    nxt_strict = (
        f"(CASE WHEN NOT {cur_set} THEN {ns_lit} "
        f"WHEN {new_val} > {cur_val} THEN {ns_lit} "
        f"WHEN {new_val} = {cur_val} THEN ({cur_strict} OR {ns_lit}) "
        f"ELSE {cur_strict} END)"
    )
    return "true", nxt_val, nxt_strict


def _merge_upper_cypher(
    cur_set: str,
    cur_val: str,
    cur_strict: str | None,
    new_val: str,
    new_strict: bool,
    theory: Theory,
) -> tuple[str, str, str | None]:
    """Return `(next_set, next_val, next_strict)` Cypher expressions merging a new upper bound."""
    if theory == "INT":
        eff_new = f"({new_val} - 1)" if new_strict else new_val
        nxt_val = f"(CASE WHEN NOT {cur_set} THEN {eff_new} WHEN {eff_new} < {cur_val} THEN {eff_new} ELSE {cur_val} END)"
        return "true", nxt_val, None
    assert cur_strict is not None
    ns_lit = "true" if new_strict else "false"
    nxt_val = f"(CASE WHEN NOT {cur_set} THEN {new_val} WHEN {new_val} < {cur_val} THEN {new_val} ELSE {cur_val} END)"
    nxt_strict = (
        f"(CASE WHEN NOT {cur_set} THEN {ns_lit} "
        f"WHEN {new_val} < {cur_val} THEN {ns_lit} "
        f"WHEN {new_val} = {cur_val} THEN ({cur_strict} OR {ns_lit}) "
        f"ELSE {cur_strict} END)"
    )
    return "true", nxt_val, nxt_strict


def _bound_sat_cypher(tr: _ParamTrack, var: str, theory: Theory) -> str | None:
    """Return a Cypher boolean checking interval feasibility on state map `var`."""
    if not (tr.has_lo and tr.has_hi):
        return None
    p = tr.name
    lo_s, lo_v = f"{var}.lo_{p}_set", f"{var}.lo_{p}"
    hi_s, hi_v = f"{var}.hi_{p}_set", f"{var}.hi_{p}"
    if theory == "INT":
        return f"(NOT ({lo_s} AND {hi_s}) OR ({lo_v} <= {hi_v}))"
    lo_st, hi_st = f"{var}.lo_{p}_strict", f"{var}.hi_{p}_strict"
    return f"(NOT ({lo_s} AND {hi_s}) OR ({lo_v} < {hi_v}) OR ({lo_v} = {hi_v} AND NOT {lo_st} AND NOT {hi_st}))"


def _build_dedup_key_expr(
    var: str,
    regs: Sequence[str],
    tracks: dict[str, _ParamTrack],
    theory: Theory,
) -> str:
    """Build a guaranteed NULL-free canonical state string key on state map `var`."""
    parts = [f"{var}.sid", f"{var}.nid", f"toString({var}.st)"]
    for r in regs:
        parts.append(f"(CASE WHEN {var}.r_{r}_def THEN '1:' + toString({var}.r_{r}) ELSE '0' END)")
    for p in sorted(tracks):
        tr = tracks[p]
        if tr.mode == "start_eq":
            parts.append(f"toString({var}.p_{p})")
        elif tr.mode == "dynamic_eq":
            parts.append(f"(CASE WHEN {var}.p_{p}_set THEN '1:' + toString({var}.p_{p}) ELSE '0' END)")
        elif tr.mode == "bounded" and tr.in_dedup_key:
            if tr.has_lo:
                if theory == "INT":
                    parts.append(f"(CASE WHEN {var}.lo_{p}_set THEN toString({var}.lo_{p}) ELSE '_' END)")
                else:
                    parts.append(
                        f"(CASE WHEN {var}.lo_{p}_set THEN toString({var}.lo_{p}) + ':' + toString({var}.lo_{p}_strict) ELSE '_' END)"
                    )
            if tr.has_hi:
                if theory == "INT":
                    parts.append(f"(CASE WHEN {var}.hi_{p}_set THEN toString({var}.hi_{p}) ELSE '_' END)")
                else:
                    parts.append(
                        f"(CASE WHEN {var}.hi_{p}_set THEN toString({var}.hi_{p}) + ':' + toString({var}.hi_{p}_strict) ELSE '_' END)"
                    )
    return " + '|' + ".join(parts)


def _compile_unbounded_reduce(q: RempQuery, automaton: Automaton) -> CypherTranslation:
    """Compile an unbounded REMP using Theorem B native Cypher `reduce()` BFS closure."""
    plan: ParamPlan = analyze_parameters(automaton, q.theory)
    theory = q.theory
    regs = sorted(automaton.registers)
    need_path = q.path_var is not None and any(
        not item.is_literal and item.var_name == q.path_var for item in q.return_items
    )

    # 1. Build parameter tracking plan from `ParamPlan`
    tracks: dict[str, _ParamTrack] = {}
    for p in plan.elimination_order:
        spec: ParamSpec = plan.params[p]
        if spec.kind == "equality" and spec.equality_expr is not None:
            if not collect_attrs(spec.equality_expr) and not collect_regs(spec.equality_expr) and not collect_params(spec.equality_expr):
                tracks[p] = _ParamTrack(name=p, mode="const_eq", const_expr=spec.equality_expr)
            elif spec.equality_on_start and all(
                any(
                    isinstance(c, Cmp) and c.op == "==" and p in collect_params(c)
                    and (_isolate_single_param(c, p, theory=theory) is not None)
                    for c in conjuncts(st.guard)
                )
                for st in automaton.start_transitions
            ):
                tracks[p] = _ParamTrack(name=p, mode="start_eq", in_dedup_key=True)
            else:
                tracks[p] = _ParamTrack(name=p, mode="dynamic_eq", in_dedup_key=True)
        elif spec.kind in ("lower_bounded", "upper_bounded", "interval", "unconstrained"):
            has_lo = bool(spec.lower_bounds)
            has_hi = bool(spec.upper_bounds)
            tracks[p] = _ParamTrack(
                name=p,
                mode="bounded",
                has_lo=has_lo,
                has_hi=has_hi,
                in_dedup_key=(has_lo and has_hi),
            )
        else:
            raise NotImplementedError(
                f"Unbounded Cypher compiler cannot handle parameter ?{p} of kind {spec.kind!r}"
            )

    # Collect all edge & node attributes referenced in dynamic guards/updates across step_transitions
    step_edge_attrs: set[str] = set()
    step_node_attrs: set[str] = set()
    step_classifications: list[tuple[_GuardClassification, _GuardClassification]] = []
    for step in automaton.step_transitions:
        e_cls = _classify_transition_guard(step.edge.guard, tracks, is_start=False, theory=theory)
        n_cls = _classify_transition_guard(step.node.guard, tracks, is_start=False, theory=theory)
        step_classifications.append((e_cls, n_cls))
        for upd in step.edge.updates:
            step_edge_attrs.update(collect_attrs(upd.expr))
        for _, rhs in e_cls.eq_bindings:
            step_edge_attrs.update(collect_attrs(rhs))
        for _, rhs, _ in (*e_cls.lower_bounds, *e_cls.upper_bounds):
            step_edge_attrs.update(collect_attrs(rhs))
        for cg in e_cls.concrete_guards:
            if collect_params(cg) or collect_regs(cg):
                step_edge_attrs.update(collect_attrs(cg))
        for upd in step.node.updates:
            step_node_attrs.update(collect_attrs(upd.expr))
        for _, rhs in n_cls.eq_bindings:
            step_node_attrs.update(collect_attrs(rhs))
        for _, rhs, _ in (*n_cls.lower_bounds, *n_cls.upper_bounds):
            step_node_attrs.update(collect_attrs(rhs))
        for cg in n_cls.concrete_guards:
            if collect_params(cg) or collect_regs(cg):
                step_node_attrs.update(collect_attrs(cg))

    sorted_e_attrs = sorted(step_edge_attrs)
    sorted_n_attrs = sorted(step_node_attrs)

    # 2. Build `initial` state collection clauses (one per start transition)
    init_calls: list[str] = []
    init_names: list[str] = []
    for si, st in enumerate(automaton.start_transitions):
        # If any update or guard reads a register not assigned in st.updates, start transition is UNSAT
        assigned_start = {u.reg for u in st.updates}
        if any(collect_regs(u.expr) for u in st.updates):
            continue
        if any(r not in assigned_start for r in collect_regs(st.guard)):
            continue

        s_cls = _classify_transition_guard(st.guard, tracks, is_start=True, theory=theory)
        n0_attr = lambda a: f"n0.{_ident(a)}"

        # Pre-compute start register expressions (from n0 attributes only)
        start_reg_exprs: dict[str, str] = {}
        for u in st.updates:
            start_reg_exprs[u.reg] = _expr_to_cypher(u.expr, theory, attr_resolver=n0_attr, numeric_ctx=True)

        start_reg_resolver = lambda r, _m=start_reg_exprs: _m[r]

        # Pre-compute start_eq parameter expressions (respecting dependency order)
        start_eq_exprs: dict[str, str] = {}
        pending_eqs = list(s_cls.eq_bindings)
        for _ in range(len(pending_eqs) + 1):
            still: list[tuple[str, Expr]] = []
            for p_name, rhs in pending_eqs:
                rhs_ps = collect_params(rhs)
                if all(rp in start_eq_exprs for rp in rhs_ps):
                    start_eq_exprs[p_name] = _expr_to_cypher(
                        rhs, theory,
                        attr_resolver=n0_attr,
                        param_resolver=lambda rp, _m=start_eq_exprs: _m[rp],
                        reg_resolver=start_reg_resolver,
                        numeric_ctx=True,
                    )
                else:
                    still.append((p_name, rhs))
            pending_eqs = still
            if not pending_eqs:
                break

        def _start_p_res(pname: str, _m: dict[str, str] = start_eq_exprs) -> str:
            return _m[pname]

        # Build WHERE predicates for start transition
        s_where: list[str] = []
        if q.start.kind == "const":
            s_where.append(f"n0._id = {_str_lit(q.start.name)}")
        for attr in sorted(st.required_properties):
            s_where.append(f"n0.{_ident(attr)} IS NOT NULL")
        for u in st.updates:
            for div in _collect_divisors(u.expr):
                dc = _expr_to_cypher(div, theory, attr_resolver=n0_attr, numeric_ctx=True)
                s_where.append(f"({dc} <> 0)")
        for _, rhs in s_cls.eq_bindings:
            for div in _collect_divisors(rhs):
                dc = _expr_to_cypher(
                    div, theory, attr_resolver=n0_attr, param_resolver=_start_p_res,
                    reg_resolver=start_reg_resolver, numeric_ctx=True,
                )
                s_where.append(f"({dc} <> 0)")
        for _, rhs, _ in (*s_cls.lower_bounds, *s_cls.upper_bounds):
            for div in _collect_divisors(rhs):
                dc = _expr_to_cypher(
                    div, theory, attr_resolver=n0_attr, param_resolver=_start_p_res,
                    reg_resolver=start_reg_resolver, numeric_ctx=True,
                )
                s_where.append(f"({dc} <> 0)")
        for cg in s_cls.concrete_guards:
            for div in _collect_divisors(cg):
                dc = _expr_to_cypher(
                    div, theory, attr_resolver=n0_attr, param_resolver=_start_p_res,
                    reg_resolver=start_reg_resolver, numeric_ctx=True,
                )
                s_where.append(f"({dc} <> 0)")
            s_where.append(
                _expr_to_cypher(
                    cg, theory, attr_resolver=n0_attr, param_resolver=_start_p_res,
                    reg_resolver=start_reg_resolver,
                )
            )

        # Build initial state map fields
        fields: list[str] = [
            "sid: n0._id",
            "nid: n0._id",
            f"st: {st.dst}",
        ]
        if need_path:
            fields.append("path: '(' + n0._id + ')'")

        for r in regs:
            if r in start_reg_exprs:
                fields.append(f"r_{r}_def: true")
                fields.append(f"r_{r}: {start_reg_exprs[r]}")
            else:
                fields.append(f"r_{r}_def: false")
                fields.append(f"r_{r}: 0")

        for p in sorted(tracks):
            tr = tracks[p]
            if tr.mode == "const_eq":
                continue
            if tr.mode == "start_eq":
                fields.append(f"p_{p}: {start_eq_exprs[p]}")
            elif tr.mode == "dynamic_eq":
                if p in start_eq_exprs:
                    fields.append(f"p_{p}_set: true")
                    fields.append(f"p_{p}: {start_eq_exprs[p]}")
                else:
                    fields.append(f"p_{p}_set: false")
                    fields.append(f"p_{p}: 0")
            elif tr.mode == "bounded":
                p_lbs = [(rhs, strict) for pname, rhs, strict in s_cls.lower_bounds if pname == p]
                p_ubs = [(rhs, strict) for pname, rhs, strict in s_cls.upper_bounds if pname == p]
                if tr.has_lo:
                    cur_s, cur_v, cur_st = "false", "0", ("false" if theory == "REAL" else None)
                    for rhs, strict in p_lbs:
                        rc = _expr_to_cypher(
                            rhs, theory, attr_resolver=n0_attr, param_resolver=_start_p_res,
                            reg_resolver=start_reg_resolver, numeric_ctx=True,
                        )
                        cur_s, cur_v, cur_st = _merge_lower_cypher(cur_s, cur_v, cur_st, rc, strict, theory)
                    fields.append(f"lo_{p}_set: {cur_s}")
                    fields.append(f"lo_{p}: {cur_v}")
                    if theory == "REAL":
                        fields.append(f"lo_{p}_strict: {cur_st}")
                if tr.has_hi:
                    cur_s, cur_v, cur_st = "false", "0", ("false" if theory == "REAL" else None)
                    for rhs, strict in p_ubs:
                        rc = _expr_to_cypher(
                            rhs, theory, attr_resolver=n0_attr, param_resolver=_start_p_res,
                            reg_resolver=start_reg_resolver, numeric_ctx=True,
                        )
                        cur_s, cur_v, cur_st = _merge_upper_cypher(cur_s, cur_v, cur_st, rc, strict, theory)
                    fields.append(f"hi_{p}_set: {cur_s}")
                    fields.append(f"hi_{p}: {cur_v}")
                    if theory == "REAL":
                        fields.append(f"hi_{p}_strict: {cur_st}")

        raw_map = "{" + ", ".join(fields) + "}"
        key_expr = _build_dedup_key_expr("_s0", regs, tracks, theory)
        sat_checks = [c for p in sorted(tracks) if (c := _bound_sat_cypher(tracks[p], "_s0", theory))]
        sat_where = f"\n  WHERE {' AND '.join(sat_checks)}" if sat_checks else ""

        iname = f"_init{si}"
        init_names.append(iname)
        where_line = f"\n  WHERE {' AND '.join(s_where)}" if s_where else ""
        init_calls.append(
            f"CALL () {{\n"
            f"  MATCH {_node_pattern('n0', st.label)}{where_line}\n"
            f"  WITH {raw_map} AS _s0{sat_where}\n"
            f"  RETURN collect(_s0 {{ .*, key: {key_expr} }}) AS {iname}\n"
            f"}}"
        )

    cols = [item.alias for item in q.return_items]
    if not init_names:
        return CypherTranslation(
            query=_empty_result_query(q),
            params={},
            columns=cols,
            strategy="unbounded_empty_init",
            equivalence_class="exact_unbounded",
            caveats=(),
        )

    # 3. Build `arcs` collection (one CALL () per StepTransition, preserving AST step priority!)
    arc_calls: list[str] = []
    arc_names: list[str] = []
    for step_idx, (step, (e_cls, n_cls)) in enumerate(zip(automaton.step_transitions, step_classifications)):
        edge_pat = _edge_pattern("r", step.edge.label, step.edge.direction)
        node_pat = _node_pattern("v", step.node.label)
        a_where: list[str] = []
        for attr in sorted(step.edge.required_properties):
            a_where.append(f"r.{_ident(attr)} IS NOT NULL")
        for attr in sorted(step.node.required_properties):
            a_where.append(f"v.{_ident(attr)} IS NOT NULL")
        # Push static (param-free, reg-free) guards directly into the edge MATCH!
        for cg in e_cls.concrete_guards:
            if not collect_params(cg) and not collect_regs(cg):
                for div in _collect_divisors(cg):
                    dc = _expr_to_cypher(div, theory, attr_resolver=lambda a: f"r.{_ident(a)}", numeric_ctx=True)
                    a_where.append(f"({dc} <> 0)")
                a_where.append(_expr_to_cypher(cg, theory, attr_resolver=lambda a: f"r.{_ident(a)}"))
        for cg in n_cls.concrete_guards:
            if not collect_params(cg) and not collect_regs(cg):
                for div in _collect_divisors(cg):
                    dc = _expr_to_cypher(div, theory, attr_resolver=lambda a: f"v.{_ident(a)}", numeric_ctx=True)
                    a_where.append(f"({dc} <> 0)")
                a_where.append(_expr_to_cypher(cg, theory, attr_resolver=lambda a: f"v.{_ident(a)}"))

        arc_fields = [
            "src: u._id",
            "dst: v._id",
            f"fromSt: {step.src}",
            f"toSt: {step.dst}",
            f"stepIdx: {step_idx}",
        ]
        if need_path:
            lbl = step.edge.label
            if step.edge.direction == "out":
                arc_fields.append(f"seg: {_str_lit(f'-[:{lbl}]->(')} + v._id + ')'")
            else:
                arc_fields.append(f"seg: {_str_lit(f'<-[:{lbl}]-(')} + v._id + ')'")
        for a in sorted_e_attrs:
            arc_fields.append(f"e_{a}: r.{_ident(a)}")
        for a in sorted_n_attrs:
            arc_fields.append(f"v_{a}: v.{_ident(a)}")

        aname = f"_arcs{step_idx}"
        arc_names.append(aname)
        where_line = f"\n  WHERE {' AND '.join(a_where)}" if a_where else ""
        arc_calls.append(
            f"CALL () {{\n"
            f"  MATCH (u:__Node){edge_pat}{node_pat}{where_line}\n"
            f"  RETURN collect({{{', '.join(arc_fields)}}}) AS {aname}\n"
            f"}}"
        )

    # 4. Build per-step dynamic transition logic inside Theorem B `reduce()`
    # For each step_idx, build:
    #   - pre-update condition (definedness of regs read in updates, dynamic edge/node guards)
    #   - updated register expressions (edge simultaneous update -> node simultaneous update)
    #   - updated parameter fields (dynamic_eq bindings, lower/upper bound merges)
    #   - post-update dynamic concrete guards (reading updated regs!)
    # Note: we emit a clean per-step CASE dispatch over `arc.stepIdx`!

    def _cur_param_res(p: str) -> str:
        return f"cur.p_{p}"

    # Pre-build per-step register update & guard formulas
    step_pre_conds: list[str] = []
    step_post_conds: list[str] = []
    step_reg_updates: dict[str, list[tuple[int, str, str]]] = {r: [] for r in regs}  # reg -> [(step_idx, def_expr, val_expr)]
    step_dyn_eq: dict[str, list[tuple[int, str]]] = {
        p: [] for p, tr in tracks.items() if tr.mode == "dynamic_eq"
    }
    step_lo_updates: dict[str, list[tuple[int, str, str, str | None]]] = {
        p: [] for p, tr in tracks.items() if tr.mode == "bounded" and tr.has_lo
    }
    step_hi_updates: dict[str, list[tuple[int, str, str, str | None]]] = {
        p: [] for p, tr in tracks.items() if tr.mode == "bounded" and tr.has_hi
    }

    arc_e_attr = lambda a: f"arc.e_{a}"
    arc_v_attr = lambda a: f"arc.v_{a}"
    cur_reg_res = lambda r: f"cur.r_{r}"
    raw_reg_res = lambda r: f"raw.r_{r}"

    for step_idx, (step, (e_cls, n_cls)) in enumerate(zip(automaton.step_transitions, step_classifications)):
        pre_checks: list[str] = []
        post_checks: list[str] = []

        # Edge register updates (read `cur.r_*` simultaneously)
        edge_reg_def: dict[str, str] = {r: f"cur.r_{r}_def" for r in regs}
        edge_reg_val: dict[str, str] = {r: f"cur.r_{r}" for r in regs}
        for u in step.edge.updates:
            for rr in sorted(collect_regs(u.expr)):
                pre_checks.append(f"cur.r_{rr}_def")
            for div in _collect_divisors(u.expr):
                dc = _expr_to_cypher(
                    div, theory, attr_resolver=arc_e_attr, param_resolver=_cur_param_res,
                    reg_resolver=cur_reg_res, numeric_ctx=True,
                )
                pre_checks.append(f"({dc} <> 0)")
            edge_reg_def[u.reg] = "true"
            edge_reg_val[u.reg] = _expr_to_cypher(
                u.expr, theory, attr_resolver=arc_e_attr, param_resolver=_cur_param_res,
                reg_resolver=cur_reg_res, numeric_ctx=True,
            )

        # Edge dynamic guards (evaluated AFTER edge updates, reading `edge_reg_val`)
        e_reg_res = lambda r, _m=edge_reg_val: _m[r]
        for rr in sorted(collect_regs(step.edge.guard)):
            if edge_reg_def[rr] != "true":
                pre_checks.append(edge_reg_def[rr])
        for cg in e_cls.concrete_guards:
            if collect_params(cg) or collect_regs(cg):
                for rp in sorted(collect_params(cg)):
                    if tracks[rp].mode == "dynamic_eq":
                        pre_checks.append(f"cur.p_{rp}_set")
                for div in _collect_divisors(cg):
                    dc = _expr_to_cypher(
                        div, theory, attr_resolver=arc_e_attr, param_resolver=_cur_param_res,
                        reg_resolver=e_reg_res, numeric_ctx=True,
                    )
                    pre_checks.append(f"({dc} <> 0)")
                pre_checks.append(
                    _expr_to_cypher(
                        cg, theory, attr_resolver=arc_e_attr, param_resolver=_cur_param_res,
                        reg_resolver=e_reg_res,
                    )
                )

        # Node register updates (read `edge_reg_val` simultaneously)
        node_reg_def: dict[str, str] = dict(edge_reg_def)
        node_reg_val: dict[str, str] = dict(edge_reg_val)
        for u in step.node.updates:
            for rr in sorted(collect_regs(u.expr)):
                if edge_reg_def[rr] != "true":
                    pre_checks.append(edge_reg_def[rr])
            for div in _collect_divisors(u.expr):
                dc = _expr_to_cypher(
                    div, theory, attr_resolver=arc_v_attr, param_resolver=_cur_param_res,
                    reg_resolver=e_reg_res, numeric_ctx=True,
                )
                pre_checks.append(f"({dc} <> 0)")
            node_reg_def[u.reg] = "true"
            node_reg_val[u.reg] = _expr_to_cypher(
                u.expr, theory, attr_resolver=arc_v_attr, param_resolver=_cur_param_res,
                reg_resolver=e_reg_res, numeric_ctx=True,
            )

        for r in regs:
            if node_reg_def[r] != f"cur.r_{r}_def" or node_reg_val[r] != f"cur.r_{r}":
                step_reg_updates[r].append((step_idx, node_reg_def[r], node_reg_val[r]))

        # Node dynamic guards (evaluated AFTER node updates, reading `raw.r_*` and `raw._v_*`!)
        for rr in sorted(collect_regs(step.node.guard)):
            if node_reg_def[rr] != "true":
                post_checks.append(f"raw.r_{rr}_def")
        for cg in n_cls.concrete_guards:
            if collect_params(cg) or collect_regs(cg):
                for rp in sorted(collect_params(cg)):
                    if tracks[rp].mode == "dynamic_eq":
                        post_checks.append(f"raw.p_{rp}_set")
                for div in _collect_divisors(cg):
                    dc = _expr_to_cypher(
                        div, theory, attr_resolver=lambda a: f"raw._v_{a}",
                        param_resolver=lambda rp: f"raw.p_{rp}",
                        reg_resolver=raw_reg_res, numeric_ctx=True,
                    )
                    post_checks.append(f"({dc} <> 0)")
                post_checks.append(
                    _expr_to_cypher(
                        cg, theory, attr_resolver=lambda a: f"raw._v_{a}",
                        param_resolver=lambda rp: f"raw.p_{rp}",
                        reg_resolver=raw_reg_res,
                    )
                )

        # Dynamic equality bindings on edge then node: deduplicate per `(p_name, step_idx)`
        # so edge + node bindings for the same parameter on the same step enforce equality
        # with each other AND emit a single CASE branch in `_case_by_step`.
        step_bound_dyn_eq: dict[str, str] = {}

        def _after_edge_param_res(rp: str, _b: dict[str, str] = step_bound_dyn_eq) -> str:
            if rp in _b:
                return f"(CASE WHEN cur.p_{rp}_set THEN cur.p_{rp} ELSE {_b[rp]} END)"
            return f"cur.p_{rp}"

        for p_name, rhs in e_cls.eq_bindings:
            for div in _collect_divisors(rhs):
                dc = _expr_to_cypher(
                    div, theory, attr_resolver=arc_e_attr, param_resolver=_after_edge_param_res,
                    reg_resolver=e_reg_res, numeric_ctx=True,
                )
                pre_checks.append(f"({dc} <> 0)")
            rc = _expr_to_cypher(
                rhs, theory, attr_resolver=arc_e_attr, param_resolver=_after_edge_param_res,
                reg_resolver=e_reg_res, numeric_ctx=True,
            )
            if p_name in step_bound_dyn_eq:
                pre_checks.append(f"({step_bound_dyn_eq[p_name]} = {rc})")
            else:
                step_bound_dyn_eq[p_name] = rc
                pre_checks.append(f"(NOT cur.p_{p_name}_set OR cur.p_{p_name} = {rc})")
                step_dyn_eq[p_name].append((step_idx, rc))

        for p_name, rhs in n_cls.eq_bindings:
            for div in _collect_divisors(rhs):
                dc = _expr_to_cypher(
                    div, theory, attr_resolver=arc_v_attr, param_resolver=_after_edge_param_res,
                    reg_resolver=lambda r, _m=node_reg_val: _m[r], numeric_ctx=True,
                )
                pre_checks.append(f"({dc} <> 0)")
            rc = _expr_to_cypher(
                rhs, theory, attr_resolver=arc_v_attr, param_resolver=_after_edge_param_res,
                reg_resolver=lambda r, _m=node_reg_val: _m[r], numeric_ctx=True,
            )
            if p_name in step_bound_dyn_eq:
                pre_checks.append(f"({step_bound_dyn_eq[p_name]} = {rc})")
            else:
                step_bound_dyn_eq[p_name] = rc
                pre_checks.append(f"(NOT cur.p_{p_name}_set OR cur.p_{p_name} = {rc})")
                step_dyn_eq[p_name].append((step_idx, rc))

        # Lower & upper bound updates for bounded parameters on this step
        for p, tr in tracks.items():
            if tr.mode != "bounded":
                continue
            if tr.has_lo:
                c_s = f"cur.lo_{p}_set"
                c_v = f"cur.lo_{p}"
                c_st = f"cur.lo_{p}_strict" if theory == "REAL" else None
                changed_lo = False
                for pn, rhs, strict in e_cls.lower_bounds:
                    if pn == p:
                        for div in _collect_divisors(rhs):
                            dc = _expr_to_cypher(
                                div, theory, attr_resolver=arc_e_attr, param_resolver=_after_edge_param_res,
                                reg_resolver=e_reg_res, numeric_ctx=True,
                            )
                            pre_checks.append(f"({dc} <> 0)")
                        rc = _expr_to_cypher(
                            rhs, theory, attr_resolver=arc_e_attr, param_resolver=_after_edge_param_res,
                            reg_resolver=e_reg_res, numeric_ctx=True,
                        )
                        c_s, c_v, c_st = _merge_lower_cypher(c_s, c_v, c_st, rc, strict, theory)
                        changed_lo = True
                for pn, rhs, strict in n_cls.lower_bounds:
                    if pn == p:
                        for div in _collect_divisors(rhs):
                            dc = _expr_to_cypher(
                                div, theory, attr_resolver=arc_v_attr, param_resolver=_after_edge_param_res,
                                reg_resolver=lambda r, _m=node_reg_val: _m[r], numeric_ctx=True,
                            )
                            pre_checks.append(f"({dc} <> 0)")
                        rc = _expr_to_cypher(
                            rhs, theory, attr_resolver=arc_v_attr, param_resolver=_after_edge_param_res,
                            reg_resolver=lambda r, _m=node_reg_val: _m[r], numeric_ctx=True,
                        )
                        c_s, c_v, c_st = _merge_lower_cypher(c_s, c_v, c_st, rc, strict, theory)
                        changed_lo = True
                if changed_lo:
                    step_lo_updates[p].append((step_idx, c_s, c_v, c_st))

            if tr.has_hi:
                c_s = f"cur.hi_{p}_set"
                c_v = f"cur.hi_{p}"
                c_st = f"cur.hi_{p}_strict" if theory == "REAL" else None
                changed_hi = False
                for pn, rhs, strict in e_cls.upper_bounds:
                    if pn == p:
                        for div in _collect_divisors(rhs):
                            dc = _expr_to_cypher(
                                div, theory, attr_resolver=arc_e_attr, param_resolver=_after_edge_param_res,
                                reg_resolver=e_reg_res, numeric_ctx=True,
                            )
                            pre_checks.append(f"({dc} <> 0)")
                        rc = _expr_to_cypher(
                            rhs, theory, attr_resolver=arc_e_attr, param_resolver=_after_edge_param_res,
                            reg_resolver=e_reg_res, numeric_ctx=True,
                        )
                        c_s, c_v, c_st = _merge_upper_cypher(c_s, c_v, c_st, rc, strict, theory)
                        changed_hi = True
                for pn, rhs, strict in n_cls.upper_bounds:
                    if pn == p:
                        for div in _collect_divisors(rhs):
                            dc = _expr_to_cypher(
                                div, theory, attr_resolver=arc_v_attr, param_resolver=_after_edge_param_res,
                                reg_resolver=lambda r, _m=node_reg_val: _m[r], numeric_ctx=True,
                            )
                            pre_checks.append(f"({dc} <> 0)")
                        rc = _expr_to_cypher(
                            rhs, theory, attr_resolver=arc_v_attr, param_resolver=_after_edge_param_res,
                            reg_resolver=lambda r, _m=node_reg_val: _m[r], numeric_ctx=True,
                        )
                        c_s, c_v, c_st = _merge_upper_cypher(c_s, c_v, c_st, rc, strict, theory)
                        changed_hi = True
                if changed_hi:
                    step_hi_updates[p].append((step_idx, c_s, c_v, c_st))

        step_pre_conds.append(" AND ".join(dict.fromkeys(pre_checks)) if pre_checks else "true")
        step_post_conds.append(" AND ".join(dict.fromkeys(post_checks)) if post_checks else "true")

    def _case_by_step(cases: list[tuple[int, str]], default: str) -> str:
        if not cases:
            return default
        # Group identical expressions to keep Cypher concise!
        grouped: dict[str, list[int]] = {}
        for idx, expr_s in cases:
            grouped.setdefault(expr_s, []).append(idx)
        whens: list[str] = []
        for expr_s, idxs in grouped.items():
            if len(idxs) == 1:
                whens.append(f"WHEN arc.stepIdx = {idxs[0]} THEN {expr_s}")
            else:
                whens.append(f"WHEN arc.stepIdx IN [{', '.join(map(str, idxs))}] THEN {expr_s}")
        return f"(CASE {' '.join(whens)} ELSE {default} END)"

    def _cond_by_step(conds: list[str], step_var: str) -> str:
        non_triv = [(i, c) for i, c in enumerate(conds) if c != "true"]
        if not non_triv:
            return "true"
        grouped: dict[str, list[int]] = {}
        for idx, c in non_triv:
            grouped.setdefault(c, []).append(idx)
        whens: list[str] = []
        for c, idxs in grouped.items():
            if len(idxs) == 1:
                whens.append(f"WHEN {step_var} = {idxs[0]} THEN {c}")
            else:
                whens.append(f"WHEN {step_var} IN [{', '.join(map(str, idxs))}] THEN {c}")
        return f"(CASE {' '.join(whens)} ELSE true END)"

    pre_guard_expr = _cond_by_step(step_pre_conds, "arc.stepIdx")
    post_guard_expr = _cond_by_step(step_post_conds, "raw._stepIdx")

    # Build `raw` next-state map expression inside `arc IN arcs` comprehension
    raw_fields: list[str] = [
        "sid: cur.sid",
        "nid: arc.dst",
        "st: arc.toSt",
        "_stepIdx: arc.stepIdx",
    ]
    if need_path:
        raw_fields.append("path: cur.path + arc.seg")
    # Pass through needed node attrs for post-update guards (when post_guard_expr != "true")
    if post_guard_expr != "true":
        for a in sorted_n_attrs:
            raw_fields.append(f"_v_{a}: arc.v_{a}")

    for r in regs:
        def_cases = [(i, d) for i, d, _ in step_reg_updates[r]]
        val_cases = [(i, v) for i, _, v in step_reg_updates[r]]
        raw_fields.append(f"r_{r}_def: {_case_by_step(def_cases, f'cur.r_{r}_def')}")
        raw_fields.append(f"r_{r}: {_case_by_step(val_cases, f'cur.r_{r}')}")

    for p in sorted(tracks):
        tr = tracks[p]
        if tr.mode == "const_eq":
            continue
        if tr.mode == "start_eq":
            raw_fields.append(f"p_{p}: cur.p_{p}")
        elif tr.mode == "dynamic_eq":
            set_cases = [(i, "true") for i, _ in step_dyn_eq[p]]
            val_cases = [(i, f"(CASE WHEN cur.p_{p}_set THEN cur.p_{p} ELSE {v} END)") for i, v in step_dyn_eq[p]]
            raw_fields.append(f"p_{p}_set: {_case_by_step(set_cases, f'cur.p_{p}_set')}")
            raw_fields.append(f"p_{p}: {_case_by_step(val_cases, f'cur.p_{p}')}")
        elif tr.mode == "bounded":
            if tr.has_lo:
                s_cases = [(i, s) for i, s, _, _ in step_lo_updates[p]]
                v_cases = [(i, v) for i, _, v, _ in step_lo_updates[p]]
                raw_fields.append(f"lo_{p}_set: {_case_by_step(s_cases, f'cur.lo_{p}_set')}")
                raw_fields.append(f"lo_{p}: {_case_by_step(v_cases, f'cur.lo_{p}')}")
                if theory == "REAL":
                    st_cases = [(i, st_e) for i, _, _, st_e in step_lo_updates[p] if st_e is not None]
                    raw_fields.append(f"lo_{p}_strict: {_case_by_step(st_cases, f'cur.lo_{p}_strict')}")
            if tr.has_hi:
                s_cases = [(i, s) for i, s, _, _ in step_hi_updates[p]]
                v_cases = [(i, v) for i, _, v, _ in step_hi_updates[p]]
                raw_fields.append(f"hi_{p}_set: {_case_by_step(s_cases, f'cur.hi_{p}_set')}")
                raw_fields.append(f"hi_{p}: {_case_by_step(v_cases, f'cur.hi_{p}')}")
                if theory == "REAL":
                    st_cases = [(i, st_e) for i, _, _, st_e in step_hi_updates[p] if st_e is not None]
                    raw_fields.append(f"hi_{p}_strict: {_case_by_step(st_cases, f'cur.hi_{p}_strict')}")

    # Combine post-update guard & parameter bound feasibility on `raw`
    raw_where_parts: list[str] = []
    if post_guard_expr != "true":
        raw_where_parts.append(post_guard_expr)
    for p in sorted(tracks):
        sat_c = _bound_sat_cypher(tracks[p], "raw", theory)
        if sat_c is not None:
            raw_where_parts.append(sat_c)
    raw_where_clause = f" WHERE {' AND '.join(raw_where_parts)}" if raw_where_parts else ""

    # Clean final state fields (strip temporary `_stepIdx` and `_v_*`, attach `key`)
    clean_state_fields = [
        "sid: raw.sid",
        "nid: raw.nid",
        "st: raw.st",
    ]
    if need_path:
        clean_state_fields.append("path: raw.path")
    for r in regs:
        clean_state_fields.append(f"r_{r}_def: raw.r_{r}_def")
        clean_state_fields.append(f"r_{r}: raw.r_{r}")
    for p in sorted(tracks):
        tr = tracks[p]
        if tr.mode == "const_eq":
            continue
        if tr.mode == "start_eq":
            clean_state_fields.append(f"p_{p}: raw.p_{p}")
        elif tr.mode == "dynamic_eq":
            clean_state_fields.append(f"p_{p}_set: raw.p_{p}_set")
            clean_state_fields.append(f"p_{p}: raw.p_{p}")
        elif tr.mode == "bounded":
            if tr.has_lo:
                clean_state_fields.append(f"lo_{p}_set: raw.lo_{p}_set")
                clean_state_fields.append(f"lo_{p}: raw.lo_{p}")
                if theory == "REAL":
                    clean_state_fields.append(f"lo_{p}_strict: raw.lo_{p}_strict")
            if tr.has_hi:
                clean_state_fields.append(f"hi_{p}_set: raw.hi_{p}_set")
                clean_state_fields.append(f"hi_{p}: raw.hi_{p}")
                if theory == "REAL":
                    clean_state_fields.append(f"hi_{p}_strict: raw.hi_{p}_strict")
    nxt_key_expr = _build_dedup_key_expr("raw", regs, tracks, theory)
    clean_state_fields.append(f"key: {nxt_key_expr}")

    # Graph-derived round bound (Theorem B: zero hardcoded hop cap!)
    num_states = max(len(automaton.edge_states), 1)
    needs_expanded_rounds = (
        automaton.uses_registers
        or any(tr.in_dedup_key and tr.mode in ("bounded", "dynamic_eq") for tr in tracks.values())
    )
    if needs_expanded_rounds:
        rounds_expr = f"range(1, _nodeCount * {num_states} * (_nodeCount + 1))"
    else:
        rounds_expr = f"range(1, _nodeCount * {num_states})"

    arc_where = "arc.src = cur.nid AND arc.fromSt = cur.st"
    if pre_guard_expr != "true":
        arc_where += f" AND {pre_guard_expr}"

    # Final acceptance filter & witness projection
    accept_list = ", ".join(str(s) for s in sorted(automaton.accept_states))
    final_where = [f"st.st IN [{accept_list}]"]
    if q.is_same_var_endpoints:
        final_where.append("st.nid = st.sid")
    elif q.end.kind == "const":
        final_where.append(f"st.nid = {_str_lit(q.end.name)}")

    def _witness_expr_for_param(p: str, var: str = "_w") -> str:
        tr = tracks[p]
        if tr.mode == "const_eq":
            assert tr.const_expr is not None
            return _expr_to_cypher(tr.const_expr, theory, attr_resolver=lambda a: a, numeric_ctx=True)
        if tr.mode == "start_eq":
            return f"{var}.p_{p}"
        if tr.mode == "dynamic_eq":
            return f"(CASE WHEN {var}.p_{p}_set THEN {var}.p_{p} ELSE 0 END)"
        # Bounded parameter tight witness extraction
        if theory == "INT":
            if tr.has_lo and tr.has_hi:
                return f"(CASE WHEN {var}.lo_{p}_set THEN {var}.lo_{p} WHEN {var}.hi_{p}_set THEN {var}.hi_{p} ELSE 0 END)"
            if tr.has_lo:
                return f"(CASE WHEN {var}.lo_{p}_set THEN {var}.lo_{p} ELSE 0 END)"
            if tr.has_hi:
                return f"(CASE WHEN {var}.hi_{p}_set THEN {var}.hi_{p} ELSE 0 END)"
            return "0"
        # REAL theory
        if tr.has_lo and tr.has_hi:
            lo_step = _cypher_real_step(f"{var}.lo_{p}")
            hi_step = _cypher_real_step(f"{var}.hi_{p}")
            return (
                f"(CASE "
                f"WHEN {var}.lo_{p}_set AND {var}.hi_{p}_set THEN "
                f"(CASE WHEN NOT {var}.lo_{p}_strict THEN {var}.lo_{p} ELSE (toFloat({var}.lo_{p}) + toFloat({var}.hi_{p})) / 2.0 END) "
                f"WHEN {var}.lo_{p}_set THEN (CASE WHEN {var}.lo_{p}_strict THEN toFloat({var}.lo_{p}) + {lo_step} ELSE {var}.lo_{p} END) "
                f"WHEN {var}.hi_{p}_set THEN (CASE WHEN {var}.hi_{p}_strict THEN toFloat({var}.hi_{p}) - {hi_step} ELSE {var}.hi_{p} END) "
                f"ELSE 0.0 END)"
            )
        if tr.has_lo:
            lo_step = _cypher_real_step(f"{var}.lo_{p}")
            return f"(CASE WHEN NOT {var}.lo_{p}_set THEN 0.0 WHEN {var}.lo_{p}_strict THEN toFloat({var}.lo_{p}) + {lo_step} ELSE {var}.lo_{p} END)"
        if tr.has_hi:
            hi_step = _cypher_real_step(f"{var}.hi_{p}")
            return f"(CASE WHEN NOT {var}.hi_{p}_set THEN 0.0 WHEN {var}.hi_{p}_strict THEN toFloat({var}.hi_{p}) - {hi_step} ELSE {var}.hi_{p} END)"
        return "0.0"

    if theory == "REAL":
        for p in sorted(tracks):
            tr = tracks[p]
            if tr.mode != "bounded":
                continue
            w_st = _witness_expr_for_param(p, var="st")
            if tr.has_lo:
                final_where.append(f"(NOT st.lo_{p}_set OR NOT st.lo_{p}_strict OR ({w_st} > st.lo_{p}))")
            if tr.has_hi:
                final_where.append(f"(NOT st.hi_{p}_set OR NOT st.hi_{p}_strict OR ({w_st} < st.hi_{p}))")

    if q.outer_where is not None:
        def _ow_unbounded_param_res(name: str) -> str:
            if q.start.kind == "var" and name == q.start.name:
                return "st.sid"
            if q.end.kind == "var" and name == q.end.name:
                return "st.nid"
            if name in tracks:
                return _witness_expr_for_param(name, var="st")
            raise KeyError(f"Outer WHERE variable ?{name} not bound by query")

        def _ow_unbounded_attr_res(name: str) -> str:
            raise ValueError(f"Unsupported unqualified attribute {name!r} in outer WHERE")

        for div in _collect_divisors(q.outer_where):
            div_c = _expr_to_cypher(
                div, "REAL", attr_resolver=_ow_unbounded_attr_res,
                param_resolver=_ow_unbounded_param_res, numeric_ctx=True,
            )
            final_where.append(f"({div_c} <> 0)")
        final_where.append(
            _expr_to_cypher(
                q.outer_where, "REAL", attr_resolver=_ow_unbounded_attr_res,
                param_resolver=_ow_unbounded_param_res,
            )
        )

    ret_exprs: list[str] = []
    for item in q.return_items:
        if item.is_literal:
            expr_s = _literal_return_expr(item.var_name)
        elif q.start.kind == "var" and item.var_name == q.start.name:
            expr_s = "_s_id"
        elif q.end.kind == "var" and item.var_name == q.end.name:
            expr_s = "_t_id"
        elif q.path_var is not None and item.var_name == q.path_var:
            expr_s = "'[' + _w.path + ']'"
        elif item.var_name in tracks:
            expr_s = _witness_expr_for_param(item.var_name)
        else:
            raise KeyError(f"RETURN variable ?{item.var_name} not bound by query")
        ret_exprs.append(f"{expr_s} AS {_alias(item.alias)}")

    limit_clause = f"\nLIMIT {q.limit}" if q.limit is not None else ""

    init_concat = " + ".join(init_names)
    arc_concat = " + ".join(arc_names) if arc_names else "[]"

    query_parts: list[str] = [
        "MATCH (_all:__Node)",
        "WITH count(_all) AS _nodeCount",
        *init_calls,
        *arc_calls,
        f"WITH _nodeCount, ({init_concat}) AS _initial, ({arc_concat}) AS _arcs",
        "WITH reduce(",
        "  acc = {frontier: _initial, reached: _initial, visited: [s IN _initial | s.key]},",
        f"  _round IN {rounds_expr} |",
        "  CASE",
        "    WHEN size(acc.frontier) = 0 THEN acc",
        "    ELSE reduce(",
        "      stepAcc = {frontier: [], reached: acc.reached, visited: acc.visited},",
        "      cur IN acc.frontier |",
        "      reduce(",
        "        innerAcc = stepAcc,",
        "        nxt IN [",
        "          raw IN [",
        "            arc IN _arcs",
        f"            WHERE {arc_where}",
        f"            | {{{', '.join(raw_fields)}}}",
        f"          ]{raw_where_clause}",
        f"          | {{{', '.join(clean_state_fields)}}}",
        "        ] |",
        "        CASE",
        "          WHEN NOT (nxt.key IN innerAcc.visited)",
        "          THEN {",
        "            frontier: innerAcc.frontier + [nxt],",
        "            reached: innerAcc.reached + [nxt],",
        "            visited: innerAcc.visited + [nxt.key]",
        "          }",
        "          ELSE innerAcc",
        "        END",
        "      )",
        "    )",
        "  END",
        ") AS _closure",
        "UNWIND _closure.reached AS st",
        "WITH st",
        f"WHERE {' AND '.join(final_where)}",
        "WITH st.sid AS _s_id, st.nid AS _t_id, head(collect(st)) AS _w",
        f"RETURN {', '.join(ret_exprs)}{limit_clause}",
    ]

    return CypherTranslation(
        query="\n".join(query_parts),
        params={},
        columns=cols,
        strategy="unbounded_reduce_closure",
        equivalence_class="exact_unbounded",
        caveats=(
            "Theorem B native Cypher reduce() BFS closure with graph-derived round bound (zero hardcoded hop cap).",
            "Preserves full WALK semantics (edge/vertex reuse) and NULL-free canonical state keys on Neo4j 5.26.",
        ),
    )


# ---------------------------------------------------------------------------
# Public Compiler Entrypoint
# ---------------------------------------------------------------------------

def translate_to_cypher(
    query: RempQuery | str,
    *,
    mdb_inverse_semantics: bool = True,
    allow_implicit_node_on_edge_repeat: bool = False,
) -> CypherTranslation:
    """Compile a REMP query (AST or MQL text) into pure read-only native Cypher."""
    q = parse_remp(query) if isinstance(query, str) else query
    automaton = compile_automaton(
        q.pattern,
        mdb_inverse_semantics=mdb_inverse_semantics,
        allow_implicit_node_on_edge_repeat=allow_implicit_node_on_edge_repeat,
    )
    if automaton.is_star_free:
        return _compile_star_free(q, automaton)
    return _compile_unbounded_reduce(q, automaton)


compile_remp_to_cypher = translate_to_cypher


__all__ = [
    "CypherTranslation",
    "translate_to_cypher",
    "compile_remp_to_cypher",
]
