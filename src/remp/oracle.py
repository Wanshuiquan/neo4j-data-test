"""Independent pure-Python formal REMP evaluator (oracle) for small graphs.

Shares ZERO translation code with Cypher, SQL/PGQ, or GQL backends.
Directly executes the formal operational semantics from `overleaf/main-body/parametricRPQ.tex`
and MillenniumDB `DATA_TEST`:
  - Alternating vertex/edge data words of length 2n + 1 (including zero-hop paths of length 1)
  - WALK path mode (vertices and edges may repeat arbitrarily)
  - Simultaneous register updates (`a_i = U_i(a_{i-1}, b_i)`)
  - Post-update guard evaluation (`phi_i(a_i, mu)`)
  - Strict undefined/missing attribute semantics (no `0 * NULL -> 0` erasure)
  - Global existential parameter satisfaction over `INT` or `REAL`
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Literal, Mapping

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
    expr_to_str,
)
from .automaton import Automaton, EdgeTransition, NodeTransition, compile_automaton
from .parser import parse_remp
from .qe import solve_ground_constraints
from .qm_graph import QmEdge, QmGraph


@dataclass(frozen=True)
class PathWitness:
    """One accepting path witness found by the formal REMP oracle."""
    start_node: str
    end_node: str
    nodes: tuple[str, ...]
    edges: tuple[tuple[str, Literal["out", "in"]], ...]
    param_values: dict[str, int | float]
    register_values: dict[str, Any]

    def format_mdb_path(self) -> str:
        """Format witness path in MillenniumDB's observable CSV representation."""
        parts = [f"({self.nodes[0]})"]
        for (label, direction), node in zip(self.edges, self.nodes[1:]):
            if direction == "out":
                parts.append(f"-[:{label}]->({node})")
            else:
                parts.append(f"<-[:{label}]-({node})")
        return "[" + "".join(parts) + "]"


@dataclass(frozen=True)
class OracleResult:
    """Observable query result from the formal REMP oracle."""
    columns: list[str]
    rows: list[list[str]]
    witnesses: tuple[PathWitness, ...]

    def to_agree_dict(self) -> dict[str, Any]:
        """Convert to the exact `{columns, rows}` format expected by `test/agree/compare.py`."""
        return {"columns": list(self.columns), "rows": [list(r) for r in self.rows]}


def _value_to_lit(value: Any, theory: Literal["INT", "REAL"]) -> Expr:
    if isinstance(value, bool):
        return BoolLit(value)
    if isinstance(value, int):
        return IntLit(value)
    if isinstance(value, float):
        if theory == "INT":
            return IntLit(int(value))
        return FloatLit(value)
    if isinstance(value, str):
        return StrLit(value)
    raise TypeError(f"Unsupported attribute/register value: {value!r}")


