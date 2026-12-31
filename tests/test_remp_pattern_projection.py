"""Audit the structural projection of emitted benchmark queries, independently of hits.

For the flat Q1..Q12 grammar, distribute finite choices, and represent every
repeated unit symbolically by its complete set of (direction, edge, vertex)
alternatives and upper bound. Never enumerate a sample of path lengths.
"""
from dataclasses import replace
from pathlib import Path
import re
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from remp.ast import Alt, EdgeAtom, NodeAtom, Repeat, Seq
from remp.automaton import compile_automaton
from remp.benchmark import _load_query_suite, build_source_remp, compile_benchmark_remp
from remp.parser import parse_remp


def _append(paths, alternatives, lo, hi):
    assert alternatives and lo in (0, 1)
    # A union inside a loop must stay inside the loop, e.g. (a|b)+ != a+|b+.
    units = alternatives if hi == 1 else {((frozenset(alternatives), hi),)}
    return {path + unit for path in paths for unit in units} | (paths if lo == 0 else set())


def _source(pattern, cap):
    """Expand only finite choices directly from the source AST, ignoring data."""
    normalize = str.lower if cap else str
    if isinstance(pattern, NodeAtom):
        return {(normalize(pattern.label),)}
    if isinstance(pattern, EdgeAtom):
        return {(pattern.inverse, normalize(pattern.label.lstrip(":")))}
    if isinstance(pattern, Seq):
        paths = {()}
        for item in pattern.items:
            paths = {a + b for a in paths for b in _source(item, cap)}
        return paths
    if isinstance(pattern, Alt):
        return set().union(*(_source(branch, cap) for branch in pattern.branches))
    assert isinstance(pattern, Repeat)
    steps = _source(pattern.body, cap)
    assert all(len(step) == 3 for step in steps)
    return _append({()}, steps, pattern.min_reps, pattern.max_reps or cap)


def _paths(start, segments):
    paths = {(start,)}
    for alternatives, lo, hi in segments:
        paths = _append(paths, alternatives, lo, hi)
    return paths


def _direction(left, right, override):
    if left == "<-" or right == "->":
        assert not override and (left, right) in (("<-", "-"), ("-", "->"))
        return left == "<-"
    assert override in ("startNode", "endNode", "src", "dst")
    return override in ("startNode", "src")


def _cypher(branch):
    start = re.search(r"MATCH \(n0:`(\w+)`\)", branch)[1]
    segments = []
    matches = [line for line in branch.splitlines() if line.startswith("MATCH ") and "[" in line]
    for i, line in enumerate(matches):
        left, types, right = re.search(r"(<?-)\[:([^\]]+)\](->?)", line).groups()
        kinds = set(re.findall(r"`(\w+)`", types))
        q = re.search(r"\*(\d+)\.\.(\d*)", types) or re.search(r"\{(\d+),(\d*)\}", line)
        lo, hi = (int(q[1]), int(q[2]) if q[2] else None) if q else (1, 1)
        if line.startswith("MATCH p"):
            assert line.startswith(f"MATCH p{i}=(" + ("n0" if i == 0 else f"end{i}") + ")")
            assert line.endswith(f"(end{i+1})")
            rel = re.escape(f"relationships(p{i})[j - 1]")
            node = re.escape(f"nodes(p{i})[j]")
            pairs = re.findall(rf"type\({rel}\) = '(\w+)' AND '(\w+)' IN labels\({node}\)"
                               rf"(?: AND (startNode|endNode)\({rel}\) = {node})?", branch)
            steps = {(_direction(left, right, direction), edge, label) for edge, label, direction in pairs}
            bound = re.search(r"geom_to:`(\w+)`", line)
            if bound:
                assert {step[2] for step in steps} == {bound[1]}
        else:
            assert line.startswith(f"MATCH (n{i})")
            label = re.search(rf"\(n{i+1}:`(\w+)`\)$", line)[1]
            steps = {(_direction(left, right, None), edge, label) for edge in kinds}
        assert kinds == {step[1] for step in steps}
        segments.append((steps, lo, hi))
    return _paths(start, segments)


def _spanner(branch):
    match, = [line for line in branch.splitlines() if line.startswith("MATCH ANY ")]
    # Normalize the token membership test used for packed labels on ICIJ.
    match = re.sub(r"STRPOS\(CONCAT\(':', ([\w\[\]()]+)\.label, ':'\), ':(\w+):'\) > 0",
                   r"\1.label = '\2'", match)
    start = re.search(r"\bs.label = '(\w+)'", match)[1]
    links = re.findall(r"(<?-)\[(e\d+)( WHERE [^\]]+)?\](->?)\((\w+)", match)
    segments = []
    for i, (left, edge, local, right, node) in enumerate(links):
        assert edge == f"e{i}"
        end = "t" if i + 1 == len(links) else f"m{i+1}"
        if node == f"v{i}":
            lo, hi = map(int, re.search(rf"\{{(\d+),(\d+)\}}\({end}\)", match).groups())
            suffix = "[SAFE_OFFSET(i)]"
        else:
            assert node == end
            lo, hi, suffix = 1, 1, ""
        e, v = re.escape(edge + suffix), re.escape(node + suffix)
        pairs = re.findall(rf"\({e}\.kind = '(\w+)' AND {v}\.label = '(\w+)'"
                           rf"(?: AND {e}\.(src|dst) = {v}\.id)?\)", match)
        if suffix and not pairs:
            kind = re.search(rf"ARRAY_FILTER\({edge}, x -> x.kind <> '(\w+)'", match)[1]
            label = re.search(rf"ARRAY_FILTER\({node}, x -> NOT \(x.label = '(\w+)'", match)[1]
            pairs = [(kind, label, "")]
        steps = {(_direction(left, right, direction), kind, label) for kind, label, direction in pairs}
        if local:
            assert set(re.findall(r"'(\w+)'", local)) == {step[1] for step in steps}
            assert set(re.findall(rf"\b{node}\.label = '(\w+)'", match)) == {step[2] for step in steps}
        segments.append((steps, lo, hi))
    assert len(links) == match.count("-[e")
    return _paths(start, segments)


