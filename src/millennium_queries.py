"""Existential D1-D12 translations of MillenniumDB query_suite.py.

Each path alternative carries its *syntactic* formula slot. Registers are
substituted after assignment and shared existential parameters are eliminated.
The generated branches allow repeated vertices/edges and return one witness.
The default has no hop limit. Explicit finite bounds select the test expander.
"""
from __future__ import annotations

import importlib.util
import itertools
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MILLENNIUM_ROOT = Path(os.environ.get('MILLENNIUM_ROOT', str(PROJECT_ROOT.parent / 'MillenniumDB')))
SOURCE = Path(
    os.environ.get(
        'MILLENNIUM_QUERY_SUITE',
        str(MILLENNIUM_ROOT / 'evaluation' / 'query_suite.py'),
    )
)
FAMILIES = {'lra': ('D1', 'D2', 'D3'), 'lia': ('D4', 'D5', 'D6'),
            'nra': ('D7', 'D8', 'D9'), 'nia': ('D10', 'D11', 'D12')}
ALIASES = {'soc-pokec': 'pokec', 'icij-paradise': 'paradise'}


def source_specs(path: Path = SOURCE):
    module_spec = importlib.util.spec_from_file_location('_cpq_millennium_source', path)
    if module_spec is None or module_spec.loader is None:
        raise ValueError(f'Cannot load source query suite: {path}')
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    return module.QUERY_SPECS


def family(constraint: str) -> str:
    for name, constraints in FAMILIES.items():
        if constraint in constraints:
            return name
    raise ValueError(f'Unknown constraint: {constraint}')


@dataclass(frozen=True)
class Step:
    edge: int
    slot: int


class UnsupportedUnboundedError(NotImplementedError):
    """A target cannot express the requested unbounded workload faithfully."""


def sequences(template: int, max_depth: int | None = None) -> list[tuple[Step, ...]]:
    """Expand the exact source expression; edge i also selects node label i."""
    if max_depth is None:
        if template not in (3, 7, 8, 9):
            raise UnsupportedUnboundedError('An infinite path language cannot be enumerated; use the unbounded query generator')
        max_depth = 3  # Intrinsic maximum of these star-free source templates.
    if not 0 <= max_depth <= 8:
        raise ValueError('max_depth must be between 0 and 8 (explicit bounded workload)')
    a, b, c = Step(1, 1), Step(2, 2), Step(3, 3)
    paths: list[tuple[Step, ...]] = []
    if template == 1:
        paths = [(Step(e, 1),) + (Step(3, 2),) * k
                 for e in (1, 2, 3) for k in range(max_depth)]
    elif template == 2:
        paths = [(a,) * k for k in range(max_depth + 1)]
    elif template == 3:
        paths = [(a, b, c)]
    elif template == 4:
        paths = [(a,) * k + (b,) for k in range(max_depth)]
    elif template == 5:
        paths = [p for k in range(max_depth + 1)
                 for p in itertools.product(tuple(Step(e, 1) for e in (1, 2, 3)), repeat=k)]
    elif template == 6:
        paths = [(a,) * k for k in range(1, max_depth + 1)]
    elif template == 7:
        paths = [tuple(s for s, take in zip((a, b, c), mask) if take)
                 for mask in itertools.product((False, True), repeat=3)]
    elif template == 8:
        paths = [(a, Step(e, 2)) for e in (2, 3)]
    elif template == 9:
        paths = [(a,) + ((b,) if take_b else ()) + ((c,) if take_c else ())
                 for take_b, take_c in itertools.product((False, True), repeat=2)]
    elif template == 10:
        paths = [(a,) + (b,) * k for k in range(max_depth)] + [(c,)]
    elif template == 11:
        paths = [((a,) if take else ()) + (b,) * k
                 for take in (False, True) for k in range(max_depth + 1)]
    elif template == 12:
        paths = [(a, b) + (c,) * k for k in range(max_depth + 1)]
    else:
        raise ValueError(f'Unknown template: {template}')
    return sorted(set(p for p in paths if len(p) <= max_depth),
                  key=lambda p: (len(p), tuple((s.edge, s.slot) for s in p)))


def _number(value) -> str:
    return format(value, '.15g')


def literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def graph_literal(value: str) -> str:
    escapes = {'\\': '\\\\', "'": "\\'", '\n': '\\n', '\r': '\\r', '\t': '\\t'}
    return "'" + ''.join(escapes.get(ch, ch) for ch in value) + "'"


