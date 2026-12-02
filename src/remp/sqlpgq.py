"""General REMP -> SQL/PGQ (+ Recursive SQL) compiler for DuckDB + DuckPGQ.

Grounded in:
  - `Translate/unbounded-remp-native-query-translation.md` §6 (Theorem A)
  - `Translate/expressiveness-formal-semantics-and-experiment-translation.md` §§6.2, 8.3-8.5

Design invariants:
  1. Pure AST/IR compilation: reads ONLY parsed `RempQuery` / `Automaton` / `ParamPlan`.
     Zero case-name matching, zero oracle/CSV access, zero hardcoded property schemas.
  2. Real SQL/PGQ `GRAPH_TABLE` materialization in `setup_sql`: extracts vertex and edge
     relations from `CREATE PROPERTY GRAPH remp_graph ...` into session-local temp tables
     (`remp_pgq_nodes`, `remp_pgq_edges`) and NEVER nests `GRAPH_TABLE` inside
     `WITH RECURSIVE` (avoiding DuckPGQ 1.4.4's recursive-rewrite segfault).
  3. Exact semantics:
     - Star-free REMPs (`automaton.is_star_free`): direct relational joins over
       `remp_pgq_nodes`/`remp_pgq_edges` (including zero-hop `s == t` and multi-branch
       `UNION ALL`), exact symbolic register provenance (`a_i = U_i(a_{i-1}, b_i)`,
       post-update `phi_i(a_i, mu)`), strict pre-simplification definedness checks,
       exact `INT` (`HUGEINT` + Python-consistent `%`/`//`) vs `REAL` (`DOUBLE`)
       arithmetic, branch-level equality + Fourier-Motzkin parameter elimination &
       tight canonical witness computation, MDB path formatting, and canonical
       single-witness deduplication per `(start, end)` pair.
     - Unbounded `+`/`*` REMPs: `WITH RECURSIVE ... USING KEY (<finite_config>)` with
       `recurring.walk` anti-join for guaranteed finite-state cycle termination (never
       including unbounded path strings in the dedup key), simultaneous register updates,
       exact parameter equality/interval summary propagation, and canonical shortest
       witness path reconstruction.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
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
    Theory,
    analyze_parameters,
    decompose_linear_in_params,
)


class SqlPgqCompilationError(ValueError):
    """Raised when a REMP query cannot be compiled faithfully to SQL/PGQ."""


@dataclass(frozen=True)
class SqlPgqTranslation:
    """Structured SQL/PGQ (+ recursive host SQL) translation output."""
    setup_sql: str
    query: str
    params: dict[str, Any]
    columns: list[str]
    strategy: str
    equivalence_class: str
    caveats: tuple[str, ...] = ()
    numeric_contract: str = "exact_int"

    def to_agree_dict(self) -> dict[str, Any]:
        """Serialize to the `test/agree` generator JSON protocol."""
        return {
            "setup_sql": self.setup_sql,
            "query": self.query,
            "params": dict(self.params),
        }


# ---------------------------------------------------------------------------
# Generic Property Graph DDL & SQL/PGQ Materialization Helpers
# ---------------------------------------------------------------------------

def make_property_graph_ddl(
    *,
    graph_name: str = "remp_graph",
    nodes_table: str = "remp_nodes",
    edges_table: str = "remp_edges",
) -> str:
    """Return SQL/PGQ `CREATE PROPERTY GRAPH` DDL for the generic REMP tables."""
    return (
        f"CREATE PROPERTY GRAPH {graph_name}\n"
        f"VERTEX TABLES ({nodes_table})\n"
        f"EDGE TABLES (\n"
        f"    {edges_table}\n"
        f"    SOURCE KEY (src) REFERENCES {nodes_table} (id)\n"
        f"    DESTINATION KEY (dst) REFERENCES {nodes_table} (id)\n"
        f")"
    )


def make_setup_sql(
    *,
    graph_name: str = "remp_graph",
    nodes_table: str = "remp_nodes",
    edges_table: str = "remp_edges",
    pgq_nodes_view: str = "remp_pgq_nodes",
    pgq_edges_view: str = "remp_pgq_edges",
) -> str:
    """Emit SQL/PGQ `GRAPH_TABLE` materialization statements (never nested in WITH RECURSIVE)."""
    return (
        f"CREATE OR REPLACE TEMP TABLE {pgq_nodes_view} AS\n"
        f"SELECT id, qm_id, labels, props\n"
        f"FROM GRAPH_TABLE (\n"
        f"    {graph_name}\n"
        f"    MATCH (n:{nodes_table})\n"
        f"    COLUMNS (n.id AS id, n.qm_id AS qm_id, n.labels AS labels, n.props AS props)\n"
        f");\n"
        f"CREATE OR REPLACE TEMP TABLE {pgq_edges_view} AS\n"
        f"SELECT edge_id, src, dst, label, props\n"
        f"FROM GRAPH_TABLE (\n"
        f"    {graph_name}\n"
        f"    MATCH (s:{nodes_table})-[e:{edges_table}]->(t:{nodes_table})\n"
        f"    COLUMNS (e.id AS edge_id, s.id AS src, t.id AS dst, e.label AS label, e.props AS props)\n"
        f");"
    )


# ---------------------------------------------------------------------------
# SQL Literal & JSON Property Extraction Helpers
# ---------------------------------------------------------------------------

def _sql_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _json_path_literal(attr_name: str) -> str:
    escaped = attr_name.replace("\\", "\\\\").replace('"', '\\"')
    return _sql_str(f'$."{escaped}"')


def _num_type(theory: Theory) -> str:
    return "HUGEINT" if theory == "INT" else "DOUBLE"


def _num_zero(theory: Theory) -> str:
    return "CAST(0 AS HUGEINT)" if theory == "INT" else "CAST(0.0 AS DOUBLE)"


def _num_one(theory: Theory) -> str:
    return "CAST(1 AS HUGEINT)" if theory == "INT" else "CAST(1.0 AS DOUBLE)"


def _num_null(theory: Theory) -> str:
    return f"CAST(NULL AS {_num_type(theory)})"


def _attr_defined_sql(alias: str, attr_name: str) -> str:
    jp = _json_path_literal(attr_name)
    je = f"json_extract({alias}.props, {jp})"
    return f"({je} IS NOT NULL AND json_type({je}) <> 'NULL')"


def _attr_extract_sql(
    alias: str,
    attr_name: str,
    theory: Theory,
    expected_kind: Literal["num", "str", "bool"] = "num",
) -> str:
    jp = _json_path_literal(attr_name)
    je = f"json_extract({alias}.props, {jp})"
    jt = f"json_type({je})"
    if expected_kind == "str":
        return f"(CASE WHEN {jt} = 'VARCHAR' THEN json_extract_string({alias}.props, {jp}) ELSE NULL END)"
    if expected_kind == "bool":
        return f"(CASE WHEN {jt} = 'BOOLEAN' THEN CAST({je} AS BOOLEAN) ELSE NULL END)"
    if theory == "INT":
        return (
            f"(CASE "
            f"WHEN {jt} IN ('BIGINT', 'UBIGINT', 'HUGEINT') THEN CAST({je} AS HUGEINT) "
            f"WHEN {jt} = 'DOUBLE' THEN CAST(trunc(CAST({je} AS DOUBLE)) AS HUGEINT) "
            f"ELSE NULL END)"
        )
    return (
        f"(CASE "
        f"WHEN {jt} IN ('BIGINT', 'UBIGINT', 'HUGEINT', 'DOUBLE') THEN CAST({je} AS DOUBLE) "
        f"ELSE NULL END)"
    )


def _infer_cmp_kind(left: Expr, right: Expr) -> Literal["num", "str", "bool"]:
    if isinstance(left, StrLit) or isinstance(right, StrLit):
        return "str"
    if isinstance(left, BoolLit) or isinstance(right, BoolLit):
        return "bool"
    return "num"


def _py_mod_sql(l_sql: str, r_sql: str) -> str:
    """Python-consistent integer modulo (non-negative remainder for r > 0; NULL on r = 0)."""
    li = f"CAST({l_sql} AS HUGEINT)"
    ri = f"CAST({r_sql} AS HUGEINT)"
    return f"(CASE WHEN ({ri}) = 0 THEN NULL ELSE (((({li}) % ({ri})) + ({ri})) % ({ri})) END)"


def _py_floordiv_sql(l_sql: str, r_sql: str) -> str:
    """Python-consistent integer floor division (NULL on r = 0)."""
    li = f"CAST({l_sql} AS HUGEINT)"
    ri = f"CAST({r_sql} AS HUGEINT)"
    rem = f"(((({li}) % ({ri})) + ({ri})) % ({ri}))"
    return f"(CASE WHEN ({ri}) = 0 THEN NULL ELSE ((({li}) - {rem}) // ({ri})) END)"


def _py_ceildiv_sql(l_sql: str, r_sql: str) -> str:
    """Exact mathematical integer ceil(l / r) for positive integer r > 0 (NULL on r = 0)."""
    li = f"CAST({l_sql} AS HUGEINT)"
    ri = f"CAST({r_sql} AS HUGEINT)"
    rem = f"(((({li}) % ({ri})) + ({ri})) % ({ri}))"
    flr = f"((({li}) - {rem}) // ({ri}))"
    return f"(CASE WHEN ({ri}) = 0 THEN NULL WHEN {rem} = 0 THEN {flr} ELSE ({flr} + CAST(1 AS HUGEINT)) END)"


_HUGEINT_MIN = -(1 << 127)
_HUGEINT_MAX = (1 << 127) - 1


def _const_numeric_fraction(expr: Expr, *, int_truncate_floats: bool) -> Fraction | None:
    """Return exact Python Fraction for a pure constant numeric expression."""
    if isinstance(expr, IntLit):
        return Fraction(expr.value)
    if isinstance(expr, FloatLit):
        if not math.isfinite(expr.value):
            return None
        return Fraction(int(expr.value)) if int_truncate_floats else Fraction(repr(float(expr.value)))
    if isinstance(expr, UnaryOp) and expr.op in ("+", "-"):
        inner = _const_numeric_fraction(expr.operand, int_truncate_floats=int_truncate_floats)
        if inner is None:
            return None
        return -inner if expr.op == "-" else inner
    if isinstance(expr, BinOp) and expr.op in ("+", "-", "*", "/"):
        lf = _const_numeric_fraction(expr.left, int_truncate_floats=int_truncate_floats)
        rf = _const_numeric_fraction(expr.right, int_truncate_floats=int_truncate_floats)
        if lf is None or rf is None:
            return None
        if expr.op == "+":
            return lf + rf
        if expr.op == "-":
            return lf - rf
        if expr.op == "*":
            return lf * rf
        if expr.op == "/":
            if rf == 0:
                return None
            return Fraction(int(lf) // int(rf)) if int_truncate_floats else (lf / rf)
    return None


def _float_lit_to_sql(v: float) -> str:
    """Render a finite float literal as exact HUGEINT or DECIMAL(38, s) when representable, else DOUBLE.

    Uses `Decimal(repr(fv))` (matching `qe.py` / `oracle.py` `Fraction(repr(float(v)))`)
    and ONLY strips trailing zeros after a decimal point.
    """
    fv = float(v)
    if math.isfinite(fv):
        d = Decimal(repr(fv))
        s_str = format(d, "f")
        if "." in s_str:
            s_str = s_str.rstrip("0").rstrip(".")
        if "." not in s_str:
            iv = int(s_str)
            if _HUGEINT_MIN <= iv <= _HUGEINT_MAX:
                return f"CAST({iv} AS HUGEINT)"
        else:
            int_part, frac_part = s_str.lstrip("-").split(".", 1)
            frac_len = len(frac_part)
            int_digits = 0 if int_part == "0" else len(int_part)
            if frac_len <= 15 and (int_digits + frac_len) <= 38:
                return f"CAST('{s_str}' AS DECIMAL(38, {frac_len}))"
    return f"CAST({repr(fv)} AS DOUBLE)"


def _expr_to_sql(
    expr: Expr,
    theory: Theory,
    *,
    attr_fn: Callable[[str, Literal["num", "str", "bool"]], str],
    reg_fn: Callable[[str], str] | None = None,
    param_fn: Callable[[str], str] | None = None,
    expected_kind: Literal["num", "str", "bool"] = "num",
    native_mql: bool = False,
) -> str:
    """Compile a REMP expression AST into an exact DuckDB SQL expression."""
    if isinstance(expr, BoolLit):
        return "TRUE" if expr.value else "FALSE"
    if isinstance(expr, IntLit):
        return f"CAST({expr.value} AS HUGEINT)"
    if isinstance(expr, FloatLit):
        if not native_mql and theory == "INT":
            return f"CAST({int(expr.value)} AS HUGEINT)"
        return _float_lit_to_sql(expr.value)
    if isinstance(expr, StrLit):
        return _sql_str(expr.value)
    if isinstance(expr, AttrRef):
        return attr_fn(expr.name, expected_kind)
    if isinstance(expr, RegRef):
        if reg_fn is None:
            raise SqlPgqCompilationError(f"Unexpected unresolved register ??{expr.name}")
        return reg_fn(expr.name)
    if isinstance(expr, ParamRef):
        if param_fn is None:
            raise SqlPgqCompilationError(f"Unexpected unresolved parameter ?{expr.name}")
        return param_fn(expr.name)
    if isinstance(expr, UnaryOp):
        if expr.op == "not":
            inner = _expr_to_sql(
                expr.operand, theory, attr_fn=attr_fn, reg_fn=reg_fn, param_fn=param_fn,
                expected_kind="bool", native_mql=native_mql,
            )
            return f"(NOT ({inner}))"
        inner = _expr_to_sql(
            expr.operand, theory, attr_fn=attr_fn, reg_fn=reg_fn, param_fn=param_fn,
            expected_kind="num", native_mql=native_mql,
        )
        return f"({expr.op}({inner}))"
    if isinstance(expr, BinOp):
        l_sql = _expr_to_sql(
            expr.left, theory, attr_fn=attr_fn, reg_fn=reg_fn, param_fn=param_fn,
            expected_kind="num", native_mql=native_mql,
        )
        r_sql = _expr_to_sql(
            expr.right, theory, attr_fn=attr_fn, reg_fn=reg_fn, param_fn=param_fn,
            expected_kind="num", native_mql=native_mql,
        )
        if expr.op in ("+", "-"):
            if theory == "REAL":
                return f"(CAST({l_sql} AS DOUBLE) {expr.op} CAST({r_sql} AS DOUBLE))"
            return f"({l_sql} {expr.op} {r_sql})"
        if expr.op == "*":
            if theory == "REAL":
                return f"(CAST({l_sql} AS DOUBLE) * CAST({r_sql} AS DOUBLE))"
            return f"({l_sql} * {r_sql})"
        if expr.op == "/":
            if not native_mql and theory == "INT":
                return _py_floordiv_sql(l_sql, r_sql)
            return f"(CASE WHEN ({r_sql}) = 0.0 THEN NULL ELSE (CAST({l_sql} AS DOUBLE) / CAST({r_sql} AS DOUBLE)) END)"
        if expr.op == "%":
            return _py_mod_sql(l_sql, r_sql)
        raise SqlPgqCompilationError(f"Unsupported BinOp: {expr.op}")
    if isinstance(expr, IntFloorDiv):
        l_sql = _expr_to_sql(
            expr.num, theory, attr_fn=attr_fn, reg_fn=reg_fn, param_fn=param_fn,
            expected_kind="num", native_mql=native_mql,
        )
        r_sql = _expr_to_sql(
            expr.den, theory, attr_fn=attr_fn, reg_fn=reg_fn, param_fn=param_fn,
            expected_kind="num", native_mql=native_mql,
        )
        return _py_floordiv_sql(l_sql, r_sql)
    if isinstance(expr, IntCeilDiv):
        l_sql = _expr_to_sql(
            expr.num, theory, attr_fn=attr_fn, reg_fn=reg_fn, param_fn=param_fn,
            expected_kind="num", native_mql=native_mql,
        )
        r_sql = _expr_to_sql(
            expr.den, theory, attr_fn=attr_fn, reg_fn=reg_fn, param_fn=param_fn,
            expected_kind="num", native_mql=native_mql,
        )
        return _py_ceildiv_sql(l_sql, r_sql)
    if isinstance(expr, Cmp):
        int_trunc = (not native_mql) and (theory == "INT")
        lf = _const_numeric_fraction(expr.left, int_truncate_floats=int_trunc)
        rf = _const_numeric_fraction(expr.right, int_truncate_floats=int_trunc)
        if lf is not None and rf is not None:
            cmp_res = {
                "==": lf == rf,
                "!=": lf != rf,
                "<": lf < rf,
                "<=": lf <= rf,
                ">": lf > rf,
                ">=": lf >= rf,
            }[expr.op]
            return "TRUE" if cmp_res else "FALSE"
        kind = _infer_cmp_kind(expr.left, expr.right)
        l_sql = _expr_to_sql(
            expr.left, theory, attr_fn=attr_fn, reg_fn=reg_fn, param_fn=param_fn,
            expected_kind=kind, native_mql=native_mql,
        )
        r_sql = _expr_to_sql(
            expr.right, theory, attr_fn=attr_fn, reg_fn=reg_fn, param_fn=param_fn,
            expected_kind=kind, native_mql=native_mql,
        )
        sql_op = {"==": "=", "!=": "<>", "<": "<", "<=": "<=", ">": ">", ">=": ">="}[expr.op]
        return f"({l_sql} {sql_op} {r_sql})"
    if isinstance(expr, LogicOp):
        if not expr.operands:
            return "TRUE" if expr.op == "and" else "FALSE"
        joiner = " AND " if expr.op == "and" else " OR "
        parts = [
            _expr_to_sql(
                op, theory, attr_fn=attr_fn, reg_fn=reg_fn, param_fn=param_fn,
                expected_kind="bool", native_mql=native_mql,
            )
            for op in expr.operands
        ]
        return "(" + joiner.join(parts) + ")"
    raise SqlPgqCompilationError(f"Unsupported Expr node: {type(expr).__name__}")


def _scope_attr_name(alias: str, attr: str) -> str:
    return f"{alias}\0{attr}"


def _unscope_attr_name(scoped: str) -> tuple[str, str]:
    alias, attr = scoped.split("\0", 1)
    return alias, attr


def _scope_expr(expr: Expr, alias: str) -> Expr:
    """Tag every `AttrRef(a)` with its concrete SQL table alias `alias\\0a`."""
    if isinstance(expr, AttrRef):
        return AttrRef(_scope_attr_name(alias, expr.name))
    if isinstance(expr, UnaryOp):
        return UnaryOp(expr.op, _scope_expr(expr.operand, alias))
    if isinstance(expr, BinOp):
        return BinOp(expr.op, _scope_expr(expr.left, alias), _scope_expr(expr.right, alias))
    if isinstance(expr, IntCeilDiv):
        return IntCeilDiv(_scope_expr(expr.num, alias), _scope_expr(expr.den, alias))
    if isinstance(expr, IntFloorDiv):
        return IntFloorDiv(_scope_expr(expr.num, alias), _scope_expr(expr.den, alias))
    if isinstance(expr, Cmp):
        return Cmp(expr.op, _scope_expr(expr.left, alias), _scope_expr(expr.right, alias))
    if isinstance(expr, LogicOp):
        return LogicOp(expr.op, tuple(_scope_expr(o, alias) for o in expr.operands))
    return expr


def _normalize_negations(expr: Expr) -> Expr:
    """Push `not` through `and`/`or`/`Cmp` to expose linear parameter comparisons."""
    if isinstance(expr, UnaryOp) and expr.op == "not":
        inner = _normalize_negations(expr.operand)
        if isinstance(inner, BoolLit):
            return BoolLit(not inner.value)
        if isinstance(inner, UnaryOp) and inner.op == "not":
            return inner.operand
        if isinstance(inner, Cmp):
            flip = {"==": "!=", "!=": "==", "<": ">=", "<=": ">", ">": "<=", ">=": "<"}
            return Cmp(flip[inner.op], inner.left, inner.right)  # type: ignore[arg-type]
        if isinstance(inner, LogicOp):
            inv_op: Literal["and", "or"] = "or" if inner.op == "and" else "and"
            return LogicOp(inv_op, tuple(_normalize_negations(UnaryOp("not", o)) for o in inner.operands))
        return UnaryOp("not", inner)
    if isinstance(expr, LogicOp):
        return LogicOp(expr.op, tuple(_normalize_negations(o) for o in expr.operands))
    return expr


def _expand_param_dnf(exprs: Sequence[Expr], *, max_clauses: int = 64) -> list[list[Expr]]:
    """Expand disjunctions that reference parameters into DNF conjunction lists.

    Disjunctions free of parameters remain intact as SQL `OR` predicates.
    """
    clauses: list[list[Expr]] = [[]]
    for raw in exprs:
        norm = _normalize_negations(raw)
        for c in conjuncts(norm):
            if isinstance(c, BoolLit):
                if not c.value:
                    return []
                continue
            if isinstance(c, LogicOp) and c.op == "or" and collect_params(c):
                sub_dnf: list[list[Expr]] = []
                for br in c.operands:
                    sub_dnf.extend(_expand_param_dnf([br], max_clauses=max_clauses))
                new_clauses: list[list[Expr]] = []
                for existing in clauses:
                    for br_list in sub_dnf:
                        new_clauses.append(existing + br_list)
                        if len(new_clauses) > max_clauses:
                            raise SqlPgqCompilationError(
                                f"Disjunctive parameter guard DNF exceeded {max_clauses} clauses"
                            )
                clauses = new_clauses
            else:
                for cl in clauses:
                    cl.append(c)
    return clauses


# ---------------------------------------------------------------------------
# Linear Coefficient & Exact Bound Arithmetic Helpers
# ---------------------------------------------------------------------------

def _scale_sql_expr(expr_sql: str, factor: Fraction, theory: Theory) -> str:
    if factor == 1:
        return expr_sql
    if factor == 0:
        return _num_zero(theory)
    if factor == -1:
        return f"(-({expr_sql}))"
    if theory == "REAL":
        if factor.denominator == 1:
            return f"(CAST({float(factor.numerator)!r} AS DOUBLE) * ({expr_sql}))"
        return f"((CAST({float(factor.numerator)!r} AS DOUBLE) * ({expr_sql})) / CAST({float(factor.denominator)!r} AS DOUBLE))"
    # INT (exact rational numerator/denominator only used when dividing by coeff)
    if factor.denominator == 1:
        return f"(CAST({factor.numerator} AS HUGEINT) * ({expr_sql}))"
    return f"((CAST({factor.numerator} AS DOUBLE) * CAST({expr_sql} AS DOUBLE)) / CAST({factor.denominator} AS DOUBLE))"


def _int_bound_from_linear(rest_sql: str, coeff: Fraction, *, is_lower: bool, strict: bool) -> str:
    """Compute exact integer bound for `p >= (-rest)/coeff` (or `>`, `<=`, `<`).

    Given `coeff * p + rest >= 0` (or `>`, `<=`, `<`) with `coeff > 0`,
    `rhs = (-rest) / coeff`. For exact integer `p`:
      - `p >= num / den`: `ceil(num / den)` = `(num - ((num % den + den) % den)) // den + (1 if rem != 0 else 0)`
      - `p >  num / den`: `floor(num / den) + 1`
      - `p <= num / den`: `floor(num / den)`
      - `p <  num / den`: `ceil(num / den) - 1`
    """
    # Normalize `rhs = num_sql / den` with integer `den > 0`.
    # `coeff = c_num / c_den` (`c_num > 0, c_den > 0`).
    # `-rest / coeff = (-c_den * rest) / c_num`.
    c_num = abs(coeff.numerator)
    c_den = coeff.denominator
    sign = -1 if coeff > 0 else 1
    if sign == -1:
        num_sql = f"(-({rest_sql}))" if c_den == 1 else f"(CAST({-c_den} AS HUGEINT) * ({rest_sql}))"
    else:
        num_sql = rest_sql if c_den == 1 else f"(CAST({c_den} AS HUGEINT) * ({rest_sql}))"

    if c_num == 1:
        if is_lower:
            return f"(({num_sql}) + CAST(1 AS HUGEINT))" if strict else num_sql
        return f"(({num_sql}) - CAST(1 AS HUGEINT))" if strict else num_sql

    den_sql = f"CAST({c_num} AS HUGEINT)"
    rem_sql = f"(((({num_sql}) % {den_sql}) + {den_sql}) % {den_sql})"
    flr_sql = f"((({num_sql}) - {rem_sql}) // {den_sql})"
    ceil_sql = f"(CASE WHEN {rem_sql} = 0 THEN {flr_sql} ELSE ({flr_sql} + CAST(1 AS HUGEINT)) END)"
    if is_lower:
        return f"({flr_sql} + CAST(1 AS HUGEINT))" if strict else ceil_sql
    return f"({ceil_sql} - CAST(1 AS HUGEINT))" if strict else flr_sql


def _real_bound_from_linear(rest_sql: str, coeff: Fraction) -> str:
    """Compute exact DOUBLE bound `-rest / coeff`."""
    inv = Fraction(-1) / coeff
    return _scale_sql_expr(rest_sql, inv, "REAL")


def _int_eq_divisibility_and_val(rest_sql: str, coeff: Fraction) -> tuple[str | None, str]:
    """For `coeff * p + rest == 0` under INT, return `(divisibility_guard, p_sql)`."""
    c_num = abs(coeff.numerator)
    c_den = coeff.denominator
    sign = -1 if coeff > 0 else 1
    if sign == -1:
        num_sql = f"(-({rest_sql}))" if c_den == 1 else f"(CAST({-c_den} AS HUGEINT) * ({rest_sql}))"
    else:
        num_sql = rest_sql if c_den == 1 else f"(CAST({c_den} AS HUGEINT) * ({rest_sql}))"
    if c_num == 1:
        return None, num_sql
    den_sql = f"CAST({c_num} AS HUGEINT)"
    div_guard = f"((({num_sql}) % {den_sql}) = 0)"
    val_sql = f"(({num_sql}) // {den_sql})"
    return div_guard, val_sql


def _sql_greatest(exprs: Sequence[str]) -> str:
    if len(exprs) == 1:
        return exprs[0]
    return "GREATEST(" + ", ".join(exprs) + ")"


def _sql_least(exprs: Sequence[str]) -> str:
    if len(exprs) == 1:
        return exprs[0]
    return "LEAST(" + ", ".join(exprs) + ")"


def _real_tight_lower(bounds: Sequence[tuple[str, bool]]) -> tuple[str, str]:
    """Return `(lo_val_sql, lo_strict_sql)` for the tightest REAL lower bound."""
    assert bounds
    cur_v, cur_s = bounds[0][0], ("TRUE" if bounds[0][1] else "FALSE")
    for bv, bs in bounds[1:]:
        bs_sql = "TRUE" if bs else "FALSE"
        next_v = f"(CASE WHEN ({bv}) > ({cur_v}) THEN CAST({bv} AS DOUBLE) ELSE CAST({cur_v} AS DOUBLE) END)"
        next_s = (
            f"(CASE WHEN ({bv}) > ({cur_v}) THEN {bs_sql} "
            f"WHEN ({bv}) = ({cur_v}) THEN (({cur_s}) OR {bs_sql}) "
            f"ELSE ({cur_s}) END)"
        )
        cur_v, cur_s = next_v, next_s
    return cur_v, cur_s


def _real_tight_upper(bounds: Sequence[tuple[str, bool]]) -> tuple[str, str]:
    """Return `(hi_val_sql, hi_strict_sql)` for the tightest REAL upper bound."""
    assert bounds
    cur_v, cur_s = bounds[0][0], ("TRUE" if bounds[0][1] else "FALSE")
    for bv, bs in bounds[1:]:
        bs_sql = "TRUE" if bs else "FALSE"
        next_v = f"(CASE WHEN ({bv}) < ({cur_v}) THEN CAST({bv} AS DOUBLE) ELSE CAST({cur_v} AS DOUBLE) END)"
        next_s = (
            f"(CASE WHEN ({bv}) < ({cur_v}) THEN {bs_sql} "
            f"WHEN ({bv}) = ({cur_v}) THEN (({cur_s}) OR {bs_sql}) "
            f"ELSE ({cur_s}) END)"
        )
        cur_v, cur_s = next_v, next_s
    return cur_v, cur_s


# ---------------------------------------------------------------------------
# Star-Free Branch Parameter Elimination & Witness Generation
# ---------------------------------------------------------------------------

def _eliminate_branch_params(
    constraints: list[Expr],
    all_params: list[str],
    theory: Theory,
    attr_fn: Callable[[str, Literal["num", "str", "bool"]], str],
) -> tuple[list[str], dict[str, str]] | None:
    """Eliminate all existential parameters on one star-free branch.

    Returns `(sql_where_guards, param_witness_sql_map)` or `None` if statically unsatisfiable.
    """
    where_guards: list[str] = []
    param_sql: dict[str, str] = {}
    remaining: list[Expr] = []

    # Separate ground constraints first
    for c in constraints:
        if isinstance(c, BoolLit):
            if not c.value:
                return None
            continue
        if not collect_params(c):
            where_guards.append(_expr_to_sql(c, theory, attr_fn=attr_fn))
        else:
            remaining.append(c)

    # Phase 1: Iterative equality elimination (`c * ?p + rest == 0`)
    # Keep equality expressions in AST form where possible so substitution works symbolically,
    # and in SQL form when resolved.
    eq_ast: dict[str, Expr] = {}
    changed = True
    while changed:
        changed = False
        next_rem: list[Expr] = []
        for c in remaining:
            c_sub = substitute_expr(c, params=eq_ast) if eq_ast else c
            ps = collect_params(c_sub)
            if not ps:
                if isinstance(c_sub, BoolLit):
                    if not c_sub.value:
                        return None
                    continue
                where_guards.append(_expr_to_sql(c_sub, theory, attr_fn=attr_fn))
                continue
            if len(ps) == 1 and isinstance(c_sub, Cmp) and c_sub.op == "==":
                p = next(iter(ps))
                dec = decompose_linear_in_params(BinOp("-", c_sub.left, c_sub.right))
                if dec is not None and p in dec[0] and dec[0][p] != 0:
                    coeff = dec[0][p]
                    rest_expr = dec[1]
                    rest_sql = _expr_to_sql(rest_expr, theory, attr_fn=attr_fn)
                    if theory == "INT":
                        div_g, val_sql = _int_eq_divisibility_and_val(rest_sql, coeff)
                        if div_g is not None:
                            where_guards.append(div_g)
                        param_sql[p] = val_sql
                    else:
                        param_sql[p] = _real_bound_from_linear(rest_sql, coeff)
                    # Store symbolic AST for downstream substitution
                    inv = Fraction(-1) / coeff
                    if inv == 1:
                        eq_ast[p] = rest_expr
                    elif inv == -1:
                        eq_ast[p] = UnaryOp("-", rest_expr)
                    elif inv.denominator == 1:
                        eq_ast[p] = BinOp("*", IntLit(inv.numerator), rest_expr)
                    else:
                        eq_ast[p] = BinOp("/", BinOp("*", IntLit(inv.numerator), rest_expr), IntLit(inv.denominator))
                    changed = True
                    continue
            next_rem.append(c_sub)
        remaining = next_rem

    # Check if any unresolved constraints became ground via `param_sql`
    unassigned = [p for p in all_params if p not in param_sql]
    if not unassigned:
        for c in remaining:
            where_guards.append(
                _expr_to_sql(c, theory, attr_fn=attr_fn, param_fn=lambda name: param_sql[name])
            )
        return where_guards, param_sql

    # Phase 2: Fourier-Motzkin linear elimination over `unassigned`
    # Represent each linear inequality as `(coeffs: dict[str, Fraction], rest_sql: str, strict: bool)`
    # meaning `sum(coeffs[p] * p) + rest_sql <= 0` (or `< 0` if strict).
    linear_ineqs: list[tuple[dict[str, Fraction], str, bool]] = []
    neq_map: dict[str, list[str]] = {p: [] for p in unassigned}
    residual_extra: list[Expr] = []

    for c in remaining:
        if isinstance(c, Cmp):
            dec = decompose_linear_in_params(BinOp("-", c.left, c.right))
            if dec is not None:
                coeffs, rest_expr = dec
                # Substitute any equality-resolved params still inside `coeffs` (should be none)
                active = {k: v for k, v in coeffs.items() if k in unassigned and v != 0}
                rest_sql = _expr_to_sql(
                    rest_expr, theory, attr_fn=attr_fn, param_fn=lambda name: param_sql[name]
                )
                if not active:
                    where_guards.append(
                        _expr_to_sql(c, theory, attr_fn=attr_fn, param_fn=lambda name: param_sql[name])
                    )
                    continue
                if c.op == "<=":
                    linear_ineqs.append((active, rest_sql, False))
                    continue
                if c.op == "<":
                    linear_ineqs.append((active, rest_sql, True))
                    continue
                if c.op == ">=":
                    linear_ineqs.append(({k: -v for k, v in active.items()}, f"(-({rest_sql}))", False))
                    continue
                if c.op == ">":
                    linear_ineqs.append(({k: -v for k, v in active.items()}, f"(-({rest_sql}))", True))
                    continue
                if c.op == "==":
                    linear_ineqs.append((active, rest_sql, False))
                    linear_ineqs.append(({k: -v for k, v in active.items()}, f"(-({rest_sql}))", False))
                    continue
                if c.op == "!=" and len(active) == 1:
                    p = next(iter(active))
                    coeff = active[p]
                    if theory == "INT":
                        _, val_sql = _int_eq_divisibility_and_val(rest_sql, coeff)
                        neq_map[p].append(val_sql)
                    else:
                        neq_map[p].append(_real_bound_from_linear(rest_sql, coeff))
                    continue
        residual_extra.append(c)

    if residual_extra:
        raise SqlPgqCompilationError(
            "Uneliminated nonlinear/modulo constraint on non-equality parameter(s): "
            + ", ".join(repr(x) for x in residual_extra)
        )

    # Eliminate variables from right to left, saving per-variable inequalities for back-substitution
    layers: list[tuple[str, list[tuple[dict[str, Fraction], str, bool]]]] = []
    cur_ineqs = list(linear_ineqs)

    for var in reversed(unassigned):
        pos: list[tuple[dict[str, Fraction], str, bool]] = []  # var <= ub
        neg: list[tuple[dict[str, Fraction], str, bool]] = []  # var >= lb
        zero: list[tuple[dict[str, Fraction], str, bool]] = []
        for coeffs, r_sql, strict in cur_ineqs:
            c = coeffs.get(var, Fraction(0))
            if c > 0:
                pos.append((coeffs, r_sql, strict))
            elif c < 0:
                neg.append((coeffs, r_sql, strict))
            else:
                zero.append((coeffs, r_sql, strict))
        layers.append((var, pos + neg))

        # Combine every lower bound (neg) with every upper bound (pos)
        next_ineqs = list(zero)
        for lc, lr, ls in neg:
            for uc, ur, us in pos:
                # lc[var] < 0, uc[var] > 0
                # (-lc[var]) * (uc) + uc[var] * (lc) <= 0
                m_u = -lc[var]
                m_l = uc[var]
                comb: dict[str, Fraction] = {}
                for k in set(lc) | set(uc):
                    if k == var:
                        continue
                    nv = m_l * lc.get(k, Fraction(0)) + m_u * uc.get(k, Fraction(0))
                    if nv != 0:
                        comb[k] = nv
                comb_rest = f"({_scale_sql_expr(lr, m_l, theory)} + {_scale_sql_expr(ur, m_u, theory)})"
                comb_strict = ls or us
                if theory == "INT" and comb_strict:
                    # For integer-valued combinations with unit coefficients, strict `< 0` means `<= -1`
                    # If any coeff is fractional, scale by LCM of denominators; here simple check:
                    if all(v.denominator == 1 for v in comb.values()) and m_l.denominator == 1 and m_u.denominator == 1:
                        comb_rest = f"({comb_rest} + CAST(1 AS HUGEINT))"
                        comb_strict = False
                next_ineqs.append((comb, comb_rest, comb_strict))
        cur_ineqs = next_ineqs

    # Remaining 0-variable inequalities become direct SQL WHERE guards
    for coeffs, r_sql, strict in cur_ineqs:
        assert not coeffs
        op = "<" if strict else "<="
        where_guards.append(f"(({r_sql}) {op} {_num_zero(theory)})")

    # Back-substitute witnesses in forward order (`unassigned[0] .. unassigned[-1]`)
    for var, var_ineqs in reversed(layers):
        lbs: list[tuple[str, bool]] = []
        ubs: list[tuple[str, bool]] = []
        for coeffs, r_sql, strict in var_ineqs:
            c = coeffs[var]
            # Move already-resolved variables into `rest_total`
            parts = [r_sql]
            for other, oc in coeffs.items():
                if other == var:
                    continue
                parts.append(_scale_sql_expr(param_sql[other], oc, theory))
            rest_total = "(" + " + ".join(parts) + ")" if len(parts) > 1 else parts[0]
            if c < 0:
                # `c * var + rest_total <= 0` with `c < 0` => `var >= (-rest_total) / c`
                if theory == "INT":
                    lbs.append((_int_bound_from_linear(rest_total, c, is_lower=True, strict=strict), False))
                else:
                    lbs.append((_real_bound_from_linear(rest_total, c), strict))
            else:
                # `c * var + rest_total <= 0` with `c > 0` => `var <= (-rest_total) / c`
                if theory == "INT":
                    ubs.append((_int_bound_from_linear(rest_total, c, is_lower=False, strict=strict), False))
                else:
                    ubs.append((_real_bound_from_linear(rest_total, c), strict))

        # Exact 1D feasibility guard (important especially for INT ceil/floor rounding!)
        forbs = neq_map[var]
        k_neq = len(forbs)
        if theory == "INT":
            lo_sql = _sql_greatest([b for b, _ in lbs]) if lbs else None
            hi_sql = _sql_least([b for b, _ in ubs]) if ubs else None
            if lo_sql is not None and hi_sql is not None:
                where_guards.append(f"(({lo_sql}) <= ({hi_sql}))")
            if k_neq == 0:
                if lo_sql is not None:
                    w_sql = lo_sql
                elif hi_sql is not None:
                    w_sql = hi_sql
                else:
                    w_sql = _num_zero("INT")
            else:
                # Joint Pigeonhole candidate selection over ALL `!=` constraints simultaneously:
                # test k_neq + 1 consecutive integer candidates and pick the first satisfying
                # both the interval bounds and EVERY `cand <> forb`.
                when_clauses: list[str] = []
                for j in range(k_neq + 1):
                    if lo_sql is not None:
                        cand = lo_sql if j == 0 else f"(({lo_sql}) + CAST({j} AS HUGEINT))"
                    elif hi_sql is not None:
                        cand = hi_sql if j == 0 else f"(({hi_sql}) - CAST({j} AS HUGEINT))"
                    else:
                        cand = f"CAST({j} AS HUGEINT)"
                    conds = [f"(({cand}) <> ({forb}))" for forb in forbs]
                    if lo_sql is not None and hi_sql is not None:
                        conds.append(f"(({cand}) <= ({hi_sql}))")
                    when_clauses.append(f"WHEN {' AND '.join(conds)} THEN {cand}")
                w_sql = f"(CASE {' '.join(when_clauses)} ELSE CAST(NULL AS HUGEINT) END)"
                where_guards.append(f"(({w_sql}) IS NOT NULL)")
            param_sql[var] = w_sql
        else:
            if lbs and ubs:
                lo_v, lo_s = _real_tight_lower(lbs)
                hi_v, hi_s = _real_tight_upper(ubs)
                where_guards.append(
                    f"((({lo_v}) < ({hi_v})) OR ((({lo_v}) = ({hi_v})) AND (NOT ({lo_s})) AND (NOT ({hi_s}))))"
                )
                if k_neq == 0:
                    mid = f"((CAST({lo_v} AS DOUBLE) / 2.0) + (CAST({hi_v} AS DOUBLE) / 2.0))"
                    nxt = f"nextafter(CAST({lo_v} AS DOUBLE), CAST({hi_v} AS DOUBLE))"
                    w_sql = (
                        f"(CASE WHEN NOT ({lo_s}) THEN ({lo_v}) "
                        f"WHEN NOT ({hi_s}) THEN ({hi_v}) "
                        f"WHEN ({mid}) > ({lo_v}) AND ({mid}) < ({hi_v}) THEN {mid} "
                        f"ELSE {nxt} END)"
                    )
                else:
                    when_clauses = []
                    lo_conds = [f"(NOT ({lo_s}))"] + [f"(({lo_v}) <> ({forb}))" for forb in forbs]
                    when_clauses.append(f"WHEN {' AND '.join(lo_conds)} THEN ({lo_v})")
                    hi_conds = [f"(NOT ({hi_s}))"] + [f"(({hi_v}) <> ({forb}))" for forb in forbs]
                    when_clauses.append(f"WHEN {' AND '.join(hi_conds)} THEN ({hi_v})")
                    for j in range(1, k_neq + 2):
                        w_hi = float(j) / float(k_neq + 2)
                        w_lo = 1.0 - w_hi
                        cand = f"((CAST({lo_v} AS DOUBLE) * {w_lo!r}) + (CAST({hi_v} AS DOUBLE) * {w_hi!r}))"
                        c_conds = [
                            f"(({cand}) > ({lo_v}))",
                            f"(({cand}) < ({hi_v}))",
                        ] + [f"(({cand}) <> ({forb}))" for forb in forbs]
                        when_clauses.append(f"WHEN {' AND '.join(c_conds)} THEN {cand}")
                    # ULP-complete fallback: first (k_neq + 1) distinct representable DOUBLEs > lo_v
                    # via iterated nextafter(·, hi_v), guaranteeing a witness iff any DOUBLE exists in (lo, hi) \ forbs.
                    ulp_cand = f"CAST({lo_v} AS DOUBLE)"
                    for _ in range(1, k_neq + 2):
                        ulp_cand = f"nextafter({ulp_cand}, CAST({hi_v} AS DOUBLE))"
                        u_conds = [
                            f"(({ulp_cand}) > ({lo_v}))",
                            f"(({ulp_cand}) < ({hi_v}))",
                        ] + [f"(({ulp_cand}) <> ({forb}))" for forb in forbs]
                        when_clauses.append(f"WHEN {' AND '.join(u_conds)} THEN {ulp_cand}")
                    w_sql = f"(CASE {' '.join(when_clauses)} ELSE CAST(NULL AS DOUBLE) END)"
                    where_guards.append(f"(({w_sql}) IS NOT NULL)")
                where_guards.append(f"((NOT ({lo_s})) OR (({w_sql}) > ({lo_v})))")
                where_guards.append(f"((NOT ({hi_s})) OR (({w_sql}) < ({hi_v})))")
            elif lbs:
                lo_v, lo_s = _real_tight_lower(lbs)
                step = f"GREATEST(1.0, ABS({lo_v}) * 1e-12)"
                base = f"(CASE WHEN ({lo_s}) THEN (({lo_v}) + ({step})) ELSE ({lo_v}) END)"
                if k_neq == 0:
                    w_sql = base
                else:
                    when_clauses = []
                    for j in range(k_neq + 1):
                        cand = base if j == 0 else f"(({base}) + ({float(j)!r} * ({step})))"
                        c_conds = [f"(({cand}) <> ({forb}))" for forb in forbs]
                        when_clauses.append(f"WHEN {' AND '.join(c_conds)} THEN {cand}")
                    w_sql = f"(CASE {' '.join(when_clauses)} ELSE CAST(NULL AS DOUBLE) END)"
                    where_guards.append(f"(({w_sql}) IS NOT NULL)")
                where_guards.append(f"((NOT ({lo_s})) OR (({w_sql}) > ({lo_v})))")
            elif ubs:
                hi_v, hi_s = _real_tight_upper(ubs)
                step = f"GREATEST(1.0, ABS({hi_v}) * 1e-12)"
                base = f"(CASE WHEN ({hi_s}) THEN (({hi_v}) - ({step})) ELSE ({hi_v}) END)"
                if k_neq == 0:
                    w_sql = base
                else:
                    when_clauses = []
                    for j in range(k_neq + 1):
                        cand = base if j == 0 else f"(({base}) - ({float(j)!r} * ({step})))"
                        c_conds = [f"(({cand}) <> ({forb}))" for forb in forbs]
                        when_clauses.append(f"WHEN {' AND '.join(c_conds)} THEN {cand}")
                    w_sql = f"(CASE {' '.join(when_clauses)} ELSE CAST(NULL AS DOUBLE) END)"
                    where_guards.append(f"(({w_sql}) IS NOT NULL)")
                where_guards.append(f"((NOT ({hi_s})) OR (({w_sql}) < ({hi_v})))")
            else:
                if k_neq == 0:
                    w_sql = _num_zero("REAL")
                else:
                    when_clauses = []
                    for j in range(k_neq + 1):
                        cand = f"CAST({float(j)!r} AS DOUBLE)"
                        c_conds = [f"(({cand}) <> ({forb}))" for forb in forbs]
                        when_clauses.append(f"WHEN {' AND '.join(c_conds)} THEN {cand}")
                    w_sql = f"(CASE {' '.join(when_clauses)} ELSE CAST(NULL AS DOUBLE) END)"
                    where_guards.append(f"(({w_sql}) IS NOT NULL)")
            param_sql[var] = w_sql

    return where_guards, param_sql


# ---------------------------------------------------------------------------
# Star-Free Compiler (`automaton.is_star_free == True`)
# ---------------------------------------------------------------------------

def _compile_star_free(
    query: RempQuery,
    automaton: Automaton,
    *,
    pgq_nodes_view: str,
    pgq_edges_view: str,
    rhs_missing_fails: bool,
) -> tuple[str, tuple[str, ...]]:
    theory = query.theory
    all_params = sorted(automaton.parameters)
    branches = unroll_star_free_branches(automaton)
    branch_selects: list[str] = []

    def _scoped_attr(scoped_name: str, kind: Literal["num", "str", "bool"]) -> str:
        alias, attr = _unscope_attr_name(scoped_name)
        return _attr_extract_sql(alias, attr, theory, kind)

    clause_idx = 0
    for b in branches:
        k = b.num_hops
        # Build FROM / JOIN clause
        from_parts = [f"{pgq_nodes_view} AS v0"]
        for i, step in enumerate(b.steps, 1):
            e_alias = f"e{i}"
            v_alias = f"v{i}"
            if step.edge.direction == "out":
                from_parts.append(f"JOIN {pgq_edges_view} AS {e_alias} ON {e_alias}.src = v{i-1}.id")
                from_parts.append(f"JOIN {pgq_nodes_view} AS {v_alias} ON {v_alias}.id = {e_alias}.dst")
            else:
                from_parts.append(f"JOIN {pgq_edges_view} AS {e_alias} ON {e_alias}.dst = v{i-1}.id")
                from_parts.append(f"JOIN {pgq_nodes_view} AS {v_alias} ON {v_alias}.id = {e_alias}.src")

        base_where: list[str] = []
        # Endpoint filters
        if query.start.kind == "const":
            base_where.append(f"v0.qm_id = {_sql_str(query.start.name)}")
        if query.end.kind == "const":
            base_where.append(f"v{k}.qm_id = {_sql_str(query.end.name)}")
        if query.is_same_var_endpoints:
            base_where.append(f"v{k}.id = v0.id")

        # Label filters
        if b.start_node.label:
            base_where.append(f"strpos(v0.labels, {_sql_str('|' + b.start_node.label + '|')}) > 0")
        for i, step in enumerate(b.steps, 1):
            if step.edge.label:
                base_where.append(f"e{i}.label = {_sql_str(step.edge.label)}")
            if step.node.label:
                base_where.append(f"strpos(v{i}.labels, {_sql_str('|' + step.node.label + '|')}) > 0")

        # Walk transitions in exact execution order: v0, e1, v1, ..., ek, vk
        # Track symbolic register provenance and strict pre-simplification definedness.
        reg_env: dict[str, Expr | None] = {}
        branch_constraints: list[Expr] = []
        dead_branch = False

        seq_items: list[tuple[str, NodeTransition | EdgeTransition]] = [("v0", b.start_node)]
        for i, step in enumerate(b.steps, 1):
            seq_items.append((f"e{i}", step.edge))
            seq_items.append((f"v{i}", step.node))

        for alias, trans in seq_items:
            # Strict definedness on required properties BEFORE any simplification
            if rhs_missing_fails:
                for attr in sorted(trans.required_properties):
                    base_where.append(_attr_defined_sql(alias, attr))
            else:
                # Only guard-referenced attrs must be defined immediately
                for attr in sorted(collect_attrs(trans.guard)):
                    base_where.append(_attr_defined_sql(alias, attr))

            # Simultaneous register updates from pre-update snapshot
            new_regs: dict[str, Expr | None] = {}
            for upd in trans.updates:
                rhs_regs = collect_regs(upd.expr)
                if any(reg_env.get(r) is None for r in rhs_regs):
                    if rhs_missing_fails:
                        dead_branch = True
                        break
                    new_regs[upd.reg] = None
                else:
                    if rhs_missing_fails:
                        for attr in sorted(collect_attrs(upd.expr)):
                            base_where.append(_attr_defined_sql(alias, attr))
                    defined_map = {r: reg_env[r] for r in rhs_regs if reg_env.get(r) is not None}
                    new_regs[upd.reg] = substitute_expr(_scope_expr(upd.expr, alias), regs=defined_map)  # type: ignore[arg-type]
            if dead_branch:
                break
            reg_env.update(new_regs)

            # Post-update guard evaluation
            g_regs = collect_regs(trans.guard)
            if any(reg_env.get(r) is None for r in g_regs):
                dead_branch = True
                break
            defined_map = {r: reg_env[r] for r in g_regs if reg_env.get(r) is not None}
            inst_guard = substitute_expr(_scope_expr(trans.guard, alias), regs=defined_map)  # type: ignore[arg-type]
            branch_constraints.append(inst_guard)

        if dead_branch:
            continue

        # Path string expression in MDB observable format: `[(P1)-[:friend]->(P4)]`
        path_parts = ["'['", "'('", "v0.qm_id", "')'"]
        for i, step in enumerate(b.steps, 1):
            if step.edge.direction == "out":
                path_parts.append(_sql_str(f"-[:{step.edge.label}]->("))
            else:
                path_parts.append(_sql_str(f"<-[:{step.edge.label}]-("))
            path_parts.append(f"v{i}.qm_id")
            path_parts.append("')'")
        path_parts.append("']'")
        path_expr_sql = " || ".join(path_parts)

        # Expand parameter disjunctions (if any) into DNF sub-branches
        dnf_clauses = _expand_param_dnf(branch_constraints)
        for clause in dnf_clauses:
            elim = _eliminate_branch_params(clause, all_params, theory, _scoped_attr)
            if elim is None:
                continue
            extra_where, param_sql = elim
            full_where = base_where + extra_where
            where_sql = "\n      AND ".join(full_where) if full_where else "TRUE"

            proj_cols = [
                "v0.id AS start_id",
                f"v{k}.id AS end_id",
                "v0.qm_id AS start_qm_id",
                f"v{k}.qm_id AS end_qm_id",
                f"{k}::INTEGER AS hops",
                f"{clause_idx}::INTEGER AS branch_idx",
                f"({path_expr_sql}) AS path_str",
            ]
            for p in all_params:
                proj_cols.append(f"CAST({param_sql[p]} AS {_num_type(theory)}) AS param_{p}")

            select_sql = (
                "    SELECT\n        "
                + ",\n        ".join(proj_cols)
                + "\n    FROM "
                + "\n    ".join(from_parts)
                + "\n    WHERE "
                + where_sql
            )
            branch_selects.append(select_sql)
            clause_idx += 1

    if not branch_selects:
        return _empty_result_sql(query, theory), ()

    union_sql = "\n    UNION ALL\n".join(branch_selects)
    outer_where_sql = ""
    if query.outer_where is not None:
        all_params_set = set(all_params)

        def _ow_sf_param(name: str) -> str:
            if query.start.kind == "var" and name == query.start.name:
                return "start_qm_id"
            if query.end.kind == "var" and name == query.end.name:
                return "end_qm_id"
            if name in all_params_set:
                return f"param_{name}"
            raise SqlPgqCompilationError(f"Outer WHERE variable ?{name} is not bound by query")

        def _ow_sf_attr(name: str, _kind: Literal["num", "str", "bool"]) -> str:
            raise SqlPgqCompilationError(f"Unsupported unqualified attribute {name!r} in outer WHERE")

        ow_pred = _expr_to_sql(
            query.outer_where, theory, attr_fn=_ow_sf_attr, param_fn=_ow_sf_param,
            expected_kind="bool", native_mql=True,
        )
        outer_where_sql = f"\n    WHERE {ow_pred}"

    outer_select = _project_return_columns(query, source_alias="c")
    limit_sql = f"\nLIMIT {query.limit}" if query.limit is not None else ""
    full_sql = (
        f"WITH candidates AS (\n{union_sql}\n),\n"
        f"dedup AS (\n"
        f"    SELECT *\n"
        f"    FROM candidates{outer_where_sql}\n"
        f"    QUALIFY ROW_NUMBER() OVER (\n"
        f"        PARTITION BY start_id, end_id\n"
        f"        ORDER BY hops, branch_idx, path_str\n"
        f"    ) = 1\n"
        f")\n"
        f"SELECT\n    {outer_select}\n"
        f"FROM dedup AS c{limit_sql}"
    )
    return full_sql, ()


# ---------------------------------------------------------------------------
# Unbounded Recursive Fixed-Point Compiler (`automaton.is_star_free == False`)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _ParamStateLayout:
    """Tracks which recursive state columns represent each existential parameter."""
    name: str
    spec: ParamSpec
    has_eq: bool
    eq_always_on_start: bool
    has_lo: bool
    has_hi: bool

    def state_columns(self, theory: Theory) -> list[tuple[str, str]]:
        """Return `(col_name, sql_type)` pairs included in `USING KEY`."""
        cols: list[tuple[str, str]] = []
        nt = _num_type(theory)
        if self.has_eq:
            cols.append((f"p_eq_{self.name}", nt))
        if self.has_lo and not self.eq_always_on_start:
            cols.append((f"p_lo_{self.name}", nt))
            if theory == "REAL":
                cols.append((f"p_lo_s_{self.name}", "BOOLEAN"))
        if self.has_hi and not self.eq_always_on_start:
            cols.append((f"p_hi_{self.name}", nt))
            if theory == "REAL":
                cols.append((f"p_hi_s_{self.name}", "BOOLEAN"))
        return cols


def _build_param_layouts(
    automaton: Automaton,
    plan: ParamPlan,
) -> list[_ParamStateLayout]:
    """Determine minimal exact finite-state summary columns for each parameter."""
    layouts: list[_ParamStateLayout] = []
    # Check for each equality-bound param whether EVERY start transition defines it
    start_slots = {nt.source_slot for nt in automaton.start_transitions}
    for p in plan.elimination_order:
        spec = plan.params[p]
        if spec.kind in ("nonlinear", "coupled_linear"):
            raise SqlPgqCompilationError(
                f"Parameter ?{p} has kind {spec.kind!r} which requires a specialized QE summary for unbounded recursion"
            )
        has_eq = spec.kind == "equality"
        eq_always = False
        if has_eq and spec.equality_on_start and automaton.start_transitions:
            # Verify every start transition assigns `?p == ...`
            all_start_assign = True
            for st in automaton.start_transitions:
                found = False
                for c in conjuncts(st.guard):
                    if isinstance(c, Cmp) and c.op == "==" and collect_params(c) == frozenset({p}):
                        dec = decompose_linear_in_params(BinOp("-", c.left, c.right))
                        if dec is not None and p in dec[0] and dec[0][p] != 0:
                            found = True
                            break
                if not found:
                    all_start_assign = False
                    break
            eq_always = all_start_assign
        has_lo = bool(spec.lower_bounds)
        has_hi = bool(spec.upper_bounds)
        layouts.append(
            _ParamStateLayout(
                name=p,
                spec=spec,
                has_eq=has_eq,
                eq_always_on_start=eq_always,
                has_lo=has_lo,
                has_hi=has_hi,
            )
        )
    del start_slots
    return layouts


def _apply_transition_guard_to_state(
    guard: Expr,
    *,
    alias: str,
    theory: Theory,
    reg_sql: Mapping[str, str],
    layouts: Sequence[_ParamStateLayout],
    state_exprs: dict[str, str],
    where_guards: list[str],
) -> None:
    """Update parameter summary expressions & emit WHERE guards for one transition's guard."""
    norm = _normalize_negations(guard)
    flat = [c for c in conjuncts(norm) if not (isinstance(c, BoolLit) and c.value)]
    if any(isinstance(c, BoolLit) and not c.value for c in flat):
        where_guards.append("FALSE")
        return

    layout_by_name = {ly.name: ly for ly in layouts}

    def _attr(name: str, kind: Literal["num", "str", "bool"]) -> str:
        return _attr_extract_sql(alias, name, theory, kind)

    def _reg(name: str) -> str:
        return reg_sql[name]

    # Track equality-bound params whose concrete SQL value is guaranteed non-NULL at this point
    known_eq: dict[str, str] = {}
    for ly in layouts:
        if ly.has_eq:
            cur_eq = state_exprs[f"p_eq_{ly.name}"]
            if cur_eq != _num_null(theory) and (ly.eq_always_on_start or cur_eq != f"w.p_eq_{ly.name}"):
                known_eq[ly.name] = cur_eq

    # Pass 1: resolve any equality `c * ?p + rest == 0` on equality-bound params
    remaining: list[Expr] = []
    changed = True
    pending = list(flat)
    while changed:
        changed = False
        next_pending: list[Expr] = []
        for c in pending:
            ps = collect_params(c)
            unknown_ps = [p for p in sorted(ps) if p not in known_eq]
            if len(unknown_ps) == 1 and isinstance(c, Cmp) and c.op == "==":
                p = unknown_ps[0]
                ly = layout_by_name[p]
                if ly.has_eq:
                    dec = decompose_linear_in_params(BinOp("-", c.left, c.right))
                    if dec is not None and p in dec[0] and dec[0][p] != 0:
                        coeff = dec[0][p]
                        # Build rest SQL including any already-known equality params
                        rest_parts = [
                            _expr_to_sql(dec[1], theory, attr_fn=_attr, reg_fn=_reg)
                        ]
                        for q, qc in dec[0].items():
                            if q == p:
                                continue
                            rest_parts.append(_scale_sql_expr(known_eq[q], qc, theory))
                        rest_sql = "(" + " + ".join(rest_parts) + ")" if len(rest_parts) > 1 else rest_parts[0]
                        if theory == "INT":
                            div_g, val_sql = _int_eq_divisibility_and_val(rest_sql, coeff)
                            if div_g is not None:
                                where_guards.append(div_g)
                        else:
                            val_sql = _real_bound_from_linear(rest_sql, coeff)
                        prev_eq = state_exprs[f"p_eq_{p}"]
                        if prev_eq == _num_null(theory):
                            state_exprs[f"p_eq_{p}"] = val_sql
                            known_eq[p] = val_sql
                        else:
                            where_guards.append(f"(({prev_eq}) IS NULL OR ({prev_eq}) = ({val_sql}))")
                            state_exprs[f"p_eq_{p}"] = f"COALESCE(({prev_eq}), ({val_sql}))"
                            known_eq[p] = state_exprs[f"p_eq_{p}"]
                        changed = True
                        continue
            next_pending.append(c)
        pending = next_pending
    remaining = pending

    # Pass 2: process all remaining conjuncts (ground, equality-substituted, or linear bounds)
    for c in remaining:
        ps = collect_params(c)
        if not ps:
            where_guards.append(_expr_to_sql(c, theory, attr_fn=_attr, reg_fn=_reg))
            continue

        # If every referenced parameter is already equality-bound, check directly!
        if all(p in known_eq for p in ps):
            where_guards.append(
                _expr_to_sql(c, theory, attr_fn=_attr, reg_fn=_reg, param_fn=lambda name: known_eq[name])
            )
            continue

        # Otherwise isolate the single non-equality parameter
        unknown_ps = [p for p in sorted(ps) if p not in known_eq]
        if len(unknown_ps) != 1 or not isinstance(c, Cmp):
            raise SqlPgqCompilationError(
                f"Unsupported multi-parameter or non-comparison guard in recursive step: {c!r}"
            )
        p = unknown_ps[0]
        ly = layout_by_name[p]
        dec = decompose_linear_in_params(BinOp("-", c.left, c.right))
        if dec is None or p not in dec[0] or dec[0][p] == 0:
            raise SqlPgqCompilationError(f"Nonlinear guard on unbounded parameter ?{p}: {c!r}")
        coeff = dec[0][p]
        rest_parts = [_expr_to_sql(dec[1], theory, attr_fn=_attr, reg_fn=_reg)]
        for q, qc in dec[0].items():
            if q == p:
                continue
            rest_parts.append(_scale_sql_expr(known_eq[q], qc, theory))
        rest_sql = "(" + " + ".join(rest_parts) + ")" if len(rest_parts) > 1 else rest_parts[0]

        # Normalize `c.op` for `coeff * ?p + rest <op> 0`
        flip = {"==": "==", "!=": "!=", "<": ">", "<=": ">=", ">": "<", ">=": "<="}
        norm_op = c.op if coeff > 0 else flip[c.op]

        if norm_op in (">=", ">"):
            strict = norm_op == ">"
            if theory == "INT":
                bnd = _int_bound_from_linear(rest_sql, coeff, is_lower=True, strict=strict)
                col = f"p_lo_{p}"
                prev = state_exprs[col]
                state_exprs[col] = bnd if prev == _num_null("INT") else (
                    f"(CASE WHEN ({prev}) IS NULL THEN ({bnd}) ELSE GREATEST(({prev}), ({bnd})) END)"
                )
            else:
                bnd = _real_bound_from_linear(rest_sql, coeff)
                s_sql = "TRUE" if strict else "FALSE"
                col_v, col_s = f"p_lo_{p}", f"p_lo_s_{p}"
                prev_v, prev_s = state_exprs[col_v], state_exprs[col_s]
                if prev_v == _num_null("REAL"):
                    state_exprs[col_v] = bnd
                    state_exprs[col_s] = s_sql
                else:
                    state_exprs[col_v] = (
                        f"(CASE WHEN ({prev_v}) IS NULL THEN ({bnd}) "
                        f"WHEN ({bnd}) > ({prev_v}) THEN ({bnd}) ELSE ({prev_v}) END)"
                    )
                    state_exprs[col_s] = (
                        f"(CASE WHEN ({prev_v}) IS NULL THEN {s_sql} "
                        f"WHEN ({bnd}) > ({prev_v}) THEN {s_sql} "
                        f"WHEN ({bnd}) = ({prev_v}) THEN (({prev_s}) OR {s_sql}) "
                        f"ELSE ({prev_s}) END)"
                    )
        elif norm_op in ("<=", "<"):
            strict = norm_op == "<"
            if theory == "INT":
                bnd = _int_bound_from_linear(rest_sql, coeff, is_lower=False, strict=strict)
                col = f"p_hi_{p}"
                prev = state_exprs[col]
                state_exprs[col] = bnd if prev == _num_null("INT") else (
                    f"(CASE WHEN ({prev}) IS NULL THEN ({bnd}) ELSE LEAST(({prev}), ({bnd})) END)"
                )
            else:
                bnd = _real_bound_from_linear(rest_sql, coeff)
                s_sql = "TRUE" if strict else "FALSE"
                col_v, col_s = f"p_hi_{p}", f"p_hi_s_{p}"
                prev_v, prev_s = state_exprs[col_v], state_exprs[col_s]
                if prev_v == _num_null("REAL"):
                    state_exprs[col_v] = bnd
                    state_exprs[col_s] = s_sql
                else:
                    state_exprs[col_v] = (
                        f"(CASE WHEN ({prev_v}) IS NULL THEN ({bnd}) "
                        f"WHEN ({bnd}) < ({prev_v}) THEN ({bnd}) ELSE ({prev_v}) END)"
                    )
                    state_exprs[col_s] = (
                        f"(CASE WHEN ({prev_v}) IS NULL THEN {s_sql} "
                        f"WHEN ({bnd}) < ({prev_v}) THEN {s_sql} "
                        f"WHEN ({bnd}) = ({prev_v}) THEN (({prev_s}) OR {s_sql}) "
                        f"ELSE ({prev_s}) END)"
                    )
        else:
            raise SqlPgqCompilationError(f"Unsupported operator {c.op!r} on unbounded parameter ?{p}")

    # Enforce interval consistency & equality-vs-bounds consistency immediately
    for ly in layouts:
        p = ly.name
        if ly.has_lo and ly.has_hi and not ly.eq_always_on_start:
            lo_v = state_exprs[f"p_lo_{p}"]
            hi_v = state_exprs[f"p_hi_{p}"]
            if theory == "INT":
                where_guards.append(f"(({lo_v}) IS NULL OR ({hi_v}) IS NULL OR ({lo_v}) <= ({hi_v}))")
            else:
                lo_s = state_exprs[f"p_lo_s_{p}"]
                hi_s = state_exprs[f"p_hi_s_{p}"]
                where_guards.append(
                    f"(({lo_v}) IS NULL OR ({hi_v}) IS NULL OR ({lo_v}) < ({hi_v}) "
                    f"OR (({lo_v}) = ({hi_v}) AND NOT ({lo_s}) AND NOT ({hi_s})))"
                )
        if ly.has_eq and not ly.eq_always_on_start:
            eq_v = state_exprs[f"p_eq_{p}"]
            if ly.has_lo:
                lo_v = state_exprs[f"p_lo_{p}"]
                if theory == "INT":
                    where_guards.append(f"(({eq_v}) IS NULL OR ({lo_v}) IS NULL OR ({eq_v}) >= ({lo_v}))")
                else:
                    lo_s = state_exprs[f"p_lo_s_{p}"]
                    where_guards.append(
                        f"(({eq_v}) IS NULL OR ({lo_v}) IS NULL OR ({eq_v}) > ({lo_v}) "
                        f"OR (({eq_v}) = ({lo_v}) AND NOT ({lo_s})))"
                    )
            if ly.has_hi:
                hi_v = state_exprs[f"p_hi_{p}"]
                if theory == "INT":
                    where_guards.append(f"(({eq_v}) IS NULL OR ({hi_v}) IS NULL OR ({eq_v}) <= ({hi_v}))")
                else:
                    hi_s = state_exprs[f"p_hi_s_{p}"]
                    where_guards.append(
                        f"(({eq_v}) IS NULL OR ({hi_v}) IS NULL OR ({eq_v}) < ({hi_v}) "
                        f"OR (({eq_v}) = ({hi_v}) AND NOT ({hi_s})))"
                    )


