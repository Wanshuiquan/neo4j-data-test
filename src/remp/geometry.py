"""Parameter elimination for fixed-radius disks, lines, trends, and ratios."""
from dataclasses import dataclass
from fractions import Fraction
from itertools import combinations
import math

from .ast import AttrRef, BinOp, Cmp, Expr, FloatLit, IntLit, ParamRef, RegRef, collect_params
from .automaton import Automaton


@dataclass(frozen=True)
class Geometry:
    attributes: tuple[str, str]
    radius_squared: Fraction | None = None
    integer_arithmetic: bool = False
    epsilon: Fraction | None = None
    ratio: bool = False

    @property
    def kind(self) -> str:
        if self.epsilon is not None:
            return "ratio" if self.ratio else "trend"
        return "line" if self.radius_squared is None else "disk"

    def predicates(self, points: list[tuple[str, str]]) -> list[str]:
        if self.kind == "line":
            return [cross(points[0], left, right) + " = 0"
                    for left, right in combinations(points[1:], 2)]

        pairs = [self.pair(left, right) for left, right in combinations(points, 2)]
        if self.ratio:
            return [*(self.single(point) for point in points), *pairs]
        return [*pairs, *(self.triple(*triple) for triple in combinations(points, 3))]

    def path_predicate(self, size, point, quantify) -> str:
        """Check dynamic point sequences with the target's universal predicates."""
        if self.kind == "line":
            # One fixed anchor plus every pair of residual vectors also handles
            # any number of repeated copies of the anchor.
            determinant = cross(point("0"), point("gi"), point("gj"))
            return quantify("gi", "1", size, quantify("gj", "gi + 1", size, f"{determinant} = 0"))
        pair = self.pair(point("gi"), point("gj"))
        if self.ratio:
            pairs = quantify("gj", "gi + 1", size, pair)
            return quantify("gi", "0", size, f"({self.single(point('gi'))}) AND ({pairs})")
        triple = self.triple(point("gi"), point("gj"), point("gk"))
        inner = quantify("gk", "gj + 1", size, triple)
        return quantify("gi", "0", size, quantify("gj", "gi + 1", size, f"({pair}) AND {inner}"))

    def single(self, point: tuple[str, str]) -> str:
        """Check the D9 constraint at a single point, including a zero first coordinate."""
        assert self.ratio and self.epsilon is not None
        x, y = point
        bound = self._scaled_bound(f"ABS({y})", self.epsilon, "1")
        return f"(({x}) <> 0 OR {bound})"

    def pair(self, left: tuple[str, str], right: tuple[str, str]) -> str:
        if self.epsilon is None:
            assert self.radius_squared is not None
            return self._scaled_bound(_distance_squared(left, right), 4 * self.radius_squared, "1")
        a, b = left
        c, d = right
        if self.ratio:
            return self._scaled_bound(
                f"ABS(({a}) * ({d}) - ({c}) * ({b}))", self.epsilon, f"ABS({a}) + ABS({c})"
            )
        bound = self._scaled_bound(f"ABS(({b}) - ({d}))", 2 * self.epsilon, "1")
        return f"(({a}) <> ({c}) OR {bound})"

    def _scaled_bound(self, lhs: str, bound: Fraction, multiplier: str) -> str:
        if self.integer_arithmetic:
            return f"({lhs}) * {bound.denominator} <= {bound.numerator} * ({multiplier})"
        try:
            value = float(bound)
        except OverflowError as error:
            raise NotImplementedError("Geometry threshold exceeds binary64 range") from error
        if not math.isfinite(value) or (bound and value == 0):
            raise NotImplementedError("Geometry threshold exceeds binary64 range")
        return f"({lhs}) <= {value!r} * ({multiplier})"

    def triple(self, a: tuple[str, str], b: tuple[str, str], c: tuple[str, str]) -> str:
        if self.epsilon is not None:
            assert not self.ratio
            # The largest absolute horizontal gap is max(a_x,b_x,c_x) - min(a_x,b_x,c_x).
            # Equal-coordinate pairs are checked separately, including the all-equal case.
            area = f"ABS({cross(a, b, c)})"
            bounds = [
                self._scaled_bound(area, 2 * self.epsilon, f"ABS(({left[0]}) - ({right[0]}))")
                for left, right in combinations((a, b, c), 2)
            ]
            return f"({' OR '.join(bounds)})"
        # A nonacute triple is covered whenever its longest pair is covered.
        assert self.radius_squared is not None
        u, v, w = (_distance_squared(a, b), _distance_squared(b, c), _distance_squared(a, c))
        determinant = cross(a, b, c)
        circumradius = self._scaled_bound(
            f"({u}) * ({v}) * ({w})", 4 * self.radius_squared, f"({determinant}) * ({determinant})"
        )
        return (
            f"(({u}) >= ({v}) + ({w}) OR ({v}) >= ({u}) + ({w}) "
            f"OR ({w}) >= ({u}) + ({v}) "
            f"OR {circumradius})"
        )


def _distance_squared(a: tuple[str, str], b: tuple[str, str]) -> str:
    dx, dy = f"({a[0]} - {b[0]})", f"({a[1]} - {b[1]})"
    return f"{dx} * {dx} + {dy} * {dy}"


def cross(a: tuple[str, str], b: tuple[str, str], c: tuple[str, str]) -> str:
    return f"(({b[0]} - {a[0]}) * ({c[1]} - {a[1]}) - ({b[1]} - {a[1]}) * ({c[0]} - {a[0]}))"


def _square(expr: Expr) -> Expr | None:
    if isinstance(expr, BinOp) and expr.op == "*" and expr.left == expr.right:
        return expr.left
    return None