def identifier(value: str, dialect: str) -> str:
    if dialect in ('gql', 'spanner') and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', value):
        return value
    quote = '"' if dialect in ('sql', 'sqlpgq') else '`'
    return quote + value.replace(quote, quote * 2) + quote


def predicates(spec, constraint: str, steps: tuple[Step, ...],
               xs: list[str], ys: list[str], *, profile='complex',
               register_semantics='source', dialect='sql') -> list[str]:
    """Return quantifier-free predicates; xs/ys name raw attribute values."""
    arith = family(constraint)
    integer = arith in ('lia', 'nia')
    if profile not in ('simple', 'complex'):
        raise ValueError('profile must be simple or complex')
    if register_semantics not in ('source', 'intended'):
        raise ValueError('register_semantics must be source or intended')
    if len(xs) != len(steps) + 1 or len(ys) != len(xs):
        raise ValueError('One attribute expression is required for each path node')
    scale = 1000 if integer and spec.name == 'telecom' else 1
    two_d, scalar, gap, span = (_number(v * scale) for v in
        (spec.two_d_threshold, spec.scalar_threshold, spec.end_gap, spec.range_threshold))

    def reg(x):
        if integer or register_semantics == 'intended':
            return x
        if dialect == 'spanner':
            return f'CAST({x} AS INT64)'
        if dialect == 'gql':
            # GraphLite's INTEGER cast truncates toward zero (checked with
            # +/-1.7). Compact casts avoid its lexer guard on long CASE chains.
            return f'CAST({x} AS INTEGER)'
        return f'(CASE WHEN {x} >= 0 THEN floor({x}) ELSE ceil({x}) END)'

    terms = [f'{x} IS NOT NULL' for x in xs]
    # INT attributes must really be integer-valued; never silently run on x10
    # or floating bundles. Dataset scale is additionally checked by the runner.
    if integer:
        terms += [f'{x} = floor({x})' for x in xs]
    need_start_y = (
        constraint in ('D1', 'D2', 'D5', 'D7', 'D9', 'D12')
        or (constraint == 'D8' and profile == 'complex')
    )
    need_step_y = constraint in ('D1', 'D2', 'D5', 'D7', 'D8', 'D12')
    y_indices = (
        ([0] if need_start_y and ys else [])
        + (list(range(1, len(ys))) if need_step_y else [])
    )
    terms += [f'{ys[i]} IS NOT NULL' for i in y_indices]
    if integer:
        terms += [f'{ys[i]} = floor({ys[i]})' for i in y_indices]

    def even(x, target_dialect=dialect):
        # Avoid integer division and retain exact parity for negative integers.
        return f'MOD({x}, 2) = 0' if target_dialect == "spanner" else f'({x} % 2) = 0'

    def product_nonpositive(x, y):
        # Sign comparison avoids overflowing fixed-width integer products.
        return f'(({x} <= 0 AND {y} >= 0) OR ({x} >= 0 AND {y} <= 0))'

    if constraint == 'D1':
        # Transform the common L1 ball center into independent u=x+y, v=x-y
        # interval intersections. In REAL arithmetic, pairwise interval overlap
        # is necessary and sufficient for the entire family.
        point_indices = range(len(xs)) if profile == 'simple' else range(1, len(xs))
        for sign in ('+', '-'):
            uv = [f'({xs[i]} {sign} {ys[i]})' for i in point_indices]
            terms += [f'abs({u} - {v}) <= 2 * {two_d}'
                      for u, v in itertools.combinations(uv, 2)]
        if profile == 'complex':
            terms += [f'abs({xs[i]} - {xs[0]}) + abs({ys[i]} - {ys[0]}) <= {span}'
                      for i in range(1, len(xs))]
    elif constraint == 'D2':
        sx, sy = reg(xs[0]), reg(ys[0])
        for x, y in zip(xs[1:], ys[1:]):
            terms += [f'{x} <> {sx}', f'abs({x} - {sx}) + abs({y} - {sy}) <= {two_d}']
            if profile == 'complex':
                terms += [f'abs({x} - {sx}) <= {span}',
                          f'abs({y} - {sy}) <= {span}']
    elif constraint == 'D3':
        values = xs if profile == 'simple' else xs[1:]
        lowers = [f'({x} - {scalar})' for x in values]
        uppers = [f'({x} + {scalar})' for x in values]
        if profile == 'complex':
            terms += [f'abs({x} - {xs[0]}) <= {span}' for x in values]
        uppers += [f'({xs[i]} - {gap})' for i, s in enumerate(steps, 1) if s.slot >= 3]
        terms += [f'{lo} <= {hi}' for lo in lowers for hi in uppers]
    elif constraint == 'D4':
        base = reg(xs[0])
        deltas = []
        for i, _step in enumerate(steps, 1):
            current_raw = xs[i]
            current = reg(current_raw)
            # query_suite uses the same rolling ??old/??cur registers for
            # every consuming atom; slot boundaries do not reset them.
            previous = reg(xs[i - 1])
            terms += [f'abs({current} - {previous}) <= {span}',
                      f'abs({current} - {base}) <= {span}']
            if profile == 'complex':
                terms.append(f'{current} >= {previous}')
            deltas.append(f'abs({current} - {previous})')
        if xs[1:]:
            endpoint = reg(xs[-1])
            # x must be at least 1, dominate every step, and satisfy
            # 1 <= x <= span and 2 * x <= endpoint gap.
            # Since all D4 values are integral, eliminating x is exact.
            terms += [f'1 <= {span}', f'2 <= abs({endpoint} - {base})']
            terms += [f'2 * {delta} <= abs({endpoint} - {base})'
                      for delta in deltas]
    elif constraint == 'D5':
        diffs = [f'({x} - {y})' for x, y in zip(xs, ys)]
        step_terms = [f'abs({diffs[i]} - {diffs[i-1]}) <= {scalar}'
                      for i in range(1, len(diffs))]
        if profile == 'complex':
            step_terms += [f'{diffs[i]} >= {diffs[0]}' for i in range(1, len(diffs))]
        # x is a shared integer parameter. Enumerating its finite domain keeps
        # this translation portable across Cypher, GQL, SQL/PGQ and Spanner.
        # Candidate boundaries suffice for a conjunction of integer interval
        # constraints and avoid expanding telecom's scaled range (which can
        # be 100,000) into a giant query.
        center_candidates = ['1', str(span)]
        center_candidates += [f'({d} - {span})' for d in diffs]
        center_candidates += [f'({d} + {span})' for d in diffs]
        if diffs:
            center_candidates += [f'({diffs[-1]} - {gap})',
                                  f'({diffs[-1]} + {gap})']
        choices = []
        for center in dict.fromkeys(center_candidates):
            guards = list(step_terms)
            guards += [f'{center} >= 1', f'{center} <= {span}']
            guards += [f'abs({d} - {center}) <= {span}' for d in diffs]
            if diffs:
                guards.append(f'abs({diffs[-1]} - {center}) >= {gap}')
            choices.append('(' + ' AND '.join(guards or ['TRUE']) + ')')
        terms.append('(' + ' OR '.join(choices) + ')')
    elif constraint == 'D6':
        # Eliminate the existential integer target for each fixed crossing.
        # Monotonicity makes its feasible values an interval, avoiding the
        # large target-boundary expansion that exceeds Omni's function limit.
        choices = []
        if profile == 'complex':
            for cur in xs[1:]:
                terms.append(f'abs({cur} - {xs[0]}) <= {span}')
        for cross in range(1, len(xs)):
            guards = []
            for i in range(1, len(xs)):
                cur, old = xs[i], xs[i - 1]
                if i <= cross:
                    guards.append(f'{old} <= {cur}')
                else:
                    guards.append(f'{cur} <= {old}')
            old = xs[cross - 1]
            cur = xs[cross]
            last = xs[-1]
            lowers = ['1', old, f'{cur} - {gap}', f'{last} - {gap}']
            uppers = [span, cur, last]
            # max(lowers) <= min(uppers) is equivalent to every lower
            # being <= every upper. Pairwise comparisons are portable across
            # Cypher, GQL, SQL/PGQ and Spanner, and avoid dialect-specific
            # aggregate/scalar functions in finite branches.
            guards.extend(f'{lower} <= {upper}'
                          for lower in lowers for upper in uppers)
            choices.append('(' + ' AND '.join(guards) + ')')
        terms.append('(' + ' OR '.join(choices or ['FALSE']) + ')')
    else:
        r0, r1 = reg(xs[0]), reg(ys[0])
        # g and t have no magnitude/sign restriction in the source. On a
        # finite path only zero coefficients leave a nonlinear restriction.
        if constraint == 'D8':
            terms += [f'({r0} <> 0 OR {product_nonpositive(x, y)})' for x, y in zip(xs[1:], ys[1:])]
        elif constraint == 'D9':
            terms += [f'({r1} <> 0 OR {x} = {r0})' for x in xs[1:]]
        elif constraint == 'D12':
            terms += [f'({r0} <> 0 OR {r1} <> 0 OR {product_nonpositive(x, y)})'
                      for x, y in zip(xs[1:], ys[1:])]
        if profile == 'complex' and constraint != 'D11':
            for values in ([xs, ys] if constraint in ('D7', 'D8', 'D12') else [xs]):
                registers = [reg(values[0])] * 4
                for i, step in enumerate(steps, 1):
                    slot = step.slot
                    if slot <= 3:
                        registers[slot] = reg(values[i])
                        left, right = registers[slot], registers[slot - 1]
                    else:
                        left, right = values[i], registers[3]
                    terms += [f'{left} >= {right}', f'{left} - {registers[0]} <= {span}']
    return terms


