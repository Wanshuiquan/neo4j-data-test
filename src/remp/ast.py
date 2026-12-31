"""Typed AST dataclasses and expression helpers for MQL REMP queries."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Iterable, Literal, Mapping, Union


# ---------------------------------------------------------------------------
# Expressions
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BoolLit:
    value: bool


@dataclass(frozen=True)
class IntLit:
    value: int


@dataclass(frozen=True)
class FloatLit:
    value: float
    lexeme: str | None = field(default=None, compare=False, repr=False)
    _rounded_literal: Decimal | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.lexeme is None:
            return
        exact = Decimal(self.lexeme)
        if exact != Decimal(str(self.value)):
            # Keep distinct numeric constants distinct during automaton deduplication
            # when their legacy binary64 fields have the same value.
            object.__setattr__(self, "_rounded_literal", exact)


@dataclass(frozen=True)
class StrLit:
    value: str


@dataclass(frozen=True)
class AttrRef:
    name: str


@dataclass(frozen=True)
class ParamRef:
    """Existential parameter reference (stored without leading '?')."""
    name: str

    @property
    def raw(self) -> str:
        return f"?{self.name}"


@dataclass(frozen=True)
class RegRef:
    """Register reference (stored without leading '??')."""
    name: str

    @property
    def raw(self) -> str:
        return f"??{self.name}"


@dataclass(frozen=True)
class UnaryOp:
    op: Literal["+", "-", "not"]
    operand: "Expr"


@dataclass(frozen=True)
class BinOp:
    op: Literal["+", "-", "*", "/", "%"]
    left: "Expr"
    right: "Expr"


@dataclass(frozen=True)
class IntCeilDiv:
    """Exact mathematical ceil(num / den) for integer `num` and positive integer `den > 0`."""
    num: "Expr"
    den: "Expr"


@dataclass(frozen=True)
class IntFloorDiv:
    """Exact mathematical floor(num / den) for integer `num` and positive integer `den > 0`."""
    num: "Expr"
    den: "Expr"


@dataclass(frozen=True)
class Cmp:
    op: Literal["==", "!=", "<", "<=", ">", ">="]
    left: "Expr"
    right: "Expr"


@dataclass(frozen=True)
class LogicOp:
    op: Literal["and", "or"]
    operands: tuple["Expr", ...]


@dataclass(frozen=True)
class RegAssign:
    """Simultaneous register assignment `??reg = expr` (`reg` without '??')."""
    reg: str
    expr: "Expr"

    @property
    def raw_reg(self) -> str:
        return f"??{self.reg}"


Expr = Union[
    BoolLit,
    IntLit,
    FloatLit,
    StrLit,
    AttrRef,
    ParamRef,
    RegRef,
    UnaryOp,
    BinOp,
    IntCeilDiv,
    IntFloorDiv,
    Cmp,
    LogicOp,
]


# ---------------------------------------------------------------------------
# Pattern AST
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class NodeAtom:
    label: str
    guard: Expr = BoolLit(True)
    updates: tuple[RegAssign, ...] = ()
    slot_id: int = 0
    inverse: bool = False


@dataclass(frozen=True)
class EdgeAtom:
    label: str
    guard: Expr = BoolLit(True)
    updates: tuple[RegAssign, ...] = ()
    inverse: bool = False
    slot_id: int = 0


@dataclass(frozen=True)
class Seq:
    items: tuple["Pattern", ...]


@dataclass(frozen=True)
class Alt:
    branches: tuple["Pattern", ...]


@dataclass(frozen=True)
class Repeat:
    """Repetition of `body`: `+`=(1,None), `*`=(0,None), `?`=(0,1), `{m,n}`=(m,n)."""
    body: "Pattern"
    min_reps: int
    max_reps: int | None


@dataclass(frozen=True)
class Inverse:
    body: "Pattern"


@dataclass(frozen=True)
class Eps:
    """Empty pattern epsilon."""


Pattern = Union[NodeAtom, EdgeAtom, Seq, Alt, Repeat, Inverse, Eps]


# ---------------------------------------------------------------------------
# Top-level Query AST
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Endpoint:
    """Query start/end endpoint (`name` has no leading '?' when `kind == 'var'`)."""
    kind: Literal["const", "var"]
    name: str


@dataclass(frozen=True)
class ReturnItem:
    """Projection item (`var_name` has no leading '?'; `alias` is output column name)."""
    var_name: str
    alias: str
    is_literal: bool = False


@dataclass(frozen=True)
class RempQuery:
    start: Endpoint
    end: Endpoint
    theory: Literal["INT", "REAL"]
    solver_mode: Literal["MID", "HEAVY", "LIGHT"]
    path_var: str | None
    pattern: Pattern
    return_items: tuple[ReturnItem, ...]
    limit: int | None = None
    raw_source: str = ""
    outer_where: Expr | None = None

    @property
    def is_same_var_endpoints(self) -> bool:
        return (
            self.start.kind == "var"
            and self.end.kind == "var"
            and self.start.name == self.end.name
        )

    @property
    def params(self) -> frozenset[str]:
        return collect_pattern_params(self.pattern)

    @property
    def registers(self) -> frozenset[str]:
        return collect_pattern_regs(self.pattern)

    @property
    def attributes(self) -> frozenset[str]:
        return collect_pattern_attrs(self.pattern)


# ---------------------------------------------------------------------------
# Expression & Pattern Traversal Helpers
# ---------------------------------------------------------------------------

def collect_attrs(expr: Expr) -> frozenset[str]:
    if isinstance(expr, AttrRef):
        return frozenset({expr.name})
    if isinstance(expr, UnaryOp):
        return collect_attrs(expr.operand)
    if isinstance(expr, (BinOp, Cmp)):
        return collect_attrs(expr.left) | collect_attrs(expr.right)
    if isinstance(expr, (IntCeilDiv, IntFloorDiv)):
        return collect_attrs(expr.num) | collect_attrs(expr.den)
    if isinstance(expr, LogicOp):
        out: set[str] = set()
        for op in expr.operands:
            out.update(collect_attrs(op))
        return frozenset(out)
    return frozenset()


def collect_params(expr: Expr) -> frozenset[str]:
    if isinstance(expr, ParamRef):
        return frozenset({expr.name})
    if isinstance(expr, UnaryOp):
        return collect_params(expr.operand)
    if isinstance(expr, (BinOp, Cmp)):
        return collect_params(expr.left) | collect_params(expr.right)
    if isinstance(expr, (IntCeilDiv, IntFloorDiv)):
        return collect_params(expr.num) | collect_params(expr.den)
    if isinstance(expr, LogicOp):
        out: set[str] = set()
        for op in expr.operands:
            out.update(collect_params(op))
        return frozenset(out)
    return frozenset()


def collect_regs(expr: Expr) -> frozenset[str]:
    if isinstance(expr, RegRef):
        return frozenset({expr.name})
    if isinstance(expr, UnaryOp):
        return collect_regs(expr.operand)
    if isinstance(expr, (BinOp, Cmp)):
        return collect_regs(expr.left) | collect_regs(expr.right)
    if isinstance(expr, (IntCeilDiv, IntFloorDiv)):
        return collect_regs(expr.num) | collect_regs(expr.den)
    if isinstance(expr, LogicOp):
        out: set[str] = set()
        for op in expr.operands:
            out.update(collect_regs(op))
        return frozenset(out)
    return frozenset()


def collect_pattern_attrs(pattern: Pattern) -> frozenset[str]:
    if isinstance(pattern, (NodeAtom, EdgeAtom)):
        out = set(collect_attrs(pattern.guard))
        for upd in pattern.updates:
            out.update(collect_attrs(upd.expr))
        return frozenset(out)
    if isinstance(pattern, Seq):
        out = set()
        for item in pattern.items:
            out.update(collect_pattern_attrs(item))
        return frozenset(out)
    if isinstance(pattern, Alt):
        out = set()
        for branch in pattern.branches:
            out.update(collect_pattern_attrs(branch))
        return frozenset(out)
    if isinstance(pattern, (Repeat, Inverse)):
        return collect_pattern_attrs(pattern.body)
    return frozenset()


def collect_pattern_params(pattern: Pattern) -> frozenset[str]:
    if isinstance(pattern, (NodeAtom, EdgeAtom)):
        out = set(collect_params(pattern.guard))
        for upd in pattern.updates:
            out.update(collect_params(upd.expr))
        return frozenset(out)
    if isinstance(pattern, Seq):
        out = set()
        for item in pattern.items:
            out.update(collect_pattern_params(item))
        return frozenset(out)
    if isinstance(pattern, Alt):
        out = set()
        for branch in pattern.branches:
            out.update(collect_pattern_params(branch))
        return frozenset(out)
    if isinstance(pattern, (Repeat, Inverse)):
        return collect_pattern_params(pattern.body)
    return frozenset()


def collect_pattern_regs(pattern: Pattern) -> frozenset[str]:
    if isinstance(pattern, (NodeAtom, EdgeAtom)):
        out = set(collect_regs(pattern.guard))
        for upd in pattern.updates:
            out.add(upd.reg)
            out.update(collect_regs(upd.expr))
        return frozenset(out)
    if isinstance(pattern, Seq):
        out = set()
        for item in pattern.items:
            out.update(collect_pattern_regs(item))
        return frozenset(out)
    if isinstance(pattern, Alt):
        out = set()
        for branch in pattern.branches:
            out.update(collect_pattern_regs(branch))
        return frozenset(out)
    if isinstance(pattern, (Repeat, Inverse)):
        return collect_pattern_regs(pattern.body)
    return frozenset()


def substitute_expr(
    expr: Expr,
    *,
    params: Mapping[str, Expr] | None = None,
    regs: Mapping[str, Expr] | None = None,
    attrs: Mapping[str, Expr] | None = None,
) -> Expr:
    """Simultaneous syntactic substitution on an expression AST."""
    if isinstance(expr, ParamRef) and params and expr.name in params:
        return params[expr.name]
    if isinstance(expr, RegRef) and regs and expr.name in regs:
        return regs[expr.name]
    if isinstance(expr, AttrRef) and attrs and expr.name in attrs:
        return attrs[expr.name]
    if isinstance(expr, UnaryOp):
        return UnaryOp(expr.op, substitute_expr(expr.operand, params=params, regs=regs, attrs=attrs))
    if isinstance(expr, BinOp):
        return BinOp(
            expr.op,
            substitute_expr(expr.left, params=params, regs=regs, attrs=attrs),
            substitute_expr(expr.right, params=params, regs=regs, attrs=attrs),
        )
    if isinstance(expr, IntCeilDiv):
        return IntCeilDiv(
            substitute_expr(expr.num, params=params, regs=regs, attrs=attrs),
            substitute_expr(expr.den, params=params, regs=regs, attrs=attrs),
        )
    if isinstance(expr, IntFloorDiv):
        return IntFloorDiv(
            substitute_expr(expr.num, params=params, regs=regs, attrs=attrs),
            substitute_expr(expr.den, params=params, regs=regs, attrs=attrs),
        )
    if isinstance(expr, Cmp):
        return Cmp(
            expr.op,
            substitute_expr(expr.left, params=params, regs=regs, attrs=attrs),
            substitute_expr(expr.right, params=params, regs=regs, attrs=attrs),
        )
    if isinstance(expr, LogicOp):
        return LogicOp(
            expr.op,
            tuple(substitute_expr(o, params=params, regs=regs, attrs=attrs) for o in expr.operands),
        )
    return expr


def conjuncts(expr: Expr) -> tuple[Expr, ...]:
    """Flatten top-level `and` conjunctions and omit tautological `BoolLit(True)`."""
    if isinstance(expr, BoolLit):
        return () if expr.value else (expr,)
    if isinstance(expr, LogicOp) and expr.op == "and":
        out: list[Expr] = []
        for op in expr.operands:
            out.extend(conjuncts(op))
        return tuple(out)
    return (expr,)


def conjoin(exprs: Iterable[Expr]) -> Expr:
    """Combine expressions with `and`, simplifying only trivial `BoolLit`."""
    flat: list[Expr] = []
    for e in exprs:
        for c in conjuncts(e):
            if isinstance(c, BoolLit) and not c.value:
                return BoolLit(False)
            flat.append(c)
    if not flat:
        return BoolLit(True)
    if len(flat) == 1:
        return flat[0]
    return LogicOp("and", tuple(flat))


def expr_to_str(expr: Expr) -> str:
    """Deterministic human-readable canonical string for an expression AST."""
    if isinstance(expr, BoolLit):
        return "true" if expr.value else "false"
    if isinstance(expr, IntLit):
        return str(expr.value)
    if isinstance(expr, FloatLit):
        return repr(float(expr.value))
    if isinstance(expr, StrLit):
        escaped = expr.value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    if isinstance(expr, AttrRef):
        return expr.name
    if isinstance(expr, ParamRef):
        return f"?{expr.name}"
    if isinstance(expr, RegRef):
        return f"??{expr.name}"
    if isinstance(expr, UnaryOp):
        if expr.op == "not":
            return f"(not {expr_to_str(expr.operand)})"
        return f"({expr.op}{expr_to_str(expr.operand)})"
    if isinstance(expr, BinOp):
        return f"({expr_to_str(expr.left)} {expr.op} {expr_to_str(expr.right)})"
    if isinstance(expr, IntCeilDiv):
        return f"ceil_div({expr_to_str(expr.num)}, {expr_to_str(expr.den)})"
    if isinstance(expr, IntFloorDiv):
        return f"floor_div({expr_to_str(expr.num)}, {expr_to_str(expr.den)})"
    if isinstance(expr, Cmp):
        return f"({expr_to_str(expr.left)} {expr.op} {expr_to_str(expr.right)})"
    if isinstance(expr, LogicOp):
        sep = f" {expr.op} "
        return "(" + sep.join(expr_to_str(o) for o in expr.operands) + ")"
    raise TypeError(f"Unsupported Expr: {type(expr).__name__}")


def invert_pattern(pattern: Pattern) -> Pattern:
    """Invert a pattern following MDB's `PathSequence::invert` / `SMTAtom::invert`."""
    if isinstance(pattern, EdgeAtom):
        return EdgeAtom(
            label=pattern.label,
            guard=pattern.guard,
            updates=pattern.updates,
            inverse=not pattern.inverse,
            slot_id=pattern.slot_id,
        )
    if isinstance(pattern, NodeAtom):
        return NodeAtom(
            label=pattern.label,
            guard=pattern.guard,
            updates=pattern.updates,
            slot_id=pattern.slot_id,
            inverse=not pattern.inverse,
        )
    if isinstance(pattern, Seq):
        return Seq(tuple(invert_pattern(item) for item in reversed(pattern.items)))
    if isinstance(pattern, Alt):
        return Alt(tuple(invert_pattern(branch) for branch in pattern.branches))
    if isinstance(pattern, Repeat):
        return Repeat(invert_pattern(pattern.body), pattern.min_reps, pattern.max_reps)
    if isinstance(pattern, Inverse):
        return pattern.body
    if isinstance(pattern, Eps):
        return pattern
    raise TypeError(f"Unsupported Pattern: {type(pattern).__name__}")


__all__ = [
    "BoolLit",
    "IntLit",
    "FloatLit",
    "StrLit",
    "AttrRef",
    "ParamRef",
    "RegRef",
    "UnaryOp",
    "BinOp",
    "IntCeilDiv",
    "IntFloorDiv",
    "Cmp",
    "LogicOp",
    "RegAssign",
    "Expr",
    "NodeAtom",
    "EdgeAtom",
    "Seq",
    "Alt",
    "Repeat",
    "Inverse",
    "Eps",
    "Pattern",
    "Endpoint",
    "ReturnItem",
    "RempQuery",
    "collect_attrs",
    "collect_params",
    "collect_regs",
    "collect_pattern_attrs",
    "collect_pattern_params",
    "collect_pattern_regs",
    "substitute_expr",
    "conjuncts",
    "conjoin",
    "expr_to_str",
    "invert_pattern",
]
