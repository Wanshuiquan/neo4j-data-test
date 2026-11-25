"""Unbounded Neo4j existence queries, split at source formula-slot boundaries.

A homogeneous repeated slot only adds constraints and retains its last
assignment. Cycle erasure preserves a witness within each segment, so Neo4j
trails suffice there. Separate MATCH clauses permit edge reuse across slots.
"""
from __future__ import annotations

from millennium_queries import family, identifier, graph_literal, _number


def segments(template):
    # (allowed edge indices, formula slot, minimum length, maximum or None)
    a, b, c = ((1,), 1, 1, 1), ((2,), 2, 1, 1), ((3,), 3, 1, 1)
    cases = {
        1: [[((1, 2, 3), 1, 1, 1), ((3,), 2, 0, None)]],
        2: [[((1,), 1, 0, None)]],
        3: [[a, b, c]],
        4: [[((1,), 1, 0, None), b]],
        5: [[((1, 2, 3), 1, 0, None)]],
        6: [[((1,), 1, 1, None)]],
        7: [[((1,), 1, 0, 1), ((2,), 2, 0, 1), ((3,), 3, 0, 1)]],
        8: [[a, ((2, 3), 2, 1, 1)]],
        9: [[a, ((2,), 2, 0, 1), ((3,), 3, 0, 1)]],
        10: [[a, ((2,), 2, 0, None)], [c]],
        11: [[((1,), 1, 0, 1), ((2,), 2, 0, None)]],
        12: [[a, b, ((3,), 3, 0, None)]],
    }
    if template not in cases:
        raise ValueError(f'Unknown template: {template}')
    return cases[template]