def graph_branch(spec, constraint, steps, *, start_id=None, dialect='cypher',
                 profile='complex', register_semantics='source') -> str:
    if dialect not in ('cypher', 'gql', 'spanner'):
        raise ValueError('Expected cypher, gql, or spanner')
    q = lambda s: identifier(s, dialect)
    labels = [spec.node_labels[0]] + [spec.node_labels[s.edge] for s in steps]
    # Separate MATCH clauses allow an edge to be revisited across hops in
    # Neo4j 5 (one multi-edge MATCH otherwise enforces relationship uniqueness).
    matches = [f'MATCH (n0:{q(labels[0])})']
    for i, s in enumerate(steps, 1):
        matches.append(f'MATCH (n{i-1})-[:{q(spec.edge_labels[s.edge-1].lstrip(":"))}]->(n{i}:{q(labels[i])})')
    if dialect == 'gql':
        # GraphLite 0.0.1 supports a single MATCH clause. It does not need
        # explicit node-inequality filters; repeated nodes remain permitted.
        # Keep node-label tests in WHERE. Long labelled chains otherwise
        # select GraphLite's unimplemented NodeIndexScan physical operator.
        pattern = '(n0)'
        for i, s in enumerate(steps, 1):
            pattern += f'-[:{q(spec.edge_labels[s.edge-1].lstrip(":"))}]->(n{i})'
        matches = ['MATCH ' + pattern]
    xs = [f'n{i}.x' if dialect == "spanner" else f'n{i}.{q(spec.attr1)}' for i in range(len(labels))]
    ys = [f'n{i}.y' if dialect == "spanner" else f'n{i}.{q(spec.attr2)}' for i in range(len(labels))]
    where = predicates(spec, constraint, steps, xs, ys, profile=profile,
                       register_semantics=register_semantics, dialect=dialect)
    if dialect == 'gql':
        where = [f'{graph_literal(label)} IN labels(n{i})' for i, label in enumerate(labels)] + where
    if dialect == 'spanner':
        pattern = '(n0)'
        for i, _step in enumerate(steps, 1):
            pattern += f'-[e{i}]->(n{i})'
        matches = ['MATCH ' + pattern]
        where = [
            f"n{i}.label = {literal(label.lower())}"
            for i, label in enumerate(labels)
        ] + where
        where += [
            f"e{i}.kind = {literal(spec.edge_labels[step.edge - 1].lstrip(':').lower())}"
            for i, step in enumerate(steps, 1)
        ]
    start = (
        '@start_id' if dialect == 'spanner' and start_id is None
        else '$start_id' if start_id is None
        else literal(str(start_id)) if dialect == 'spanner'
        else graph_literal(str(start_id))
    )
    # Put filtering after all matches, where every variable is in scope.
    where.insert(0, f'n0.{q("qm_id")} = {start}')
    prefix = 'GRAPH cpq_graph\n' if dialect == 'spanner' else ''
    return prefix + '\n'.join(matches) + '\nWHERE ' + '\n  AND '.join(where) + '\nRETURN 1 AS hit\nLIMIT 1'