def _parts(expr: Expr, op: str) -> tuple[Expr, Expr] | tuple[()]:
    if isinstance(expr, BinOp) and expr.op == op:
        return expr.left, expr.right
    return ()


def _literal_fraction(literal: Expr) -> Fraction | None:
    if not isinstance(literal, (IntLit, FloatLit)):
        return None
    try:
        lexeme = literal.lexeme if isinstance(literal, FloatLit) else None
        return Fraction(lexeme or str(literal.value))
    except ValueError:
        return None


def _disk(guard: Expr, parameters: set[str]) -> Geometry | None:
    if not isinstance(guard, Cmp) or guard.op != "<=" or not isinstance(guard.right, (IntLit, FloatLit)):
        return None
    coefficients: dict[str, str] = {}
    for square in _parts(guard.left, "+"):
        delta = _square(square)
        if not isinstance(delta, BinOp) or delta.op != "-":
            return None
        if not isinstance(delta.left, AttrRef) or not isinstance(delta.right, ParamRef):
            return None
        coefficients[delta.right.name] = delta.left.name
    if set(coefficients) != parameters or len(set(coefficients.values())) != 2 or guard.right.value < 0:
        return None
    first, second = sorted(coefficients)
    radius = _literal_fraction(guard.right)
    if radius is None or radius < 0:
        return None
    return Geometry((coefficients[first], coefficients[second]), radius)


def _trend(guards: list[Expr], parameters: set[str]) -> Geometry | None:
    """Recognize the two non-strict bounds of a single common vertical residual."""
    if len(guards) != 2 or not all(isinstance(g, Cmp) and g.op == "<=" for g in guards):
        return None
    for lower, upper in (guards, guards[::-1]):
        difference = _parts(lower.left, "-")
        if not difference or not isinstance(difference[0], AttrRef):
            continue
        response, fitted = difference
        if _parts(upper.left, "-") != (fitted, response):
            continue
        epsilon = _literal_fraction(lower.right)
        if epsilon is None or epsilon < 0 or _literal_fraction(upper.right) != epsilon:
            continue
        slope_term, intercept = fitted, None
        if len(parameters) == 2:
            terms = _parts(fitted, "+")
            if not terms:
                continue
            slope_term, intercept = terms
            if isinstance(slope_term, ParamRef):
                slope_term, intercept = intercept, slope_term
            if not isinstance(intercept, ParamRef):
                continue
        product = _parts(slope_term, "*")
        if not product:
            continue
        slope, input_attr = product
        if isinstance(input_attr, ParamRef):
            slope, input_attr = input_attr, slope
        if not isinstance(slope, ParamRef) or not isinstance(input_attr, AttrRef):
            continue
        used = {slope.name}
        if intercept is not None:
            used.add(intercept.name)
        if used == parameters and input_attr != response:
            return Geometry((input_attr.name, response.name), epsilon=epsilon, ratio=intercept is None)
    return None


def _line(starts: list[tuple], steps: list[tuple], parameters: set[str]) -> Geometry | None:
    def unit(guard: Expr) -> bool:
        if not isinstance(guard, Cmp) or guard.op != "==" or guard.right != IntLit(1):
            return False
        refs = [_square(x) for x in _parts(guard.left, "+")]
        return len(refs) == 2 and all(isinstance(x, ParamRef) for x in refs) and {x.name for x in refs} == parameters

    if not all(len(guards) == 1 and unit(guards[0]) for _, guards in starts):
        return None
    geometry = None
    for node, guards in steps:
        if len(guards) != 1:
            return None
        guard = guards[0]
        if not isinstance(guard, Cmp) or guard.op != "==" or guard.right != IntLit(0):
            return None
        coefficients: dict[str, tuple[str, str]] = {}
        for term in _parts(guard.left, "+"):
            if not isinstance(term, BinOp) or term.op != "*" or not isinstance(term.left, ParamRef):
                return None
            delta = term.right
            if not isinstance(delta, BinOp) or delta.op != "-" or not isinstance(delta.left, AttrRef) or not isinstance(delta.right, RegRef):
                return None
            coefficients[term.left.name] = delta.left.name, delta.right.name
        if set(coefficients) != parameters:
            return None
        for attr, reg in coefficients.values():
            if any(u.reg == reg for u in node.updates):
                return None
            if any({u.reg: u.expr for u in start.updates}.get(reg) != AttrRef(attr) for start, _ in starts):
                return None
        first, second = sorted(coefficients)
        current = Geometry((coefficients[first][0], coefficients[second][0]), None)
        if geometry is not None and current != geometry:
            return None
        geometry = current
    return geometry


def analyze_geometry(auto: Automaton, split_conjuncts) -> Geometry | None:
    """Recognize complete guards whose parameter constraints hold at every vertex."""
    parameters = set(auto.parameters)
    if len(parameters) not in (1, 2):
        return None

    if any(collect_params(edge.pre_guard) for edge in auto.edge_transitions):
        return None
    if any(collect_params(update.expr)
           for transition in (*auto.node_transitions, *auto.edge_transitions)
           for update in transition.updates):
        return None

    def parameter_guards(node):
        return [g for g in split_conjuncts(node.pre_guard) if collect_params(g)]

    starts = [(node, parameter_guards(node)) for node in auto.start_transitions]
    steps = [(step.node, parameter_guards(step.node)) for step in auto.step_transitions]
    geometry = None
    for _, guards in starts + steps:
        current = _disk(guards[0], parameters) if len(guards) == 1 else _trend(guards, parameters)
        if current is None or (geometry is not None and geometry != current):
            break
        geometry = current
    else:
        return geometry
    return _line(starts, steps, parameters) if len(parameters) == 2 else None
