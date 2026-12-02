"""Compile a REMP pattern into an epsilon-free alternating Node/Edge Register Automaton IR."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Literal

from .ast import (
    Alt,
    BoolLit,
    EdgeAtom,
    Eps,
    Expr,
    Inverse,
    NodeAtom,
    Pattern,
    RegAssign,
    Repeat,
    Seq,
    collect_attrs,
    collect_params,
    collect_regs,
    invert_pattern,
    substitute_expr,
)


def _required_props_and_regs(
    guard: Expr, updates: tuple[RegAssign, ...]
) -> tuple[frozenset[str], frozenset[str]]:
    """Collect required attributes and registers BEFORE any algebraic simplification."""
    props = set(collect_attrs(guard))
    regs = set(collect_regs(guard))
    for upd in updates:
        props.update(collect_attrs(upd.expr))
        regs.update(collect_regs(upd.expr))
    return frozenset(props), frozenset(regs)


def _compute_pre_guard(guard: Expr, updates: tuple[RegAssign, ...]) -> Expr:
    """Compute pre-update equivalent guard phi(U(a, b), mu) for guard-before-update targets."""
    if not updates:
        return guard
    reg_map = {u.reg: u.expr for u in updates}
    return substitute_expr(guard, regs=reg_map)


@dataclass(frozen=True)
class NodeTransition:
    """Vertex transition in the alternating Node/Edge Register Automaton."""
    src: int
    dst: int
    label: str
    guard: Expr
    updates: tuple[RegAssign, ...]
    source_slot: int
    required_properties: frozenset[str]
    required_registers: frozenset[str]
    post_guard: Expr
    pre_guard: Expr


@dataclass(frozen=True)
class EdgeTransition:
    """Edge transition in the alternating Node/Edge Register Automaton."""
    src: int
    dst: int
    label: str
    direction: Literal["out", "in"]
    inverse: bool
    guard: Expr
    updates: tuple[RegAssign, ...]
    source_slot: int
    required_properties: frozenset[str]
    required_registers: frozenset[str]
    post_guard: Expr
    pre_guard: Expr


@dataclass(frozen=True)
class StepTransition:
    """A single graph macro-step `(edge_transition, node_transition)` between post-node states."""
    src: int
    dst: int
    edge: EdgeTransition
    node: NodeTransition


@dataclass(frozen=True)
class UnrolledBranch:
    """One exact finite accepting transition sequence `(node_0, edge_1, node_1, ..., edge_k, node_k)`."""
    start_node: NodeTransition
    steps: tuple[StepTransition, ...]

    @property
    def num_hops(self) -> int:
        return len(self.steps)

    @property
    def all_node_transitions(self) -> tuple[NodeTransition, ...]:
        return (self.start_node,) + tuple(s.node for s in self.steps)

    @property
    def all_edge_transitions(self) -> tuple[EdgeTransition, ...]:
        return tuple(s.edge for s in self.steps)


@dataclass(frozen=True)
class Automaton:
    """Epsilon-free alternating Node/Edge Register Automaton IR.

    State parity invariant:
      - `start_state` (0) is a node-expecting state (`start_state in node_states`).
      - Every `NodeTransition` goes from a `node_state` to an `edge_state`.
      - Every `EdgeTransition` goes from an `edge_state` to a `node_state`.
      - Every state in `accept_states` is an `edge_state` (path ends on a vertex).
    """
    start_state: int
    accept_states: frozenset[int]
    node_states: frozenset[int]
    edge_states: frozenset[int]
    node_transitions: tuple[NodeTransition, ...]
    edge_transitions: tuple[EdgeTransition, ...]
    step_transitions: tuple[StepTransition, ...]
    start_transitions: tuple[NodeTransition, ...]
    is_star_free: bool
    has_unbounded_loop: bool
    accepts_zero_hop: bool
    uses_registers: bool
    uses_parameters: bool
    is_flat_localizable: bool
    parameters: frozenset[str]
    registers: frozenset[str]
    attributes: frozenset[str]

    def node_transitions_from(self, state: int) -> tuple[NodeTransition, ...]:
        return tuple(t for t in self.node_transitions if t.src == state)

    def edge_transitions_from(self, state: int) -> tuple[EdgeTransition, ...]:
        return tuple(t for t in self.edge_transitions if t.src == state)

    def steps_from(self, state: int) -> tuple[StepTransition, ...]:
        return tuple(s for s in self.step_transitions if s.src == state)


# ---------------------------------------------------------------------------
# Internal Thompson NFA + Epsilon Elimination + Alternating Parity Projection
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _RawEdge:
    src: int
    dst: int
    atom: NodeAtom | EdgeAtom | None  # None means epsilon


class _NfaBuilder:
    def __init__(self) -> None:
        self._next_state = 0
        self.edges: list[_RawEdge] = []

    def new_state(self) -> int:
        s = self._next_state
        self._next_state += 1
        return s

    def add_eps(self, src: int, dst: int) -> None:
        self.edges.append(_RawEdge(src, dst, None))

    def add_atom(self, src: int, dst: int, atom: NodeAtom | EdgeAtom) -> None:
        self.edges.append(_RawEdge(src, dst, atom))

    def build(self, pattern: Pattern) -> tuple[int, int]:
        if isinstance(pattern, Eps):
            s = self.new_state()
            t = self.new_state()
            self.add_eps(s, t)
            return s, t

        if isinstance(pattern, (NodeAtom, EdgeAtom)):
            s = self.new_state()
            t = self.new_state()
            self.add_atom(s, t, pattern)
            return s, t

        if isinstance(pattern, Inverse):
            return self.build(invert_pattern(pattern.body))

        if isinstance(pattern, Seq):
            if not pattern.items:
                return self.build(Eps())
            s0, prev_end = self.build(pattern.items[0])
            for item in pattern.items[1:]:
                si, ti = self.build(item)
                self.add_eps(prev_end, si)
                prev_end = ti
            return s0, prev_end

        if isinstance(pattern, Alt):
            s = self.new_state()
            t = self.new_state()
            for branch in pattern.branches:
                bs, bt = self.build(branch)
                self.add_eps(s, bs)
                self.add_eps(bt, t)
            return s, t

        if isinstance(pattern, Repeat):
            lo, hi = pattern.min_reps, pattern.max_reps
            if lo < 0 or (hi is not None and hi < lo):
                raise ValueError(f"Invalid repeat bounds: ({lo}, {hi})")
            parts: list[tuple[int, int]] = []
            # Mandatory `lo` copies
            for _ in range(lo):
                parts.append(self.build(pattern.body))
            if hi is None:
                # Unbounded tail: (body)*
                bs, bt = self.build(pattern.body)
                loop_s = self.new_state()
                loop_t = self.new_state()
                self.add_eps(loop_s, bs)
                self.add_eps(loop_s, loop_t)
                self.add_eps(bt, bs)
                self.add_eps(bt, loop_t)
                parts.append((loop_s, loop_t))
            else:
                # Optional `hi - lo` copies
                for _ in range(hi - lo):
                    bs, bt = self.build(pattern.body)
                    opt_s = self.new_state()
                    opt_t = self.new_state()
                    self.add_eps(opt_s, bs)
                    self.add_eps(opt_s, opt_t)
                    self.add_eps(bt, opt_t)
                    parts.append((opt_s, opt_t))
            if not parts:
                return self.build(Eps())
            s0, prev_end = parts[0]
            for si, ti in parts[1:]:
                self.add_eps(prev_end, si)
                prev_end = ti
            return s0, prev_end

        raise TypeError(f"Unsupported Pattern: {type(pattern).__name__}")


def _desugar_inverse(pattern: Pattern) -> Pattern:
    """Resolve all `Inverse(...)` wrappers following MDB's exact sequence-reversal rule."""
    if isinstance(pattern, Inverse):
        return _desugar_inverse(invert_pattern(pattern.body))
    if isinstance(pattern, Seq):
        return Seq(tuple(_desugar_inverse(it) for it in pattern.items))
    if isinstance(pattern, Alt):
        return Alt(tuple(_desugar_inverse(br) for br in pattern.branches))
    if isinstance(pattern, Repeat):
        return Repeat(_desugar_inverse(pattern.body), pattern.min_reps, pattern.max_reps)
    return pattern