def _eval_concrete_expr(
    expr: Expr,
    props: Mapping[str, Any],
    regs: Mapping[str, Any],
    theory: Literal["INT", "REAL"],
) -> tuple[bool, Any]:
    """Evaluate a parameter-free expression (e.g. register RHS). Returns `(defined, value)`."""
    if isinstance(expr, BoolLit):
        return True, expr.value
    if isinstance(expr, IntLit):
        return True, int(expr.value)
    if isinstance(expr, FloatLit):
        return True, int(expr.value) if theory == "INT" else float(expr.value)
    if isinstance(expr, StrLit):
        return True, expr.value
    if isinstance(expr, AttrRef):
        if expr.name not in props or props[expr.name] is None:
            return False, None
        val = props[expr.name]
        if theory == "INT" and isinstance(val, float):
            return True, int(val)
        return True, val
    if isinstance(expr, RegRef):
        if expr.name not in regs or regs[expr.name] is None:
            return False, None
        return True, regs[expr.name]
    if isinstance(expr, UnaryOp):
        ok, v = _eval_concrete_expr(expr.operand, props, regs, theory)
        if not ok:
            return False, None
        if expr.op == "not":
            return True, not bool(v)
        if expr.op == "-":
            return True, -v
        return True, +v
    if isinstance(expr, BinOp):
        ok_l, l = _eval_concrete_expr(expr.left, props, regs, theory)
        ok_r, r = _eval_concrete_expr(expr.right, props, regs, theory)
        if not ok_l or not ok_r:
            return False, None
        if expr.op == "+":
            return True, l + r
        if expr.op == "-":
            return True, l - r
        if expr.op == "*":
            return True, l * r
        if expr.op == "/":
            if r == 0:
                return False, None
            return True, int(l // r) if theory == "INT" else l / r
        if expr.op == "%":
            if r == 0:
                return False, None
            return True, int(l) % int(r)
    if isinstance(expr, IntCeilDiv):
        ok_n, n = _eval_concrete_expr(expr.num, props, regs, theory)
        ok_d, d = _eval_concrete_expr(expr.den, props, regs, theory)
        if not ok_n or not ok_d or d == 0:
            return False, None
        return True, -(-int(n) // int(d))
    if isinstance(expr, IntFloorDiv):
        ok_n, n = _eval_concrete_expr(expr.num, props, regs, theory)
        ok_d, d = _eval_concrete_expr(expr.den, props, regs, theory)
        if not ok_n or not ok_d or d == 0:
            return False, None
        return True, int(n) // int(d)
    raise TypeError(f"Unsupported concrete expression: {expr!r}")


def _apply_simultaneous_updates(
    updates: tuple[Any, ...],
    props: Mapping[str, Any],
    regs: Mapping[str, Any],
    theory: Literal["INT", "REAL"],
    *,
    rhs_missing_fails: bool,
) -> tuple[bool, dict[str, Any]]:
    """Apply simultaneous register updates from pre-update snapshot `regs`."""
    if not updates:
        return True, dict(regs)
    updated = dict(regs)
    for upd in updates:
        ok, val = _eval_concrete_expr(upd.expr, props, regs, theory)
        if not ok:
            if rhs_missing_fails:
                return False, {}
            updated[upd.reg] = None
        else:
            updated[upd.reg] = val
    return True, updated


def _instantiate_guard(
    expr: Expr,
    props: Mapping[str, Any],
    regs: Mapping[str, Any],
    theory: Literal["INT", "REAL"],
) -> tuple[bool, Expr]:
    """Instantiate all `AttrRef` and `RegRef` in `expr` with concrete literals.

    Checks definedness BEFORE any simplification so `0 * NULL` always yields `(False, ...)`.
    """
    for attr in collect_attrs(expr):
        if attr not in props or props[attr] is None:
            return False, BoolLit(False)
    for reg in collect_regs(expr):
        if reg not in regs or regs[reg] is None:
            return False, BoolLit(False)

    def _subst(e: Expr) -> Expr:
        if isinstance(e, AttrRef):
            return _value_to_lit(props[e.name], theory)
        if isinstance(e, RegRef):
            return _value_to_lit(regs[e.name], theory)
        if isinstance(e, UnaryOp):
            return UnaryOp(e.op, _subst(e.operand))
        if isinstance(e, BinOp):
            return BinOp(e.op, _subst(e.left), _subst(e.right))
        if isinstance(e, IntCeilDiv):
            return IntCeilDiv(_subst(e.num), _subst(e.den))
        if isinstance(e, IntFloorDiv):
            return IntFloorDiv(_subst(e.num), _subst(e.den))
        if isinstance(e, Cmp):
            return Cmp(e.op, _subst(e.left), _subst(e.right))
        if isinstance(e, LogicOp):
            return LogicOp(e.op, tuple(_subst(o) for o in e.operands))
        return e

    return True, _subst(expr)


def _format_number(val: int | float, theory: Literal["INT", "REAL"]) -> str:
    if theory == "INT":
        return str(int(val))
    if isinstance(val, int):
        return str(val)
    if float(val).is_integer():
        return str(int(val))
    return repr(float(val))


def _eval_outer_where_val(
    expr: Expr,
    env: Mapping[str, Any],
    theory: Literal["INT", "REAL"] = "REAL",
) -> Any:
    """Evaluate outer WHERE using native MQL value semantics (preserving floats even under DATA_TEST INT)."""
    if isinstance(expr, BoolLit):
        return expr.value
    if isinstance(expr, IntLit):
        return Fraction(expr.value)
    if isinstance(expr, FloatLit):
        return Fraction(repr(float(expr.value)))
    if isinstance(expr, StrLit):
        return expr.value
    if isinstance(expr, AttrRef):
        return expr.name
    if isinstance(expr, ParamRef):
        return env.get(expr.name)
    if isinstance(expr, UnaryOp):
        v = _eval_outer_where_val(expr.operand, env, theory)
        if v is None:
            return False if expr.op == "not" else None
        if expr.op == "not":
            return not bool(v)
        if expr.op == "-":
            return -v
        return +v
    if isinstance(expr, BinOp):
        l = _eval_outer_where_val(expr.left, env, theory)
        r = _eval_outer_where_val(expr.right, env, theory)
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
            return Fraction(l, r)
        if expr.op == "%":
            if r == 0:
                return None
            return int(l) % int(r)
    if isinstance(expr, IntCeilDiv):
        n = _eval_outer_where_val(expr.num, env, theory)
        d = _eval_outer_where_val(expr.den, env, theory)
        if n is None or d is None or d == 0:
            return None
        return -(-int(n) // int(d))
    if isinstance(expr, IntFloorDiv):
        n = _eval_outer_where_val(expr.num, env, theory)
        d = _eval_outer_where_val(expr.den, env, theory)
        if n is None or d is None or d == 0:
            return None
        return int(n) // int(d)
    if isinstance(expr, Cmp):
        l = _eval_outer_where_val(expr.left, env, theory)
        r = _eval_outer_where_val(expr.right, env, theory)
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
            return all(bool(_eval_outer_where_val(o, env, theory)) for o in expr.operands)
        return any(bool(_eval_outer_where_val(o, env, theory)) for o in expr.operands)
    return False


def _check_outer_where(
    query: RempQuery,
    start_node: str,
    end_node: str,
    param_values: Mapping[str, int | float],
) -> bool:
    if query.outer_where is None:
        return True
    env: dict[str, Any] = {}
    for p, v in param_values.items():
        if query.theory == "INT" or isinstance(v, int):
            env[p] = Fraction(int(v))
        else:
            env[p] = Fraction(repr(float(v)))
    if query.start.kind == "var":
        env[query.start.name] = start_node
    if query.end.kind == "var":
        env[query.end.name] = end_node
    return bool(_eval_outer_where_val(query.outer_where, env, query.theory))


def evaluate_remp(
    graph: QmGraph,
    query: RempQuery | str,
    *,
    rhs_missing_fails: bool = True,
    mdb_inverse_semantics: bool = True,
    max_states_per_start: int = 100_000,
    dedup_per_pair: bool = True,
) -> OracleResult:
    """Evaluate a REMP query on `graph` under formal operational semantics.

    Parameters
    ----------
    graph:
        Parsed `QmGraph`.
    query:
        `RempQuery` AST or raw MQL query string.
    rhs_missing_fails:
        If `True` (default, matches MDB `query_data.h`), an assignment RHS reading a
        missing attribute or unset register fails the transition immediately.
        If `False` (matches `parametricRPQ.tex`), missing RHS copies `None` (`bot`)
        and only fails if a guard later reads that register.
    mdb_inverse_semantics:
        If `True` (default), `^((a)/(b))` reverses sequence order matching MDB.
    max_states_per_start:
        Safety cap on visited `(node, state, regs, constraints)` states per start vertex.
    dedup_per_pair:
        If `True` (default, matches MDB `DATA_TEST`), emit at most one accepting witness
        per `(start_node, end_node)` pair.
    """
    q = parse_remp(query) if isinstance(query, str) else query
    automaton: Automaton = compile_automaton(q.pattern, mdb_inverse_semantics=mdb_inverse_semantics)
    all_params = sorted(automaton.parameters)
    theory = q.theory

    # Short-circuit constant-false outer WHERE (e.g., `WHERE 1 == 0`)
    if (
        q.outer_where is not None
        and not collect_params(q.outer_where)
        and not collect_attrs(q.outer_where)
        and not collect_regs(q.outer_where)
        and not bool(_eval_outer_where_val(q.outer_where, {}, theory))
    ):
        return OracleResult(
            columns=[item.alias for item in q.return_items],
            rows=[],
            witnesses=(),
        )

    # Determine candidate start vertices
    if q.start.kind == "const":
        start_candidates = [q.start.name] if q.start.name in graph.nodes else []
    else:
        start_candidates = list(graph.nodes.keys())

    witnesses: list[PathWitness] = []
    seen_pairs: set[tuple[str, str]] = set()

    for start_id in start_candidates:
        if q.limit is not None and len(witnesses) >= q.limit:
            break

        # Determine target end constraint for this start vertex
        if q.is_same_var_endpoints:
            fixed_end: str | None = start_id
        elif q.end.kind == "const":
            fixed_end = q.end.name
        else:
            fixed_end = None

        start_props = graph.resolved_node_props(start_id)

        # Queue entries:
        # (node_id, auto_state, regs_dict, constraints_tuple, path_nodes, path_edges)
        queue: deque[
            tuple[
                str,
                int,
                dict[str, Any],
                tuple[Expr, ...],
                tuple[str, ...],
                tuple[tuple[str, Literal["out", "in"]], ...],
            ]
        ] = deque()
        visited_states: set[tuple[str, int, tuple[tuple[str, Any], ...], frozenset[str]]] = set()

        # Initialize start transitions (consume vertex v_0)
        for st in automaton.start_transitions:
            if not graph.has_label(start_id, st.label):
                continue
            ok_u, regs0 = _apply_simultaneous_updates(
                st.updates, start_props, {}, theory, rhs_missing_fails=rhs_missing_fails
            )
            if not ok_u:
                continue
            ok_g, inst_g = _instantiate_guard(st.guard, start_props, regs0, theory)
            if not ok_g:
                continue
            cs0 = tuple(c for c in conjuncts(inst_g) if not (isinstance(c, BoolLit) and c.value))
            # Check immediate satisfiability
            sol0 = solve_ground_constraints(cs0, all_params, theory)
            if sol0 is None:
                continue

            sig = (
                start_id,
                st.dst,
                tuple(sorted(regs0.items())),
                frozenset(expr_to_str(c) for c in cs0),
            )
            if sig in visited_states:
                continue
            visited_states.add(sig)

            # Check zero-hop acceptance immediately
            if st.dst in automaton.accept_states and (fixed_end is None or fixed_end == start_id):
                if _check_outer_where(q, start_id, start_id, sol0):
                    pair_key = (start_id, start_id)
                    if not dedup_per_pair or pair_key not in seen_pairs:
                        seen_pairs.add(pair_key)
                        witnesses.append(
                            PathWitness(
                                start_node=start_id,
                                end_node=start_id,
                                nodes=(start_id,),
                                edges=(),
                                param_values=sol0,
                                register_values=regs0,
                            )
                        )
                        if q.limit is not None and len(witnesses) >= q.limit:
                            break
                        if fixed_end is not None and dedup_per_pair:
                            # Single-target check found its witness
                            queue.clear()
                            break

            queue.append((start_id, st.dst, regs0, cs0, (start_id,), ()))

        # BFS over macro-steps `(EdgeTransition, NodeTransition)`
        while queue and len(visited_states) < max_states_per_start:
            if q.limit is not None and len(witnesses) >= q.limit:
                break
            if fixed_end is not None and dedup_per_pair and (start_id, fixed_end) in seen_pairs:
                break

            cur_node, cur_state, cur_regs, cur_cs, path_nodes, path_edges = queue.popleft()
            for step in automaton.steps_from(cur_state):
                et: EdgeTransition = step.edge
                nt: NodeTransition = step.node
                for edge, nxt_node in graph.incident_edges(cur_node, et.label, et.direction):
                    edge_props = graph.resolved_edge_props(edge)
                    ok_eu, regs_e = _apply_simultaneous_updates(
                        et.updates, edge_props, cur_regs, theory, rhs_missing_fails=rhs_missing_fails
                    )
                    if not ok_eu:
                        continue
                    ok_eg, inst_eg = _instantiate_guard(et.guard, edge_props, regs_e, theory)
                    if not ok_eg:
                        continue

                    if not graph.has_label(nxt_node, nt.label):
                        continue
                    node_props = graph.resolved_node_props(nxt_node)
                    ok_nu, regs_n = _apply_simultaneous_updates(
                        nt.updates, node_props, regs_e, theory, rhs_missing_fails=rhs_missing_fails
                    )
                    if not ok_nu:
                        continue
                    ok_ng, inst_ng = _instantiate_guard(nt.guard, node_props, regs_n, theory)
                    if not ok_ng:
                        continue

                    # Deduplicate identical ground conjuncts so cycles reach a fixed point
                    seen_c_str = {expr_to_str(c) for c in cur_cs}
                    new_cs_list = list(cur_cs)
                    for g_expr in (inst_eg, inst_ng):
                        for c in conjuncts(g_expr):
                            if isinstance(c, BoolLit) and c.value:
                                continue
                            cs_key = expr_to_str(c)
                            if cs_key not in seen_c_str:
                                seen_c_str.add(cs_key)
                                new_cs_list.append(c)
                    new_cs = tuple(new_cs_list)

                    sol = solve_ground_constraints(new_cs, all_params, theory)
                    if sol is None:
                        continue

                    sig = (
                        nxt_node,
                        nt.dst,
                        tuple(sorted(regs_n.items())),
                        frozenset(seen_c_str),
                    )
                    if sig in visited_states:
                        continue
                    visited_states.add(sig)

                    new_nodes = path_nodes + (nxt_node,)
                    new_edges = path_edges + ((et.label, et.direction),)

                    if nt.dst in automaton.accept_states and (fixed_end is None or fixed_end == nxt_node):
                        if _check_outer_where(q, start_id, nxt_node, sol):
                            pair_key = (start_id, nxt_node)
                            if not dedup_per_pair or pair_key not in seen_pairs:
                                seen_pairs.add(pair_key)
                                witnesses.append(
                                    PathWitness(
                                        start_node=start_id,
                                        end_node=nxt_node,
                                        nodes=new_nodes,
                                        edges=new_edges,
                                        param_values=sol,
                                        register_values=regs_n,
                                    )
                                )
                                if q.limit is not None and len(witnesses) >= q.limit:
                                    break
                                if fixed_end is not None and dedup_per_pair:
                                    break

                    queue.append((nxt_node, nt.dst, regs_n, new_cs, new_nodes, new_edges))
                if fixed_end is not None and dedup_per_pair and (start_id, fixed_end) in seen_pairs:
                    break

    # Project `RETURN` columns
    columns = [item.alias for item in q.return_items]
    rows: list[list[str]] = []
    for w in witnesses:
        row: list[str] = []
        for item in q.return_items:
            if item.is_literal:
                row.append(item.var_name)
            elif q.start.kind == "var" and item.var_name == q.start.name:
                row.append(w.start_node)
            elif q.end.kind == "var" and item.var_name == q.end.name:
                row.append(w.end_node)
            elif q.path_var is not None and item.var_name == q.path_var:
                row.append(w.format_mdb_path())
            elif item.var_name in w.param_values:
                row.append(_format_number(w.param_values[item.var_name], theory))
            else:
                raise KeyError(f"RETURN variable ?{item.var_name} not bound by query")
        rows.append(row)

    return OracleResult(columns=columns, rows=rows, witnesses=tuple(witnesses))


__all__ = [
    "PathWitness",
    "OracleResult",
    "evaluate_remp",
]
