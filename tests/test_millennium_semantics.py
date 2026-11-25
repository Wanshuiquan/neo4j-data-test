"""Executable finite-path oracle checks for MillenniumDB D1-D12 SQL translation.

This test compares DuckDB query results with an independent exact oracle.  It
uses every distinct bounded slot sequence (not merely the first expansion),
and includes register truncation/zero-coefficient boundary cases.
"""
from __future__ import annotations

import itertools
import sys
from fractions import Fraction as F
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from millennium_queries import Step, FAMILIES, sequences, source_specs, sql_branch


def _trunc(x: F) -> F:
    return F(int(x))


def _reg(x: F, real: bool) -> F:
    return _trunc(x) if real else x


def _mono(xs, slots, real, span=F(100)):
    regs = [_reg(xs[0], real)] * 4
    for i, slot in enumerate(slots, 1):
        current = _reg(xs[i], real)
        if slot <= 3:
            regs[slot] = current
            left, right = regs[slot], regs[slot - 1]
        else:
            left, right = xs[i], regs[3]
        if left < right or left - regs[0] > span:
            return False
    return True


def source_exists(name, pts, profile, real):
    """Exact finite-path existential semantics, independent of SQL text."""
    xs = [a for _, a, _ in pts]
    ys = [b for _, _, b in pts]
    slots = [slot for slot, _, _ in pts[1:]]
    if name == "D1":
        points = list(zip(xs, ys)) if profile == "simple" else list(zip(xs[1:], ys[1:]))
        if not points:
            return True
        ball = all(max(x + sign * y for x, y in points) - min(x + sign * y for x, y in points) <= 200
                   for sign in (1, -1))
        drift = profile != "complex" or all(abs(x - xs[0]) + abs(y - ys[0]) <= 100
                                             for x, y in points)
        return ball and drift
    if name == "D2":
        sx, sy = _reg(xs[0], real), _reg(ys[0], real)
        for x, y in zip(xs[1:], ys[1:]):
            if not (x != sx and abs(x - sx) + abs(y - sy) <= 100):
                return False
            if profile == "complex" and (abs(x - sx) > 100 or abs(y - sy) > 100):
                return False
        return True
    if name == "D3":
        points = xs if profile == "simple" else xs[1:]
        if not points:
            return True
        lo, hi = max(x - 15 for x in points), min(x + 15 for x in points)
        if profile == "complex" and any(abs(x - xs[0]) > 100 for x in points):
            return False
        for slot, x in zip(slots, xs[1:]):
            if slot >= 3:
                hi = min(hi, x - 100)
        return lo <= hi
    if name == "D4":
        if not xs[1:]:
            return True
        base = _reg(xs[0], real)
        for bound in range(1, 101):
            if (all(abs(_reg(xs[i], real) - _reg(xs[i - 1], real)) <= bound
                    and abs(_reg(xs[i], real) - base) <= 100
                    and (profile != "complex" or _reg(xs[i], real) >= _reg(xs[i - 1], real))
                    for i in range(1, len(xs))) and xs[1:]
                    and abs(xs[-1] - base) >= 2 * bound):
                return True
        return False
    if name == "D5":
        diffs = [x - y for x, y in zip(xs, ys)]
        for center in range(1, 101):
            if (all(abs(d - center) <= 100 for d in diffs)
                    and all(abs(diffs[i] - diffs[i - 1]) <= 15 for i in range(1, len(diffs)))
                    and (profile != "complex" or all(d >= diffs[0] for d in diffs[1:]))
                    and diffs and abs(diffs[-1] - center) >= 100):
                return True
        return False
    if name == "D6":
        base = xs[0]
        for target in range(1, 101):
            for cross in range(1, len(xs)):
                ok = True
                for i in range(1, len(xs)):
                    cur, old = xs[i], xs[i - 1]
                    if profile == "complex" and abs(cur - base) > 100:
                        ok = False
                    if i < cross:
                        ok &= cur <= target and old <= cur
                    elif i == cross:
                        ok &= old <= target <= cur and cur - target <= 100
                    else:
                        ok &= cur >= target and cur <= old
                ok &= abs(xs[-1] - target) <= 100
                if ok:
                    return True
        return False
    # The free nonlinear parameters are unrestricted.  For nonzero
    # coefficients, sufficiently large parameters always satisfy a finite
    # path; only zero coefficients leave a constraint.  Monotonic guards are
    # checked independently with assignment-before-guard truncation.
    if name == "D8" and _reg(xs[0], real) == 0:
        nonlinear = all(x * y <= 0 for x, y in zip(xs[1:], ys[1:]))
    elif name == "D9" and _reg(ys[0], real) == 0:
        nonlinear = all(x == _reg(xs[0], real) for x in xs[1:])
    elif name == "D12" and _reg(xs[0], real) == 0 and _reg(ys[0], real) == 0:
        nonlinear = all(x * y <= 0 for x, y in zip(xs[1:], ys[1:]))
    else:
        nonlinear = True
    if not nonlinear:
        return False
    if profile != "complex" or name == "D11":
        return True
    if name in ("D7", "D8", "D12"):
        return _mono(xs, slots, real) and _mono(ys, slots, real)
    if name in ("D9", "D10"):
        return _mono(xs, slots, real)
    return True