def _inject_implicit_node_for_edge_repeat(pattern: Pattern) -> Pattern:
    """Optional helper: turns `(:e)+` into `(:e) / ( (<wildcard>) / (:e) )*` if enabled."""
    if isinstance(pattern, Repeat):
        inner = _inject_implicit_node_for_edge_repeat(pattern.body)
        if isinstance(inner, EdgeAtom) and (pattern.max_reps is None or pattern.max_reps > 1):
            wildcard = NodeAtom(label="", guard=BoolLit(True), updates=(), slot_id=0)
            if pattern.min_reps == 1 and pattern.max_reps is None:
                return Seq((inner, Repeat(Seq((wildcard, inner)), 0, None)))
            if pattern.min_reps == 0 and pattern.max_reps is None:
                return Alt((Eps(), Seq((inner, Repeat(Seq((wildcard, inner)), 0, None)))))
        return Repeat(inner, pattern.min_reps, pattern.max_reps)
    if isinstance(pattern, Seq):
        return Seq(tuple(_inject_implicit_node_for_edge_repeat(it) for it in pattern.items))
    if isinstance(pattern, Alt):
        return Alt(tuple(_inject_implicit_node_for_edge_repeat(br) for br in pattern.branches))
    if isinstance(pattern, Inverse):
        return Inverse(_inject_implicit_node_for_edge_repeat(pattern.body))
    return pattern