def sql_branch(spec, constraint, steps, *, start_id=None, dialect='sql',
               profile='complex', register_semantics='source', graph='cpq_graph') -> str:
    """SQL uses normalized cpq_nodes/cpq_edges; sqlpgq uses native GRAPH_TABLE.

    cpq_nodes: id BIGINT, qm_id VARCHAR, labels VARCHAR (|Label|), x, y.
    cpq_edges: id BIGINT, src BIGINT, dst BIGINT, kind VARCHAR.
    """
    if dialect not in ('sql', 'sqlpgq'):
        raise ValueError('Expected sql or sqlpgq')
    n = len(steps) + 1
    labels = [spec.node_labels[0]] + [spec.node_labels[s.edge] for s in steps]
    start = '?' if start_id is None else literal(str(start_id))
    if dialect == 'sqlpgq':
        pattern = '(n0:cpq_nodes)' + ''.join(f'-[e{i}:cpq_edges]->(n{i}:cpq_nodes)' for i in range(1, n))
        columns = ['n0.qm_id AS start_qm_id']
        for i in range(n):
            columns += [f'n{i}.x AS x{i}', f'n{i}.y AS y{i}', f'n{i}.labels AS labels{i}']
        columns += [f'e{i}.kind AS kind{i}' for i in range(1, n)]
        from_sql = f'GRAPH_TABLE ({identifier(graph, dialect)} MATCH {pattern} COLUMNS ({", ".join(columns)})) p'
        xs, ys = [f'p.x{i}' for i in range(n)], [f'p.y{i}' for i in range(n)]
        label_refs, edge_refs = [f'p.labels{i}' for i in range(n)], [f'p.kind{i}' for i in range(1, n)]
        start_ref = 'p.start_qm_id'
    else:
        from_sql = 'cpq_nodes n0'
        for i in range(1, n):
            from_sql += f' JOIN cpq_edges e{i} ON e{i}.src = n{i-1}.id JOIN cpq_nodes n{i} ON n{i}.id = e{i}.dst'
        xs, ys = [f'n{i}.x' for i in range(n)], [f'n{i}.y' for i in range(n)]
        label_refs, edge_refs = [f'n{i}.labels' for i in range(n)], [f'e{i}.kind' for i in range(1, n)]
        start_ref = 'n0.qm_id'
    where = [f'{start_ref} = {start}']
    where += [f'strpos({ref}, {literal("|" + label + "|")}) > 0' for ref, label in zip(label_refs, labels)]
    where += [f'{ref} = {literal(spec.edge_labels[s.edge - 1].lstrip(":"))}' for ref, s in zip(edge_refs, steps)]
    where += predicates(spec, constraint, steps, xs, ys, profile=profile,
                        register_semantics=register_semantics, dialect=dialect)
    return f'SELECT 1 AS hit FROM {from_sql}\nWHERE ' + '\n  AND '.join(where) + '\nLIMIT 1'


