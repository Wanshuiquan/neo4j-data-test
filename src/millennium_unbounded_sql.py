"""Unbounded source-walk existence using a finite-state recursive UNION.

No depth or visited-path column is carried. Register and interval endpoints
come from the finite graph, so duplicate states are eliminated to a fixed
point even on a cyclic negative instance. SQL/PGQ obtains adjacency through
native GRAPH_TABLE; the surrounding SQL recursion carries arithmetic state.
"""
from __future__ import annotations

from millennium_queries import family, literal, _number


def automaton(template):
    # transition: (from state, to state, source edge/target-label index, slot)
    cases = {
        1: ([(0, 1, e, 1) for e in (1, 2, 3)] + [(1, 1, 3, 2)], (1,)),
        2: ([(0, 0, 1, 1)], (0,)),
        3: ([(0, 1, 1, 1), (1, 2, 2, 2), (2, 3, 3, 3)], (3,)),
        4: ([(0, 0, 1, 1), (0, 1, 2, 2)], (1,)),
        5: ([(0, 0, e, 1) for e in (1, 2, 3)], (0,)),
        6: ([(0, 1, 1, 1), (1, 1, 1, 1)], (1,)),
        7: ([(0, 1, 1, 1), (0, 2, 2, 2), (0, 3, 3, 3),
             (1, 2, 2, 2), (1, 3, 3, 3), (2, 3, 3, 3)], (0, 1, 2, 3)),
        8: ([(0, 1, 1, 1), (1, 2, 2, 2), (1, 2, 3, 2)], (2,)),
        9: ([(0, 1, 1, 1), (1, 2, 2, 2), (1, 3, 3, 3), (2, 3, 3, 3)], (1, 2, 3)),
        10: ([(0, 1, 1, 1), (1, 1, 2, 2), (0, 2, 3, 3)], (1, 2)),
        11: ([(0, 1, 1, 1), (0, 2, 2, 2), (1, 2, 2, 2), (2, 2, 2, 2)], (0, 1, 2)),
        12: ([(0, 1, 1, 1), (1, 2, 2, 2), (2, 2, 3, 3)], (2,)),
    }
    if template not in cases:
        raise ValueError(f'Unknown template: {template}')
    return cases[template]