def _param_witness_from_walk(ly: _ParamStateLayout, theory: Theory, alias: str = "w") -> str:
    """Compute canonical tight witness SQL expression for `?p` from final `walk` row."""
    p = ly.name
    if ly.has_eq and ly.eq_always_on_start:
        return f"{alias}.p_eq_{p}"
    if theory == "INT":
        lo = f"{alias}.p_lo_{p}" if ly.has_lo else None
        hi = f"{alias}.p_hi_{p}" if ly.has_hi else None
        if ly.has_eq:
            eq = f"{alias}.p_eq_{p}"
            fallback = f"COALESCE({lo}, {hi}, {_num_zero('INT')})" if (lo and hi) else (
                f"COALESCE({lo}, {_num_zero('INT')})" if lo else (
                    f"COALESCE({hi}, {_num_zero('INT')})" if hi else _num_zero("INT")
                )
            )
            return f"COALESCE({eq}, {fallback})"
        if lo and hi:
            return f"COALESCE({lo}, {hi}, {_num_zero('INT')})"
        if lo:
            return f"COALESCE({lo}, {_num_zero('INT')})"
        if hi:
            return f"COALESCE({hi}, {_num_zero('INT')})"
        return _num_zero("INT")

    # REAL theory
    lo_v = f"{alias}.p_lo_{p}" if ly.has_lo else None
    lo_s = f"{alias}.p_lo_s_{p}" if ly.has_lo else None
    hi_v = f"{alias}.p_hi_{p}" if ly.has_hi else None
    hi_s = f"{alias}.p_hi_s_{p}" if ly.has_hi else None

    if lo_v and hi_v:
        mid_r = f"((CAST({lo_v} AS DOUBLE) / 2.0) + (CAST({hi_v} AS DOUBLE) / 2.0))"
        nxt_r = f"nextafter(CAST({lo_v} AS DOUBLE), CAST({hi_v} AS DOUBLE))"
        interval_w = (
            f"(CASE "
            f"WHEN {lo_v} IS NOT NULL AND {hi_v} IS NOT NULL THEN "
            f"(CASE WHEN NOT {lo_s} THEN {lo_v} WHEN NOT {hi_s} THEN {hi_v} "
            f"WHEN {mid_r} > {lo_v} AND {mid_r} < {hi_v} THEN {mid_r} ELSE {nxt_r} END) "
            f"WHEN {lo_v} IS NOT NULL THEN (CASE WHEN {lo_s} THEN {lo_v} + GREATEST(1.0, ABS({lo_v}) * 1e-12) ELSE {lo_v} END) "
            f"WHEN {hi_v} IS NOT NULL THEN (CASE WHEN {hi_s} THEN {hi_v} - GREATEST(1.0, ABS({hi_v}) * 1e-12) ELSE {hi_v} END) "
            f"ELSE 0.0 END)"
        )
    elif lo_v:
        interval_w = (
            f"(CASE WHEN {lo_v} IS NULL THEN 0.0 "
            f"WHEN {lo_s} THEN {lo_v} + GREATEST(1.0, ABS({lo_v}) * 1e-12) ELSE {lo_v} END)"
        )
    elif hi_v:
        interval_w = (
            f"(CASE WHEN {hi_v} IS NULL THEN 0.0 "
            f"WHEN {hi_s} THEN {hi_v} - GREATEST(1.0, ABS({hi_v}) * 1e-12) ELSE {hi_v} END)"
        )
    else:
        interval_w = _num_zero("REAL")

    if ly.has_eq:
        return f"COALESCE({alias}.p_eq_{p}, {interval_w})"
    return interval_w