def compile_automaton(
    pattern: Pattern,
    *,
    mdb_inverse_semantics: bool = True,
    allow_implicit_node_on_edge_repeat: bool = False,
) -> Automaton:
    """Compile a `Pattern` AST into an epsilon-free alternating Node/Edge Register Automaton."""
    resolved = _desugar_inverse(pattern) if mdb_inverse_semantics else pattern
    if allow_implicit_node_on_edge_repeat:
        resolved = _inject_implicit_node_for_edge_repeat(resolved)

    builder = _NfaBuilder()
    raw_start, raw_accept = builder.build(resolved)

    # Build epsilon & consuming adjacency lists
    eps_adj: dict[int, list[int]] = {}
    atom_adj: dict[int, list[tuple[NodeAtom | EdgeAtom, int]]] = {}
    for e in builder.edges:
        if e.atom is None:
            eps_adj.setdefault(e.src, []).append(e.dst)
        else:
            atom_adj.setdefault(e.src, []).append((e.atom, e.dst))

    def eps_closure(state: int) -> set[int]:
        visited = {state}
        stack = [state]
        while stack:
            cur = stack.pop()
            for nxt in eps_adj.get(cur, ()):
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append(nxt)
        return visited

    # Epsilon-free transitions: state -> list of (atom, dst)
    ef_trans: dict[int, list[tuple[NodeAtom | EdgeAtom, int]]] = {}
    ef_accept: set[int] = set()
    all_raw_states = range(builder._next_state)
    for st in all_raw_states:
        closure = eps_closure(st)
        if raw_accept in closure:
            ef_accept.add(st)
        seen_t: set[tuple[NodeAtom | EdgeAtom, int]] = set()
        out_list: list[tuple[NodeAtom | EdgeAtom, int]] = []
        for cs in closure:
            for atom, dst in atom_adj.get(cs, ()):
                key = (atom, dst)
                if key not in seen_t:
                    seen_t.add(key)
                    out_list.append(key)
        ef_trans[st] = out_list

    # Alternating Node/Edge parity projection:
    # State keys are `(raw_state, expect)` where `expect in ("node", "edge")`.
    start_key = (raw_start, "node")
    visited_keys: set[tuple[int, str]] = {start_key}
    queue: deque[tuple[int, str]] = deque([start_key])
    proj_edges: list[tuple[tuple[int, str], NodeAtom | EdgeAtom, tuple[int, str]]] = []

    while queue:
        raw_s, expect = queue.popleft()
        for atom, dst in ef_trans.get(raw_s, ()):
            if expect == "node" and isinstance(atom, NodeAtom):
                nxt_key = (dst, "edge")
                proj_edges.append(((raw_s, expect), atom, nxt_key))
                if nxt_key not in visited_keys:
                    visited_keys.add(nxt_key)
                    queue.append(nxt_key)
            elif expect == "edge" and isinstance(atom, EdgeAtom):
                nxt_key = (dst, "node")
                proj_edges.append(((raw_s, expect), atom, nxt_key))
                if nxt_key not in visited_keys:
                    visited_keys.add(nxt_key)
                    queue.append(nxt_key)

    # Accepting projected states must be post-node (`expect == "edge"`) and in `ef_accept`
    proj_accept = {k for k in visited_keys if k[1] == "edge" and k[0] in ef_accept}

    # Prune non-co-reachable (dead) states so dead branches like inverted `^((:friend)/(person))` vanish cleanly
    rev_adj: dict[tuple[int, str], list[tuple[int, str]]] = {}
    for src_k, _, dst_k in proj_edges:
        rev_adj.setdefault(dst_k, []).append(src_k)

    live_keys: set[tuple[int, str]] = set(proj_accept)
    bqueue: deque[tuple[int, str]] = deque(proj_accept)
    while bqueue:
        cur = bqueue.popleft()
        for prev in rev_adj.get(cur, ()):
            if prev not in live_keys:
                live_keys.add(prev)
                bqueue.append(prev)
    live_keys.add(start_key)

    # Re-index live states deterministically (BFS order from start_key, start_state == 0)
    id_map: dict[tuple[int, str], int] = {start_key: 0}
    order_q: deque[tuple[int, str]] = deque([start_key])
    live_adj: dict[tuple[int, str], list[tuple[NodeAtom | EdgeAtom, tuple[int, str]]]] = {}
    for src_k, atom, dst_k in proj_edges:
        if src_k in live_keys and dst_k in live_keys:
            live_adj.setdefault(src_k, []).append((atom, dst_k))

    while order_q:
        cur = order_q.popleft()
        for _, dst_k in live_adj.get(cur, ()):
            if dst_k not in id_map:
                id_map[dst_k] = len(id_map)
                order_q.append(dst_k)

    node_states = frozenset(idx for k, idx in id_map.items() if k[1] == "node")
    edge_states = frozenset(idx for k, idx in id_map.items() if k[1] == "edge")
    accept_states = frozenset(id_map[k] for k in proj_accept if k in id_map)

    node_transitions: list[NodeTransition] = []
    edge_transitions: list[EdgeTransition] = []
    seen_nt: set[NodeTransition] = set()
    seen_et: set[EdgeTransition] = set()

    for src_k, trans_list in live_adj.items():
        if src_k not in id_map:
            continue
        src_id = id_map[src_k]
        for atom, dst_k in trans_list:
            dst_id = id_map[dst_k]
            req_props, req_regs = _required_props_and_regs(atom.guard, atom.updates)
            pre_g = _compute_pre_guard(atom.guard, atom.updates)
            if isinstance(atom, NodeAtom):
                nt = NodeTransition(
                    src=src_id,
                    dst=dst_id,
                    label=atom.label,
                    guard=atom.guard,
                    updates=atom.updates,
                    source_slot=atom.slot_id,
                    required_properties=req_props,
                    required_registers=req_regs,
                    post_guard=atom.guard,
                    pre_guard=pre_g,
                )
                if nt not in seen_nt:
                    seen_nt.add(nt)
                    node_transitions.append(nt)
            else:
                direction: Literal["out", "in"] = "in" if atom.inverse else "out"
                et = EdgeTransition(
                    src=src_id,
                    dst=dst_id,
                    label=atom.label,
                    direction=direction,
                    inverse=atom.inverse,
                    guard=atom.guard,
                    updates=atom.updates,
                    source_slot=atom.slot_id,
                    required_properties=req_props,
                    required_registers=req_regs,
                    post_guard=atom.guard,
                    pre_guard=pre_g,
                )
                if et not in seen_et:
                    seen_et.add(et)
                    edge_transitions.append(et)

    # Precompute macro-steps `(edge_transition, node_transition)` between edge_states
    nt_by_src: dict[int, list[NodeTransition]] = {}
    for nt in node_transitions:
        nt_by_src.setdefault(nt.src, []).append(nt)

    step_transitions: list[StepTransition] = []
    for et in edge_transitions:
        for nt in nt_by_src.get(et.dst, ()):
            step_transitions.append(StepTransition(src=et.src, dst=nt.dst, edge=et, node=nt))

    start_transitions = tuple(nt_by_src.get(0, ()))
    accepts_zero_hop = any(nt.dst in accept_states for nt in start_transitions)

    # Cycle detection on the step graph (states reachable from start_transitions)
    step_adj: dict[int, list[int]] = {}
    for st in step_transitions:
        step_adj.setdefault(st.src, []).append(st.dst)

    has_cycle = _has_directed_cycle([nt.dst for nt in start_transitions], step_adj)

    all_params: set[str] = set()
    all_regs: set[str] = set()
    all_attrs: set[str] = set()
    for t in (*node_transitions, *edge_transitions):
        all_params.update(collect_params(t.guard))
        all_attrs.update(t.required_properties)
        all_regs.update(t.required_registers)
        for upd in t.updates:
            all_regs.add(upd.reg)
            all_params.update(collect_params(upd.expr))

    uses_registers = bool(all_regs)
    uses_parameters = bool(all_params)
    is_star_free = not has_cycle
    is_flat_localizable = is_star_free or (not uses_registers)

    return Automaton(
        start_state=0,
        accept_states=accept_states,
        node_states=node_states,
        edge_states=edge_states,
        node_transitions=tuple(node_transitions),
        edge_transitions=tuple(edge_transitions),
        step_transitions=tuple(step_transitions),
        start_transitions=start_transitions,
        is_star_free=is_star_free,
        has_unbounded_loop=has_cycle,
        accepts_zero_hop=accepts_zero_hop,
        uses_registers=uses_registers,
        uses_parameters=uses_parameters,
        is_flat_localizable=is_flat_localizable,
        parameters=frozenset(all_params),
        registers=frozenset(all_regs),
        attributes=frozenset(all_attrs),
    )