def _duck(pattern, sql):
    """Check the concrete recursive relation, including outgoing edges of final states."""
    auto = compile_automaton(pattern)
    assert "w.state NOT IN" not in sql and "w.start_id NOT IN" not in sql
    assert "JOIN automaton a ON a.source_state = w.state" in sql
    assert "e.src = w.node_id AND e.kind = a.kind AND e.inverse = a.inverse" in sql
    assert "JOIN cpq_nodes n ON n.id = e.dst" in sql and "n.id, a.target_state" in sql
    assert "a.target_label = '' OR strpos(" in sql
    for start in auto.start_transitions:
        assert f"n.id, {start.dst}::INTEGER" in sql and f"'|{start.label}|'" in sql
    rows = re.findall(r"\((\d+), (\d+), '(\w+)', '\|(\w+)\|', \d+, (TRUE|FALSE)\)", sql)
    assert {(int(a), int(b), k, n, inv == "TRUE") for a, b, k, n, inv in rows} == {
        (t.src, t.dst, t.edge.label.lstrip(":"), t.node.label, t.edge.inverse)
        for t in auto.step_transitions
    }
    assert ("SELECT dst AS src, src AS dst, kind, TRUE AS inverse" in sql) == any(
        t.edge.inverse for t in auto.step_transitions)
    assert ("SELECT src, dst, kind, FALSE AS inverse" in sql) == any(
        not t.edge.inverse for t in auto.step_transitions)
    accept, = re.findall(r"WHERE (?:w\.)?state IN \(([\d, ]+)\)", sql)
    assert set(map(int, accept.split(","))) == auto.accept_states


def _audit(pattern, target, tr):
    query, = tr.queries
    if target == "sqlpgq":
        _duck(pattern, query)
        return
    assert query.count("LIMIT 1") == 1 and query.endswith("LIMIT 1")
    project = _spanner if target == "spanner" else _cypher
    actual = set().union(*(project(branch) for branch in query.split("\nUNION ALL\n")))
    cap = 100 if target == "spanner" else None
    assert actual == _source(pattern, cap), (target, tr.source_sha256)
    assert tr.bounded_max_hops == (cap if compile_automaton(pattern).has_unbounded_loop else None)


SUITE = _load_query_suite()
VARIANTS = (*SUITE.CONSTRAINT_NAMES, *SUITE.NRA_EXTENSION_CONSTRAINTS, "new-D7", "new-D8", "new-D9")


@pytest.mark.parametrize("dataset", SUITE.QUERY_SPECS)
@pytest.mark.parametrize("variant", VARIANTS)
def test_all_remp_patterns(dataset, variant):
    spec = SUITE.QUERY_SPECS[dataset]
    proposal = variant.startswith("new-")
    options = dict(nra_proposal=True, center_radius="25", trend_epsilon="25") if proposal else {}
    for profile in SUITE.QUERY_PROFILES:
        for shape in range(1, 13):
            source = build_source_remp(spec, variant.removeprefix("new-"), shape,
                                       profile=profile, start_node="?from", **options)
            pattern = parse_remp(source).pattern
            for target in ("spanner", "cypher", "sqlpgq"):
                tr = compile_benchmark_remp(source, target, spec=spec)
                _audit(pattern, target, tr)
            if proposal:
                _audit(pattern, "sqlpgq", compile_benchmark_remp(source, "sqlpgq", spec=spec, batch_starts=True))


@pytest.mark.parametrize("target,shape,original,wrong", [
    ("spanner", 6, "{1,100}", "{1,1}"),
    ("spanner", 4, "'favorite'", "'follow'"),
    ("cypher", 12, "*0..", ""),
    ("cypher", 6, "]->", "]-"),
    ("sqlpgq", 2, "JOIN automaton a ON", "JOIN automaton a ON w.state NOT IN (1) AND"),
])
def test_projection_rejects_counterexamples(target, shape, original, wrong):
    spec = SUITE.QUERY_SPECS["pokec"]
    source = build_source_remp(spec, "D7", shape, nra_proposal=True, center_radius="25")
    tr = compile_benchmark_remp(source, target, spec=spec)
    query, = tr.queries
    assert original in query
    broken = replace(tr, queries=(query.replace(original, wrong),))
    with pytest.raises(AssertionError):
        _audit(parse_remp(source).pattern, target, broken)