def _compile_unbounded_recursive(
    query: RempQuery,
    automaton: Automaton,
    plan: ParamPlan,
    *,
    pgq_nodes_view: str,
    pgq_edges_view: str,
    rhs_missing_fails: bool,
) -> tuple[str, tuple[str, ...]]:
    theory = query.theory
    all_regs = sorted(automaton.registers)
    layouts = _build_param_layouts(automaton, plan)

    # Key columns in `USING KEY (...)` — strictly finite state (NEVER hops/path_str!)
    key_cols: list[tuple[str, str]] = [
        ("start_id", "BIGINT"),
        ("cur_id", "BIGINT"),
        ("state", "INTEGER"),
    ]
    for r in all_regs:
        key_cols.append((f"reg_{r}", _num_type(theory)))
    for ly in layouts:
        key_cols.extend(ly.state_columns(theory))

    key_names = [name for name, _ in key_cols]
    payload_names = ["hops", "path_str"]
    all_walk_cols = key_names + payload_names

    # --- Base term: start transitions ---
    base_selects: list[str] = []
    for st_idx, st in enumerate(automaton.start_transitions):
        where_guards: list[str] = []
        if query.start.kind == "const":
            where_guards.append(f"n0.qm_id = {_sql_str(query.start.name)}")
        if st.label:
            where_guards.append(f"strpos(n0.labels, {_sql_str('|' + st.label + '|')}) > 0")

        # Strict definedness on required properties
        if rhs_missing_fails:
            for attr in sorted(st.required_properties):
                where_guards.append(_attr_defined_sql("n0", attr))
        else:
            for attr in sorted(collect_attrs(st.guard)):
                where_guards.append(_attr_defined_sql("n0", attr))

        # Check start register reads (all registers start as NULL before start updates!)
        upd_targets = {u.reg for u in st.updates}
        dead = False
        for u in st.updates:
            if collect_regs(u.expr):
                if rhs_missing_fails:
                    dead = True
                    break
        if dead:
            continue
        if any(r not in upd_targets for r in collect_regs(st.guard)):
            continue

        # Initial register snapshot after simultaneous start updates
        reg_sql: dict[str, str] = {r: _num_null(theory) for r in all_regs}
        for u in st.updates:
            if collect_regs(u.expr):
                reg_sql[u.reg] = _num_null(theory)
            else:
                if rhs_missing_fails:
                    for attr in sorted(collect_attrs(u.expr)):
                        where_guards.append(_attr_defined_sql("n0", attr))
                reg_sql[u.reg] = _expr_to_sql(
                    u.expr,
                    theory,
                    attr_fn=lambda a, k: _attr_extract_sql("n0", a, theory, k),
                )

        # Initial parameter summary state
        p_state: dict[str, str] = {}
        for ly in layouts:
            for col_name, col_type in ly.state_columns(theory):
                p_state[col_name] = "FALSE" if col_type == "BOOLEAN" else _num_null(theory)

        _apply_transition_guard_to_state(
            st.guard,
            alias="n0",
            theory=theory,
            reg_sql=reg_sql,
            layouts=layouts,
            state_exprs=p_state,
            where_guards=where_guards,
        )

        sel_items = [
            "n0.id AS start_id",
            "n0.id AS cur_id",
            f"{st.dst}::INTEGER AS state",
        ]
        for r in all_regs:
            sel_items.append(f"CAST({reg_sql[r]} AS {_num_type(theory)}) AS reg_{r}")
        for ly in layouts:
            for col_name, col_type in ly.state_columns(theory):
                sel_items.append(f"CAST({p_state[col_name]} AS {col_type}) AS {col_name}")
        sel_items.extend([
            "0::INTEGER AS hops",
            "('(' || n0.qm_id || ')') AS path_str",
            f"{st_idx}::INTEGER AS step_pri",
        ])

        w_sql = "\n          AND ".join(where_guards) if where_guards else "TRUE"
        base_selects.append(
            "        SELECT\n            "
            + ",\n            ".join(sel_items)
            + f"\n        FROM {pgq_nodes_view} AS n0"
            + f"\n        WHERE {w_sql}"
        )

    if not base_selects:
        return _empty_result_sql(query, theory), ()

    base_union = "\n        UNION ALL\n".join(base_selects)
    base_term = (
        f"    SELECT {', '.join(all_walk_cols)}\n"
        f"    FROM (\n{base_union}\n    ) AS base_init\n"
        f"    QUALIFY ROW_NUMBER() OVER (\n"
        f"        PARTITION BY {', '.join(key_names)}\n"
        f"        ORDER BY hops, step_pri, path_str\n"
        f"    ) = 1"
    )

    # --- Recursive term: step transitions `(edge, node)` ---
    step_selects: list[str] = []
    for step_idx, step in enumerate(automaton.step_transitions):
        et: EdgeTransition = step.edge
        nt: NodeTransition = step.node
        where_guards = [f"w.state = {step.src}"]

        if et.label:
            where_guards.append(f"e.label = {_sql_str(et.label)}")
        if nt.label:
            where_guards.append(f"strpos(n.labels, {_sql_str('|' + nt.label + '|')}) > 0")

        # Edge phase definedness & simultaneous updates
        if rhs_missing_fails:
            for attr in sorted(et.required_properties):
                where_guards.append(_attr_defined_sql("e", attr))
        else:
            for attr in sorted(collect_attrs(et.guard)):
                where_guards.append(_attr_defined_sql("e", attr))

        pre_edge_regs = {r: f"w.reg_{r}" for r in all_regs}
        after_edge_regs = dict(pre_edge_regs)
        for u in et.updates:
            if rhs_missing_fails:
                for attr in sorted(collect_attrs(u.expr)):
                    where_guards.append(_attr_defined_sql("e", attr))
                for r in sorted(collect_regs(u.expr)):
                    where_guards.append(f"(w.reg_{r} IS NOT NULL)")
            after_edge_regs[u.reg] = _expr_to_sql(
                u.expr,
                theory,
                attr_fn=lambda a, k: _attr_extract_sql("e", a, theory, k),
                reg_fn=lambda r: pre_edge_regs[r],
            )
        for r in sorted(collect_regs(et.guard)):
            where_guards.append(f"(({after_edge_regs[r]}) IS NOT NULL)")

        # Initialize step parameter summary from `w.*`
        p_state: dict[str, str] = {}
        for ly in layouts:
            for col_name, _ in ly.state_columns(theory):
                p_state[col_name] = f"w.{col_name}"

        _apply_transition_guard_to_state(
            et.guard,
            alias="e",
            theory=theory,
            reg_sql=after_edge_regs,
            layouts=layouts,
            state_exprs=p_state,
            where_guards=where_guards,
        )

        # Node phase definedness & simultaneous updates
        if rhs_missing_fails:
            for attr in sorted(nt.required_properties):
                where_guards.append(_attr_defined_sql("n", attr))
        else:
            for attr in sorted(collect_attrs(nt.guard)):
                where_guards.append(_attr_defined_sql("n", attr))

        after_node_regs = dict(after_edge_regs)
        for u in nt.updates:
            if rhs_missing_fails:
                for attr in sorted(collect_attrs(u.expr)):
                    where_guards.append(_attr_defined_sql("n", attr))
                for r in sorted(collect_regs(u.expr)):
                    where_guards.append(f"(({after_edge_regs[r]}) IS NOT NULL)")
            after_node_regs[u.reg] = _expr_to_sql(
                u.expr,
                theory,
                attr_fn=lambda a, k: _attr_extract_sql("n", a, theory, k),
                reg_fn=lambda r: after_edge_regs[r],
            )
        for r in sorted(collect_regs(nt.guard)):
            where_guards.append(f"(({after_node_regs[r]}) IS NOT NULL)")

        _apply_transition_guard_to_state(
            nt.guard,
            alias="n",
            theory=theory,
            reg_sql=after_node_regs,
            layouts=layouts,
            state_exprs=p_state,
            where_guards=where_guards,
        )

        if et.direction == "out":
            join_sql = (
                f"JOIN {pgq_edges_view} AS e ON e.src = w.cur_id\n"
                f"        JOIN {pgq_nodes_view} AS n ON n.id = e.dst"
            )
            seg_str = _sql_str(f"-[:{et.label}]->(")
        else:
            join_sql = (
                f"JOIN {pgq_edges_view} AS e ON e.dst = w.cur_id\n"
                f"        JOIN {pgq_nodes_view} AS n ON n.id = e.src"
            )
            seg_str = _sql_str(f"<-[:{et.label}]-(")

        sel_items = [
            "w.start_id AS start_id",
            "n.id AS cur_id",
            f"{step.dst}::INTEGER AS state",
        ]
        for r in all_regs:
            sel_items.append(f"CAST({after_node_regs[r]} AS {_num_type(theory)}) AS reg_{r}")
        for ly in layouts:
            for col_name, col_type in ly.state_columns(theory):
                sel_items.append(f"CAST({p_state[col_name]} AS {col_type}) AS {col_name}")
        sel_items.extend([
            "(w.hops + 1)::INTEGER AS hops",
            f"(w.path_str || {seg_str} || n.qm_id || ')') AS path_str",
            f"{step_idx}::INTEGER AS step_pri",
        ])

        w_sql = "\n          AND ".join(where_guards)
        step_selects.append(
            "        SELECT\n            "
            + ",\n            ".join(sel_items)
            + "\n        FROM walk AS w\n"
            + f"        {join_sql}\n"
            + f"        WHERE {w_sql}"
        )

    anti_join_conds = [f"r.{k} IS NOT DISTINCT FROM nxt.{k}" for k in key_names]
    step_union = "\n        UNION ALL\n".join(step_selects)
    recursive_term = (
        f"    SELECT {', '.join('nxt.' + c for c in all_walk_cols)}\n"
        f"    FROM (\n{step_union}\n    ) AS nxt\n"
        f"    WHERE NOT EXISTS (\n"
        f"        SELECT 1 FROM recurring.walk AS r\n"
        f"        WHERE {' AND '.join(anti_join_conds)}\n"
        f"    )\n"
        f"    QUALIFY ROW_NUMBER() OVER (\n"
        f"        PARTITION BY {', '.join('nxt.' + k for k in key_names)}\n"
        f"        ORDER BY nxt.hops, nxt.step_pri, nxt.path_str\n"
        f"    ) = 1"
    )

    # Final acceptance & witness projection
    accept_list = ", ".join(str(s) for s in sorted(automaton.accept_states))
    accept_where = [f"w.state IN ({accept_list})"]
    if query.end.kind == "const":
        accept_where.append(f"nt.qm_id = {_sql_str(query.end.name)}")
    if query.is_same_var_endpoints:
        accept_where.append("w.cur_id = w.start_id")
    if theory == "REAL":
        for ly in layouts:
            if ly.eq_always_on_start:
                continue
            w_expr = _param_witness_from_walk(ly, theory, alias="w")
            if ly.has_lo:
                accept_where.append(
                    f"(w.p_lo_{ly.name} IS NULL OR NOT w.p_lo_s_{ly.name} OR (({w_expr}) > w.p_lo_{ly.name}))"
                )
            if ly.has_hi:
                accept_where.append(
                    f"(w.p_hi_{ly.name} IS NULL OR NOT w.p_hi_s_{ly.name} OR (({w_expr}) < w.p_hi_{ly.name}))"
                )
    if query.outer_where is not None:
        layout_by_name = {ly.name: ly for ly in layouts}

        def _ow_rec_param(name: str) -> str:
            if query.start.kind == "var" and name == query.start.name:
                return "ns.qm_id"
            if query.end.kind == "var" and name == query.end.name:
                return "nt.qm_id"
            if name in layout_by_name:
                return f"CAST({_param_witness_from_walk(layout_by_name[name], theory, alias='w')} AS {_num_type(theory)})"
            raise SqlPgqCompilationError(f"Outer WHERE variable ?{name} is not bound by query")

        def _ow_rec_attr(name: str, _kind: Literal["num", "str", "bool"]) -> str:
            raise SqlPgqCompilationError(f"Unsupported unqualified attribute {name!r} in outer WHERE")

        accept_where.append(
            _expr_to_sql(
                query.outer_where, theory, attr_fn=_ow_rec_attr, param_fn=_ow_rec_param,
                expected_kind="bool", native_mql=True,
            )
        )

    cand_cols = [
        "w.start_id AS start_id",
        "w.cur_id AS end_id",
        "ns.qm_id AS start_qm_id",
        "nt.qm_id AS end_qm_id",
        "w.hops AS hops",
        "('[' || w.path_str || ']') AS path_str",
    ]
    for ly in layouts:
        w_expr = _param_witness_from_walk(ly, theory, alias="w")
        cand_cols.append(f"CAST({w_expr} AS {_num_type(theory)}) AS param_{ly.name}")

    outer_select = _project_return_columns(query, source_alias="c")
    limit_sql = f"\nLIMIT {query.limit}" if query.limit is not None else ""

    full_sql = (
        f"WITH RECURSIVE walk({', '.join(all_walk_cols)}) USING KEY ({', '.join(key_names)}) AS (\n"
        f"{base_term}\n"
        f"    UNION\n"
        f"{recursive_term}\n"
        f"),\n"
        f"accepted AS (\n"
        f"    SELECT\n        "
        + ",\n        ".join(cand_cols)
        + f"\n    FROM walk AS w\n"
        f"    JOIN {pgq_nodes_view} AS ns ON ns.id = w.start_id\n"
        f"    JOIN {pgq_nodes_view} AS nt ON nt.id = w.cur_id\n"
        f"    WHERE {' AND '.join(accept_where)}\n"
        f"    QUALIFY ROW_NUMBER() OVER (\n"
        f"        PARTITION BY w.start_id, w.cur_id\n"
        f"        ORDER BY w.hops, w.path_str\n"
        f"    ) = 1\n"
        f")\n"
        f"SELECT\n    {outer_select}\n"
        f"FROM accepted AS c{limit_sql}"
    )

    caveats: list[str] = []
    if automaton.uses_registers:
        caveats.append("Finite-state termination relies on finite register value domain (copy-register REMP).")
    return full_sql, tuple(caveats)