def _fixture(con, spec, path, values):
    nodes = [(0, "s0", f"|{spec.node_labels[0]}|", float(values[0][0]), float(values[0][1]))]
    edges = []
    for i, (step, (x, y)) in enumerate(zip(path, values[1:]), 1):
        nodes.append((i, f"n{i}", f"|{spec.node_labels[step.edge]}|", float(x), float(y)))
        edges.append((i, i - 1, i, spec.edge_labels[step.edge - 1].lstrip(":")))
    con.execute("DELETE FROM cpq_nodes")
    con.execute("DELETE FROM cpq_edges")
    con.executemany("INSERT INTO cpq_nodes VALUES (?, ?, ?, ?, ?)", nodes)
    if edges:
        con.executemany("INSERT INTO cpq_edges VALUES (?, ?, ?, ?)", edges)


def _distinct_paths():
    return sorted({path for template in range(1, 13) for path in sequences(template, 4)},
                  key=lambda p: (len(p), tuple((s.edge, s.slot) for s in p)))


@pytest.fixture()
def db():
    con = duckdb.connect()
    con.execute("CREATE TABLE cpq_nodes(id BIGINT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
    con.execute("CREATE TABLE cpq_edges(id BIGINT, src BIGINT, dst BIGINT, kind VARCHAR)")
    yield con
    con.close()


def test_all_families_profiles_and_slot_sequences(db):
    spec = source_specs()["pokec"]
    paths = _distinct_paths()
    assert len(paths) >= 50
    for constraint in itertools.chain.from_iterable(FAMILIES.values()):
        real = constraint in {"D1", "D2", "D3", "D7", "D8", "D9"}
        for profile in ("simple", "complex"):
            for path in paths:
                # Deterministic mixed-sign fixtures exercise negative floor/
                # ceil truncation and each slot sequence.
                values = [(F("-0.7") if real else F(-7), F("0.7") if real else F(7))]
                for i, _ in enumerate(path, 1):
                    values.append((F(i * 3 - 5) + (F("0.65") if real else 0),
                                   F(i * 2 - 4) + (F("-0.65") if real else 0)))
                _fixture(db, spec, path, values)
                got = bool(db.execute(sql_branch(spec, constraint, path, start_id="s0",
                                                 profile=profile, register_semantics="source")).fetchone())
                pts = [(0, values[0][0], values[0][1])] + [
                    (step.slot, value[0], value[1]) for step, value in zip(path, values[1:])]
                assert got == source_exists(constraint, pts, profile, real), (constraint, profile, path)


@pytest.mark.parametrize("constraint,path,values,expected", [
    ("D1", (Step(1, 1), Step(2, 1)), [(0, 0), (300, 0), (300, 0)], False),
    ("D1", (Step(1, 1), Step(2, 1)), [(0, 0), (200, 0), (200, 0)], True),
    ("D3", (Step(1, 1),), [(0, 10), (10, 10)], True),
    ("D3", (Step(1, 3),), [(0, 10), (10, 10)], False),
    ("D4", (Step(1, 1), Step(1, 1)), [(10, 0), (20, 0), (15, 0)], False),
    ("D5", (Step(1, 1), Step(2, 3), Step(3, 3)), [(10, 0), (10, 0), (4, 0), (6, 0)], False),
    ("D6", (Step(1, 1), Step(2, 3)), [(-5, 0), (-4, 0), (-4, 0)], False),
    ("D9", (Step(1, 1),), [(0, 1), (2, 2)], True),
    ("D10", (Step(1, 1),), [(1, 0), (2, 0)], True),
    ("D7", (Step(1, 1),), [(F("0.7"), F("0.7")), (F("0.65"), F("0.65"))], True),
])
def test_semantic_boundaries(db, constraint, path, values, expected):
    spec = source_specs()["pokec"]
    _fixture(db, spec, path, values)
    profile = "complex" if constraint == "D7" else "simple"
    got = bool(db.execute(sql_branch(spec, constraint, path, start_id="s0",
                                     profile=profile, register_semantics="source")).fetchone())
    pts = [(0, F(str(values[0][0])), F(str(values[0][1])))] + [
        (step.slot, F(str(v[0])), F(str(v[1]))) for step, v in zip(path, values[1:])]
    assert got == expected == source_exists(constraint, pts, profile,
                                            constraint in {"D1", "D2", "D3", "D7", "D8", "D9", "D10"})


def test_removed_d13_is_rejected():
    spec = source_specs()["pokec"]
    with pytest.raises(ValueError, match="Unknown constraint"):
        sql_branch(spec, "D13", (Step(1, 1),), start_id="s0")