def branches(spec, constraint, template, *, dialect, max_depth=None, start_id=None,
             profile='complex', register_semantics='source', spanner_max_hops=100) -> list[str]:
    if max_depth is None:
        kwargs = dict(start_id=start_id, profile=profile, register_semantics=register_semantics)
        if dialect == 'spanner':
            kwargs['max_hops'] = spanner_max_hops
        if dialect in ('sql', 'sqlpgq'):
            from millennium_unbounded_sql import unbounded_sql
            return unbounded_sql(spec, constraint, template, dialect=dialect, **kwargs)
        if dialect == 'cypher':
            from millennium_unbounded_cypher import unbounded_cypher
            return unbounded_cypher(spec, constraint, template, **kwargs)
        if dialect == 'spanner':
            # Star-free source expressions are finite; compile them as ordinary WALK branches.
            if template in (3, 7, 8, 9):
                return [graph_branch(spec, constraint, path, dialect=dialect,
                                     start_id=start_id, profile=profile,
                                     register_semantics=register_semantics)
                        for path in sequences(template, None)]
            from millennium_unbounded_spanner import unbounded_spanner
            return unbounded_spanner(spec, constraint, template, **kwargs)
        if dialect == 'gql' and template not in (3, 7, 8, 9):
            raise UnsupportedUnboundedError('GQL unbounded constrained paths are not supported by this adapter; no finite hop limit has been substituted. Use --max-depth only for an explicitly bounded test.')
    builder = graph_branch if dialect in ('cypher', 'gql', 'spanner') else sql_branch
    return [builder(spec, constraint, path, dialect=dialect, start_id=start_id,
                    profile=profile, register_semantics=register_semantics)
            for path in sequences(template, max_depth)]


PROPERTY_GRAPH_DDL = '''CREATE PROPERTY GRAPH cpq_graph
VERTEX TABLES (cpq_nodes)
EDGE TABLES (cpq_edges SOURCE KEY (src) REFERENCES cpq_nodes (id)
                       DESTINATION KEY (dst) REFERENCES cpq_nodes (id))'''
