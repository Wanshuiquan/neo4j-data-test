"""Verify NRA proposal guard recognition and parameter elimination."""
from fractions import Fraction
from itertools import combinations, product
from pathlib import Path
from random import Random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remp.automaton import compile_automaton
from remp.benchmark import _split_top_conjuncts, build_source_remp
from remp.geometry import Geometry, analyze_geometry
from remp.parser import parse_remp


def _analyze(source):
    ast = parse_remp(source)
    return analyze_geometry(compile_automaton(ast.pattern), _split_top_conjuncts)


def _source(template, shape=3, profile="simple"):
    return build_source_remp(
        "pokec", template, shape, profile=profile, nra_proposal=True,
        center_radius="25", trend_epsilon="25",
    )


def _bounded_slope(conditions):
    intervals = []
    for x, y, error in conditions:
        if x == 0:
            if abs(y) > error:
                return False
        else:
            intervals.append(sorted(((y - error) / x, (y + error) / x)))
    return not intervals or max(lo for lo, _ in intervals) <= min(hi for _, hi in intervals)


def _execute_predicate(predicates, **scope):
    return all(
        eval(predicate.replace("ABS", "abs").replace("<>", "!=")
             .replace(" OR ", " or ").replace(" AND ", " and "),
             {"__builtins__": {}, "abs": abs, "all": all, "range": range, **scope})
        for predicate in predicates
    )


class TestNraProposalGeometry(unittest.TestCase):
    def test_source_guards_are_recognized_at_every_position(self):
        expected = {"D7": ("disk", None), "D8": ("trend", Fraction(25)), "D9": ("ratio", Fraction(25))}
        for template, shape, profile in product(expected, range(1, 13), ("simple", "complex")):
            with self.subTest(template=template, shape=shape, profile=profile):
                geometry = _analyze(_source(template, shape, profile))
                self.assertEqual((geometry.kind, geometry.epsilon), expected[template])
                self.assertEqual(geometry.attributes, ("AGE", "completion_percentage"))

    def test_requires_matching_guards_including_the_start(self):
        for template in ("D8", "D9"):
            source = _source(template)
            for mutated in (
                source.replace("<= 25", "<= 26", 1),
                source.replace("<= 25", "< 25", 1),
                source.replace("<= 25", "<= 25.00000000000000000001", 1),
                source.replace("?u * AGE", "?w * AGE", 1),
            ):
                self.assertNotEqual(mutated, source)
                self.assertIsNone(_analyze(mutated))

    def test_parameter_use_on_edges_prevents_elimination(self):
        source = _source("D9").replace("(:Follow {true})", "(:Follow {?u <= 1})")
        self.assertIn("(:Follow {?u <= 1})", source)
        self.assertIsNone(_analyze(source))

    def test_emitted_predicates_agree_with_interval_feasibility(self):
        rng = Random(42)
        fixtures = [
            [(0, 0)], [(0, 3)], [(1, 0), (1, 2)], [(0, 0), (1, 2), (2, 0)],
            [(-2, -3), (1, 3), (0, 1)], [(1, 2), (2, 4), (3, 5)],
        ]
        fixtures += [
            [(rng.randrange(-5, 6), rng.randrange(-8, 9)) for _ in range(rng.randrange(1, 8))]
            for _ in range(250)
        ]
        for points, ratio, error in product(fixtures, (False, True), (Fraction(0), Fraction(2, 3), Fraction(1))):
            geometry = Geometry(("a", "b"), integer_arithmetic=True, epsilon=error, ratio=ratio)
            if ratio:
                conditions = [(x, y, error) for x, y in points]
            else:
                conditions = [(x - a, y - b, 2 * error) for (a, b), (x, y) in combinations(points, 2)]
            expected = _bounded_slope(conditions)
            fixed = geometry.predicates([(str(x), str(y)) for x, y in points])
            dynamic = geometry.path_predicate(
                "last", lambda i: (f"points[{i}][0]", f"points[{i}][1]"),
                lambda var, lower, upper, cond: f"all(({cond}) for {var} in range({lower}, {upper} + 1))",
            )
            self.assertEqual(_execute_predicate(fixed), expected, (points, ratio, error))
            self.assertEqual(
                _execute_predicate([dynamic], points=points, last=len(points) - 1),
                expected, (points, ratio, error),
            )


if __name__ == "__main__":
    unittest.main()