def unbounded_sql(spec, constraint, template, *, start_id=None, dialect='sql',
                  profile='complex', register_semantics='source'):
    family(constraint)  # also rejects the removed legacy D13 explicitly
    if dialect not in ('sql', 'sqlpgq'):
        raise ValueError('Expected sql or sqlpgq')
    if profile not in ('simple', 'complex') or register_semantics not in ('source', 'intended'):
        raise ValueError('Invalid profile or register semantics')
    integer = family(constraint) in ('lia', 'nia')
    typ = 'HUGEINT' if integer else 'DOUBLE'
    x, y = f'CAST(n.x AS {typ})', f'CAST(n.y AS {typ})'
    scale = 1000 if integer and spec.name == 'telecom' else 1
    two_d, scalar, gap, span = [_number(v * scale) for v in
        (spec.two_d_threshold, spec.scalar_threshold, spec.end_gap, spec.range_threshold)]
    reg = lambda value: value if integer or register_semantics == 'intended' else f'trunc({value})'
    rx, ry = reg(x), reg(y)
    initial, updated = {}, {}
    start_guard = ['n.x IS NOT NULL']
    step_guard = ['n.x IS NOT NULL']
    if integer:
        start_guard.append('n.x = trunc(n.x)')
        step_guard.append('n.x = trunc(n.x)')
    start_y = (
        constraint in ('D1', 'D2', 'D5', 'D7', 'D9', 'D12')
        or (constraint == 'D8' and profile == 'complex')
    )
    step_y = constraint in ('D1', 'D2', 'D5', 'D7', 'D8', 'D12')
    if start_y:
        start_guard.append('n.y IS NOT NULL')
        if integer:
            start_guard.append('n.y = trunc(n.y)')
    if step_y:
        step_guard.append('n.y IS NOT NULL')
        if integer:
            step_guard.append('n.y = trunc(n.y)')

    def state(name, first, next_value=None):
        initial[name] = first
        updated[name] = next_value if next_value is not None else f'w.{name}'

    def monotonic(axis, value, bound=True, increasing=True):
        current = reg(value)
        base, one, two = f'{axis}0', f'{axis}1', f'{axis}2'
        state(base, current)
        state(one, current, f'CASE WHEN a.slot = 1 THEN {current} ELSE w.{one} END')
        state(two, current, f'CASE WHEN a.slot = 2 THEN {current} ELSE w.{two} END')
        previous = f'(CASE a.slot WHEN 1 THEN w.{base} WHEN 2 THEN w.{one} ELSE w.{two} END)'
        step_guard.append(f'{current} {">=" if increasing else "<="} {previous}')
        if bound:
            step_guard.append(f'{current} - w.{base} <= {span}')

    if constraint == 'D1':
        if profile == 'complex':
            state('sx', rx)
            state('sy', ry)
        u, v = f'({x} + {y})', f'({x} - {y})'
        for axis, value in (('u', u), ('v', v)):
            if profile == 'complex':
                state(axis + 'lo', f'NULL::{typ}', f'CASE WHEN w.{axis}lo IS NULL THEN {value} ELSE least(w.{axis}lo, {value}) END')
                state(axis + 'hi', f'NULL::{typ}', f'CASE WHEN w.{axis}hi IS NULL THEN {value} ELSE greatest(w.{axis}hi, {value}) END')
                step_guard.append(f'abs({x} - w.sx) + abs({y} - w.sy) <= {span}')
            else:
                state(axis + 'lo', value, f'least(w.{axis}lo, {value})')
                state(axis + 'hi', value, f'greatest(w.{axis}hi, {value})')
            step_guard.append(f'({updated[axis + "hi"]} - {updated[axis + "lo"]} <= 2 * {two_d})')
    elif constraint == 'D2':
        state('sx', rx)
        state('sy', ry)
        step_guard += [f'{x} <> w.sx', f'abs({x} - w.sx) + abs({y} - w.sy) <= {two_d}']
        if profile == 'complex':
            step_guard += [f'abs({x} - w.sx) <= {span}', f'abs({y} - w.sy) <= {span}']
    elif constraint == 'D3':
        if profile == 'complex':
            state('sx', rx)
            state('seen', 'FALSE', 'TRUE')
            state('lo', f'NULL::{typ}', f'CASE WHEN NOT w.seen THEN {x} - {scalar} ELSE greatest(w.lo, {x} - {scalar}) END')
            state('hi', f'NULL::{typ}', f'CASE WHEN NOT w.seen THEN CASE WHEN a.slot >= 3 THEN least({x} + {scalar}, {x} - {gap}) ELSE {x} + {scalar} END ELSE least(w.hi, {x} + {scalar}, CASE WHEN a.slot = 3 THEN {x} - {gap} ELSE {x} + {scalar} END) END')
            step_guard.append(f'abs({x} - w.sx) <= {span}')
            step_guard.append(f'{updated["lo"]} <= {updated["hi"]}')
        else:
            state('lo', f'{x} - {scalar}', f'greatest(w.lo, {x} - {scalar})')
            state('hi', f'{x} + {scalar}', f'least(w.hi, {x} + {scalar}, CASE WHEN a.slot = 3 THEN {x} - {gap} ELSE {x} + {scalar} END)')
            step_guard.append(f'{updated["lo"]} <= {updated["hi"]}')
    elif constraint == 'D4':
        # D4 simple is not monotone. A global integer x exists iff
        # L=max(1,|delta|) <= U=min(R,floor(|last-base|/2)); every value is
        # also within R of the initial value. Complex additionally requires
        # the consuming values to be non-decreasing.
        previous = 'w.prev'
        state('r0', x)
        state('prev', x, x)
        state('dmax', f'0::{typ}', f'greatest(w.dmax, abs({x} - {previous}))')
        state('dlast', x, x)
        step_guard += [f'abs({x} - {previous}) <= {span}',
                       f'abs({x} - w.r0) <= {span}']
        if profile == 'complex':
            step_guard.append(f'{x} >= {previous}')
    elif constraint == 'D5':
        state('d0', f'({x} - {y})')
        state('dprev', f'({x} - {y})', f'({x} - {y})')
        state('dlo', f'greatest(1, ({x} - {y}) - {span})',
              f'greatest(w.dlo, ({x} - {y}) - {span})')
        state('dhi', f'least({span}, ({x} - {y}) + {span})',
              f'least(w.dhi, ({x} - {y}) + {span})')
        state('dlast', f'({x} - {y})', f'({x} - {y})')
        step_guard += [
            f'abs(({x} - {y}) - w.dprev) <= {scalar}',
            f'{updated["dlo"]} <= {updated["dhi"]}',
        ]
        if profile == 'complex':
            step_guard.append(f'({x} - {y}) >= w.d0')
    elif constraint == 'D6':
        # The finite branch generator expands the before/cross/after product.
        # The recursive SQL state retains a bounded target interval; unlike
        # the former implementation it has no parity or ``2*x`` surrogate.
        state('target_lo', f'1::{typ}', f'greatest(w.target_lo, {x} - {gap})')
        state('target_hi', f'{span}::{typ}', f'least(w.target_hi, {x} + {gap})')
        state('dlast', x, x)
        step_guard += [f'abs({x} - w.r0) <= {span}']
    else:
        if profile == 'complex' and constraint != 'D11':
            monotonic('x', x)
            if constraint in ('D7', 'D8', 'D12'):
                monotonic('y', y)
        if constraint in ('D8', 'D9', 'D12'):
            if 'x0' not in initial:
                state('x0', rx)
            if constraint in ('D9', 'D12') and 'y0' not in initial:
                state('y0', ry)
        nonpositive = f'(({x} <= 0 AND {y} >= 0) OR ({x} >= 0 AND {y} <= 0))'
        if constraint == 'D8':
            step_guard.append(f'(w.x0 <> 0 OR {nonpositive})')
        elif constraint == 'D9':
            step_guard.append(f'(w.y0 <> 0 OR {x} = w.x0)')
        elif constraint == 'D12':
            step_guard.append(f'(w.x0 <> 0 OR w.y0 <> 0 OR {nonpositive})')

    transitions, accepting = automaton(template)
    values = ',\n'.join(f'({s}, {t}, {literal(spec.edge_labels[e-1].lstrip(":"))}, '
                        f'{literal("|" + spec.node_labels[e] + "|")}, {slot})'
                        for s, t, e, slot in transitions)
    links = 'SELECT src, dst, kind FROM cpq_edges'
    prelude = ''
    if dialect == 'sqlpgq':
        # DuckPGQ 1.4.4 crashes when GRAPH_TABLE is nested in a recursive
        # WITH, even with AS MATERIALIZED. A separate statement avoids that
        # extension rewrite bug. This reserved table is session-local;
        # materialization is included in each query's measured runtime.
        prelude = '''CREATE OR REPLACE TEMP TABLE temp.main.cpq_millennium_adjacency AS
            SELECT src, dst, kind FROM GRAPH_TABLE (
            cpq_graph MATCH (s:cpq_nodes)-[e:cpq_edges]->(t:cpq_nodes)
            COLUMNS (s.id AS src, t.id AS dst, e.kind AS kind));
'''
        links = 'SELECT src, dst, kind FROM temp.main.cpq_millennium_adjacency'
    start = '?' if start_id is None else literal(str(start_id))
    start_guard += [f'n.qm_id = {start}', f'strpos(n.labels, {literal("|" + spec.node_labels[0] + "|")}) > 0']
    step_guard.insert(0, 'strpos(n.labels, a.target_label) > 0')
    if constraint == 'D6':
        # D6 needs a single existential center shared by one cross step. The
        # phase column chooses that step without enumerating integer targets.
        # phase 0 is the non-decreasing prefix, phase 1 the non-increasing
        # suffix; target_lo/target_hi carry the surviving center interval.
        d6_cols = ['node_id', 'state', 'phase', 'target_lo', 'target_hi', 'base', 'last']
        d6_first = ['n.id', '0::INTEGER', '0::INTEGER', f'1::{typ}', f'{span}::{typ}', x, x]
        join = '''FROM walk w
    JOIN automaton a ON a.source_state = w.state
    JOIN links e ON e.src = w.node_id AND e.kind = a.kind
    JOIN cpq_nodes n ON n.id = e.dst'''
        label = "strpos(n.labels, a.target_label) > 0"
        bound = f'abs({x} - w.base) <= {span}'
        prev = 'w.last'
        before = f'{x} >= {prev} AND {x} <= w.target_hi'
        cross = f'{prev} <= {x} AND greatest(w.target_lo, w.last, {x} - {gap}) <= least(w.target_hi, {x})'
        after = f'{x} <= w.last AND {x} >= w.target_lo'
        if profile == 'complex':
            before += f' AND {bound}'
            cross += f' AND {bound}'
            after += f' AND {bound}'
        d6_before = ["n.id", "a.target_state", "0::INTEGER", f"greatest(w.target_lo, {x})", "w.target_hi", "w.base", x]
        d6_cross = ["n.id", "a.target_state", "1::INTEGER", f"greatest(w.target_lo, w.last, {x} - {gap})", f"least(w.target_hi, {x})", "w.base", x]
        d6_after = ["n.id", "a.target_state", "1::INTEGER", "w.target_lo", f"least(w.target_hi, {x})", "w.base", x]
        recursive = f'''SELECT n.id, a.target_state,
        CASE WHEN w.phase = 0 AND c.choice = 1 THEN 1 ELSE w.phase END,
        CASE WHEN w.phase = 0 AND c.choice = 1 THEN greatest(w.target_lo, w.last, {x} - {gap}) ELSE greatest(w.target_lo, {x}) END,
        CASE WHEN w.phase = 0 AND c.choice = 1 THEN least(w.target_hi, {x}) ELSE CASE WHEN w.phase = 1 THEN least(w.target_hi, {x}) ELSE w.target_hi END END,
        w.base, {x}
    {join}
    CROSS JOIN (VALUES (0), (1)) AS c(choice)
    WHERE {label} AND (
        (w.phase = 0 AND c.choice = 0 AND {before}) OR
        (w.phase = 0 AND c.choice = 1 AND {cross}) OR
        (w.phase = 1 AND c.choice = 1 AND {after})
    )'''
        final = "state IN (" + ', '.join(map(str, accepting)) + ") AND phase = 1 AND target_lo <= target_hi AND target_lo <= least(target_hi, last + " + str(gap) + ") AND greatest(target_lo, last - " + str(gap) + ") <= target_hi"
        return [prelude + f'''WITH RECURSIVE
automaton(source_state, target_state, kind, target_label, slot) AS (VALUES {values}),
links AS ({links}),
walk({', '.join(d6_cols)}) AS (
    SELECT {', '.join(d6_first)} FROM cpq_nodes n
    WHERE {' AND '.join(start_guard)}
    UNION
    {recursive}
)
SELECT 1 AS hit FROM walk
WHERE {final}
LIMIT 1''']
    columns = ['node_id', 'state'] + list(initial)
    first = ['n.id', '0::INTEGER'] + list(initial.values())
    next_values = ['n.id', 'a.target_state'] + list(updated.values())
    final_guard = f'state IN ({", ".join(map(str, accepting))})'
    if constraint == 'D3' and profile == 'complex':
        final_guard += ' AND (NOT seen OR lo <= hi)'
    elif constraint == 'D4':
        final_guard += ' AND dmax >= 1 AND dmax <= floor(abs(dlast - r0) / 2)'
    elif constraint == 'D5':
        final_guard += (' AND (dlo <= least(dhi, dlast - ' + str(gap) +
                       ') OR greatest(dlo, dlast + ' + str(gap) + ') <= dhi)')
    elif constraint == 'D6':
        final_guard += ' AND dlast >= target_lo AND dlast <= target_hi'
    return [prelude + f'''WITH RECURSIVE
automaton(source_state, target_state, kind, target_label, slot) AS (VALUES {values}),
links AS ({links}),
walk({', '.join(columns)}) AS (
    SELECT {', '.join(first)} FROM cpq_nodes n
    WHERE {' AND '.join(start_guard)}
    UNION
    SELECT {', '.join(next_values)}
    FROM walk w
    JOIN automaton a ON a.source_state = w.state
    JOIN links e ON e.src = w.node_id AND e.kind = a.kind
    JOIN cpq_nodes n ON n.id = e.dst
    WHERE {' AND '.join(step_guard)}
)
SELECT 1 AS hit FROM walk
WHERE {final_guard}
LIMIT 1''']