def unbounded_cypher(spec, constraint, template, *, start_id=None,
                     profile='complex', register_semantics='source'):
    family(constraint)  # also rejects the removed legacy D13 explicitly
    integer = family(constraint) in ('lia', 'nia')
    if profile not in ('simple', 'complex') or register_semantics not in ('source', 'intended'):
        raise ValueError('Invalid profile or register semantics')
    scale = 1000 if integer and spec.name == 'telecom' else 1
    two_d, scalar, gap, span = [_number(v * scale) for v in
        (spec.two_d_threshold, spec.scalar_threshold, spec.end_gap, spec.range_threshold)]
    q = lambda value: identifier(value, 'cypher')
    reg = lambda value: f'toInteger({value})' if not integer and register_semantics == 'source' else value

    def extrema(items, field, high):
        first = field.replace('v.', f'head({items}).')
        cmp = '>' if high else '<'
        return f'reduce(acc = {first}, v IN {items} | CASE WHEN {field} {cmp} acc THEN {field} ELSE acc END)'

    def scalar_min(*items):
        first, *rest = items
        if not rest:
            return first
        return f'reduce(m = {first}, z IN [{", ".join(rest)}] | CASE WHEN z < m THEN z ELSE m END)'

    def scalar_max(*items):
        first, *rest = items
        if not rest:
            return first
        return f'reduce(m = {first}, z IN [{", ".join(rest)}] | CASE WHEN z > m THEN z ELSE m END)'

    queries = []
    for parts in segments(template):
        start = '$start_id' if start_id is None else graph_literal(str(start_id))
        lines = [f'MATCH (start:{q(spec.node_labels[0])})',
                 f'WHERE start.qm_id = {start}']
        label_guards, lists = [], []
        for i, (edges, slot, minimum, maximum) in enumerate(parts):
            left = 'start' if i == 0 else f'end{i}'
            types = '|'.join(q(spec.edge_labels[e-1].lstrip(':')) for e in edges)
            quantifier = '' if minimum == maximum == 1 else f'*{minimum}..{"" if maximum is None else maximum}'
            lines.append(f'MATCH p{i}=({left})-[:{types}{quantifier}]->(end{i+1})')
            pairs = [f'(type(relationships(p{i})[j-1]) = {graph_literal(spec.edge_labels[e-1].lstrip(":"))} '
                     f'AND {graph_literal(spec.node_labels[e])} IN labels(nodes(p{i})[j]))' for e in edges]
            label_guards.append(f'all(j IN range(1, length(p{i})) WHERE ' + ' OR '.join(pairs) + ')')
            lists.append(f'[n IN nodes(p{i})[1..] | {{x:n.{q(spec.attr1)}, y:n.{q(spec.attr2)}}}] AS seg{i}')
        lines.append('WHERE ' + ' AND '.join(label_guards))
        lines.append('WITH start, ' + ', '.join(lists))
        names = [f'seg{i}' for i in range(len(parts))]
        checked = [f'seg{i}' for i, p in enumerate(parts) if p[1] >= 3]
        lines.append('WITH ' + ', '.join(names) +
                     f', [{{x:start.{q(spec.attr1)}, y:start.{q(spec.attr2)}}}] + ' +
                     ' + '.join(names) + ' AS vals, ' +
                     (' + '.join(checked) if checked else '[]') + ' AS checked')
        terms = ['all(v IN vals WHERE v.x IS NOT NULL)']
        if integer:
            terms.append('all(v IN vals WHERE v.x = toInteger(v.x))')
        all_y = constraint in ('D1', 'D2', 'D7', 'D8', 'D12')
        if all_y:
            terms.append('all(v IN vals WHERE v.y IS NOT NULL)')
            if integer:
                terms.append('all(v IN vals WHERE v.y = toInteger(v.y))')
        elif constraint in ('D9', 'D12'):
            terms.append('all(v IN tail(vals) WHERE v.y IS NOT NULL)')
        elif constraint in ('D9', 'D10'):
            terms.append('head(vals).y IS NOT NULL')

        def mono(axis, increasing=True, bound=True):
            registers = [reg(f'head(vals).{axis}')] * 4
            for i, (_, slot, _, _) in enumerate(parts):
                current = reg(f'v.{axis}')
                tests = [f'{current} {">=" if increasing else "<="} ({registers[slot-1]})']
                if bound:
                    tests.append(f'{current} - ({registers[0]}) <= {span}')
                terms.append(f'all(v IN seg{i} WHERE ' + ' AND '.join(tests) + ')')
                registers[slot] = f'CASE WHEN size(seg{i}) > 0 THEN {reg(f"last(seg{i}).{axis}")} ELSE ({registers[slot]}) END'

        if constraint == 'D1':
            if profile == 'complex':
                terms.append(f'(size(vals) = 1 OR ({extrema("tail(vals)", "v.x + v.y", True)}) - ({extrema("tail(vals)", "v.x + v.y", False)}) <= 2 * {two_d})')
                terms.append(f'(size(vals) = 1 OR ({extrema("tail(vals)", "v.x - v.y", True)}) - ({extrema("tail(vals)", "v.x - v.y", False)}) <= 2 * {two_d})')
                terms.append(f'all(v IN tail(vals) WHERE abs(v.x - head(vals).x) + abs(v.y - head(vals).y) <= {span})')
            else:
                for field in ('v.x + v.y', 'v.x - v.y'):
                    terms.append(f'({extrema("vals", field, True)}) - ({extrema("vals", field, False)}) <= 2 * {two_d}')
        elif constraint == 'D2':
            sx, sy = reg('head(vals).x'), reg('head(vals).y')
            terms.append(f'all(v IN tail(vals) WHERE v.x <> {sx} AND abs(v.x - {sx}) + abs(v.y - {sy}) <= {two_d})')
            if profile == 'complex':
                terms.append(f'all(v IN tail(vals) WHERE abs(v.x - {sx}) <= {span} AND abs(v.y - {sy}) <= {span})')
        elif constraint == 'D3':
            measured = 'vals' if profile == 'simple' else 'tail(vals)'
            lo, hi = extrema(measured, 'v.x', True), extrema(measured, 'v.x', False)
            terms += [f'(size(vals) = 1 OR ({lo}) - ({hi}) <= 2 * {scalar})',
                      f'(size(checked) = 0 OR size(vals) = 1 OR ({lo}) - {scalar} <= ({extrema("checked", "v.x", False)}) - {gap})']
            if profile == 'complex':
                terms.append(f'all(v IN tail(vals) WHERE abs(v.x - head(vals).x) <= {span})')
        elif constraint == 'D4':
            # A single integer x exists when the maximum adjacent delta
            # (clamped to at least one) fits below both R and half the final
            # displacement. Simple has no monotonicity requirement.
            deltas = '(CASE WHEN size(vals) > 1 THEN reduce(m = 0, i IN range(1, size(vals)-1) | CASE WHEN abs(vals[i].x - vals[i-1].x) > m THEN abs(vals[i].x - vals[i-1].x) ELSE m END) ELSE 0 END)'
            terms.append(f'(size(vals) > 1 AND {deltas} >= 1 AND {deltas} <= abs(last(vals).x - head(vals).x) / 2)')
            terms.append(f'all(v IN tail(vals) WHERE abs(v.x - head(vals).x) <= {span})')
            if profile == 'complex':
                terms.append('all(i IN range(1, size(vals)-1) WHERE vals[i].x >= vals[i-1].x)')
        elif constraint == 'D5':
            diffs = '[v IN vals | v.x - v.y]'
            lo = f'reduce(m = 1, d IN {diffs} | CASE WHEN d - {span} > m THEN d - {span} ELSE m END)'
            hi = f'reduce(m = {span}, d IN {diffs} | CASE WHEN d + {span} < m THEN d + {span} ELSE m END)'
            terms.append(f'({lo} <= {hi})')
            terms.append(f'all(i IN range(1, size(vals)-1) WHERE abs(({diffs})[i] - ({diffs})[i-1]) <= {scalar})')
            if profile == 'complex':
                terms.append(f'all(d IN tail({diffs}) WHERE d >= head({diffs}))')
            terms.append(f'({lo} <= {scalar_min(hi, f"last({diffs}) - {gap}")} OR {scalar_max(lo, f"last({diffs}) + {gap}")} <= {hi})')
        elif constraint == 'D6':
            # Pick the crossing position and eliminate the common integer x
            # to an interval. This avoids enumerating x (important for telecom).
            base = 'head(vals).x'
            if profile == 'complex':
                terms.append(f'(size(vals) > 1 AND all(v IN tail(vals) WHERE abs(v.x - {base}) <= {span}))')
            before_mono = 'all(j IN CASE WHEN i > 1 THEN range(1, i-1) ELSE [] END WHERE vals[j].x >= vals[j-1].x)'
            before_max = 'CASE WHEN i > 1 THEN reduce(m = 1, j IN range(1, i-1) | CASE WHEN vals[j].x > m THEN vals[j].x ELSE m END) ELSE 1 END'
            after_mono = 'all(j IN CASE WHEN i + 1 < size(vals) THEN range(i+1, size(vals)-1) ELSE [] END WHERE vals[j].x <= vals[j-1].x)'
            after_min = 'CASE WHEN i + 1 < size(vals) THEN reduce(m = 1e308, j IN range(i+1, size(vals)-1) | CASE WHEN vals[j].x < m THEN vals[j].x ELSE m END) ELSE 1e308 END'
            lo = scalar_max(before_max, 'vals[i-1].x', f'vals[i].x - {gap}', f'last(vals).x - {gap}')
            hi = scalar_min(str(span), 'vals[i].x', after_min, f'last(vals).x + {gap}')
            cross = f'vals[i-1].x <= vals[i].x AND {before_mono} AND {after_mono} AND {lo} <= {hi}'
            terms.append(f'any(i IN range(1, size(vals)-1) WHERE {cross})')
        else:
            sx, sy = reg('head(vals).x'), reg('head(vals).y')
            sign = '((v.x <= 0 AND v.y >= 0) OR (v.x >= 0 AND v.y <= 0))'
            if constraint == 'D8':
                terms.append(f'all(v IN tail(vals) WHERE {sx} <> 0 OR {sign})')
            elif constraint == 'D9':
                terms.append(f'all(v IN tail(vals) WHERE {sy} <> 0 OR v.x = {sx})')
            elif constraint == 'D12':
                terms.append(f'all(v IN tail(vals) WHERE {sx} <> 0 OR {sy} <> 0 OR {sign})')
            if profile == 'complex' and constraint != 'D11':
                mono('x')
                if constraint in ('D7', 'D8', 'D12'):
                    mono('y')
        lines += ['WHERE ' + '\n  AND '.join(terms), 'RETURN 1 AS hit', 'LIMIT 1']
        queries.append('\n'.join(lines))
    return queries