def _has_directed_cycle(roots: list[int], adj: dict[int, list[int]]) -> bool:
    color: dict[int, int] = {}  # 0=unvisited, 1=visiting, 2=done

    def dfs(u: int) -> bool:
        color[u] = 1
        for v in adj.get(u, ()):
            c = color.get(v, 0)
            if c == 1:
                return True
            if c == 0 and dfs(v):
                return True
        color[u] = 2
        return False

    for r in roots:
        if color.get(r, 0) == 0:
            if dfs(r):
                return True
    return False


def unroll_bounded_branches(
    automaton: Automaton,
    max_hops: int,
    *,
    min_hops: int = 0,
) -> tuple[UnrolledBranch, ...]:
    """Enumerate all accepting transition sequences with `min_hops <= num_hops <= max_hops`."""
    if max_hops < 0:
        return ()
    branches: list[UnrolledBranch] = []
    steps_by_src: dict[int, list[StepTransition]] = {}
    for st in automaton.step_transitions:
        steps_by_src.setdefault(st.src, []).append(st)

    def dfs(start_nt: NodeTransition, cur_state: int, acc: list[StepTransition]) -> None:
        hops = len(acc)
        if hops >= min_hops and cur_state in automaton.accept_states:
            branches.append(UnrolledBranch(start_node=start_nt, steps=tuple(acc)))
        if hops >= max_hops:
            return
        for step in steps_by_src.get(cur_state, ()):
            acc.append(step)
            dfs(start_nt, step.dst, acc)
            acc.pop()

    for start_nt in automaton.start_transitions:
        dfs(start_nt, start_nt.dst, [])
    return tuple(branches)


def unroll_star_free_branches(automaton: Automaton) -> tuple[UnrolledBranch, ...]:
    """Enumerate ALL accepting transition sequences of a star-free (acyclic) automaton."""
    if not automaton.is_star_free:
        raise ValueError("Cannot unroll all branches of an automaton with unbounded loops")
    # Longest path in a DAG has at most len(edge_states) steps
    max_hops = max(len(automaton.edge_states), 0)
    return unroll_bounded_branches(automaton, max_hops=max_hops, min_hops=0)


__all__ = [
    "NodeTransition",
    "EdgeTransition",
    "StepTransition",
    "UnrolledBranch",
    "Automaton",
    "compile_automaton",
    "unroll_bounded_branches",
    "unroll_star_free_branches",
]