# ---------------------------------------------------------------------------
# Return Projection & Empty Query Helpers
# ---------------------------------------------------------------------------

def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _literal_return_sql(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return _sql_str(s[1:-1])
    low = s.lower()
    if low == "true":
        return "TRUE"
    if low == "false":
        return "FALSE"
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", s):
        return s
    return _sql_str(s)


def _project_return_columns(query: RempQuery, *, source_alias: str) -> str:
    parts: list[str] = []
    for item in query.return_items:
        alias_sql = _quote_ident(item.alias)
        if item.is_literal:
            parts.append(f"{_literal_return_sql(item.var_name)} AS {alias_sql}")
        elif query.start.kind == "var" and item.var_name == query.start.name:
            parts.append(f"{source_alias}.start_qm_id AS {alias_sql}")
        elif query.end.kind == "var" and item.var_name == query.end.name:
            parts.append(f"{source_alias}.end_qm_id AS {alias_sql}")
        elif query.path_var is not None and item.var_name == query.path_var:
            parts.append(f"{source_alias}.path_str AS {alias_sql}")
        elif item.var_name in query.params:
            parts.append(f"{source_alias}.param_{item.var_name} AS {alias_sql}")
        else:
            raise SqlPgqCompilationError(f"RETURN variable ?{item.var_name} is not bound by query")
    return ",\n    ".join(parts)


def _empty_result_sql(query: RempQuery, theory: Theory) -> str:
    cols: list[str] = []
    for item in query.return_items:
        alias_sql = _quote_ident(item.alias)
        if item.var_name in query.params and not item.is_literal:
            cols.append(f"{_num_null(theory)} AS {alias_sql}")
        else:
            cols.append(f"CAST(NULL AS VARCHAR) AS {alias_sql}")
    return f"SELECT {', '.join(cols)} WHERE FALSE"


# ---------------------------------------------------------------------------
# Public Entry Point
# ---------------------------------------------------------------------------

def compile_sqlpgq(
    query: RempQuery | str,
    *,
    graph_name: str = "remp_graph",
    nodes_table: str = "remp_nodes",
    edges_table: str = "remp_edges",
    pgq_nodes_view: str = "remp_pgq_nodes",
    pgq_edges_view: str = "remp_pgq_edges",
    mdb_inverse_semantics: bool = True,
    rhs_missing_fails: bool = True,
) -> SqlPgqTranslation:
    """Compile any REMP query (AST or MQL string) into SQL/PGQ + host SQL."""
    q = parse_remp(query) if isinstance(query, str) else query
    automaton = compile_automaton(q.pattern, mdb_inverse_semantics=mdb_inverse_semantics)
    plan = analyze_parameters(automaton, q.theory)
    setup_sql = make_setup_sql(
        graph_name=graph_name,
        nodes_table=nodes_table,
        edges_table=edges_table,
        pgq_nodes_view=pgq_nodes_view,
        pgq_edges_view=pgq_edges_view,
    )
    columns = [item.alias for item in q.return_items]

    is_real = q.theory == "REAL"
    eq_class = "exact_unbounded_float64" if is_real else "exact_unbounded"
    num_contract = "ieee754_float64" if is_real else "exact_int"
    real_caveat: tuple[str, ...] = (
        (
            "REAL arithmetic uses DuckDB IEEE-754 float64 (DOUBLE); non-constant REAL expressions "
            "are subject to binary64 rounding rather than infinite-precision rational arithmetic.",
        )
        if is_real
        else ()
    )

    if not automaton.accept_states:
        return SqlPgqTranslation(
            setup_sql=setup_sql,
            query=_empty_result_sql(q, q.theory),
            params={},
            columns=columns,
            strategy="empty_unsat",
            equivalence_class=eq_class,
            caveats=("Automaton has no accepting states.",) + real_caveat,
            numeric_contract=num_contract,
        )

    if automaton.is_star_free:
        sql_text, caveats = _compile_star_free(
            q,
            automaton,
            pgq_nodes_view=pgq_nodes_view,
            pgq_edges_view=pgq_edges_view,
            rhs_missing_fails=rhs_missing_fails,
        )
        return SqlPgqTranslation(
            setup_sql=setup_sql,
            query=sql_text,
            params={},
            columns=columns,
            strategy="star_free_sqlpgq_join",
            equivalence_class=eq_class,
            caveats=caveats + real_caveat,
            numeric_contract=num_contract,
        )

    sql_text, caveats = _compile_unbounded_recursive(
        q,
        automaton,
        plan,
        pgq_nodes_view=pgq_nodes_view,
        pgq_edges_view=pgq_edges_view,
        rhs_missing_fails=rhs_missing_fails,
    )
    return SqlPgqTranslation(
        setup_sql=setup_sql,
        query=sql_text,
        params={},
        columns=columns,
        strategy="unbounded_sqlpgq_recursive_fp",
        equivalence_class=eq_class,
        caveats=caveats + real_caveat,
        numeric_contract=num_contract,
    )


__all__ = [
    "SqlPgqCompilationError",
    "SqlPgqTranslation",
    "make_property_graph_ddl",
    "make_setup_sql",
    "compile_sqlpgq",
]
