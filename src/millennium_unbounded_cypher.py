"""Segment-based Neo4j 5.26 Cypher benchmark queries for MillenniumDB D1-D12 templates.

Equivalence & Path-Mode Contract (review/Experiment.md E1, Translate/transkate.md §5.1):
  - Star-free templates {3, 7, 8, 9} emit separate single-hop MATCH clauses per edge
    step. Because Neo4j 5.26 enforces relationship uniqueness (TRAIL) only *within* a
    single MATCH clause, separate single-hop MATCH clauses preserve full WALK semantics
    (exact_unbounded, path_mode='WALK').
  - Unbounded templates {1, 2, 4, 5, 6, 10, 11, 12} use variable-length MATCH segments
    at source formula-slot boundaries. Separate MATCH clauses permit edge reuse across
    distinct segments, while each variable-length segment itself uses Neo4j 5.26 TRAIL
    semantics. Consequently, these segment queries are classified as
    `conditional_unbounded` (`path_mode='TRAIL_SEGMENT'`); proving unconditional WALK
    equivalence requires a per-template cycle-erasure lemma, or using the general
    Theorem B `reduce()` closure in `remp.cypher.translate_to_cypher`.

Numeric Coercion Contract (review/Experiment.md E4, Translate/transkate.md §6.3):
  - `register_semantics='intended'` (default): preserves native Neo4j FLOAT (IEEE-754
    float64) values on LRA/NRA templates without silent `toInteger(...)` truncation,
    matching MillenniumDB's `double`-backed real registers.
  - `register_semantics='source'`: legacy compatibility mode that explicitly applies
    `toInteger(...)` (truncation toward zero) to real-mode register copies to reproduce
    historical pre-double benchmark artifacts. Avoid in new equivalence claims.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from millennium_queries import family, identifier, graph_literal, _number


STAR_FREE_TEMPLATES = frozenset({3, 7, 8, 9})


@dataclass(frozen=True)
class CypherEquivalenceMetadata:
    """Explicit E1/E4 equivalence & numeric metadata for a legacy Cypher benchmark query."""
    template: int
    constraint: str
    domain: str
    profile: Literal["simple", "complex"]
    register_semantics: Literal["intended", "source"]
    equivalence_class: Literal["exact_unbounded", "conditional_unbounded"]
    path_mode: Literal["WALK", "TRAIL_SEGMENT"]
    numeric_coercion: Literal["none", "legacy_toInteger_truncation"]
    caveats: tuple[str, ...]


def cypher_equivalence_metadata(
    constraint: str,
    template: int,
    *,
    profile: Literal["simple", "complex"] = "complex",
    register_semantics: Literal["intended", "source"] = "intended",
) -> CypherEquivalenceMetadata:
    """Return structured E1/E4 equivalence & numeric contract metadata for `(constraint, template)`."""
    fam = family(constraint)
    if template not in range(1, 13):
        raise ValueError(f"Unknown template: {template}")
    if profile not in ("simple", "complex") or register_semantics not in ("source", "intended"):
        raise ValueError("Invalid profile or register semantics")

    is_star_free = template in STAR_FREE_TEMPLATES
    integer = fam in ("lia", "nia")
    coercion: Literal["none", "legacy_toInteger_truncation"] = (
        "legacy_toInteger_truncation" if (not integer and register_semantics == "source") else "none"
    )
    caveats: list[str] = []
    if is_star_free:
        caveats.append(
            "Star-free template uses separate single-hop MATCH clauses, preserving WALK semantics on Neo4j 5.26."
        )
    else:
        caveats.append(
            "Unbounded variable-length MATCH segments use Neo4j 5.26 per-segment TRAIL semantics; "
            "edges may repeat across segments but not within a single variable-length segment."
        )
    if coercion == "legacy_toInteger_truncation":
        caveats.append(
            "Legacy register_semantics='source' truncates real register copies via toInteger(); "
            "use register_semantics='intended' to match MDB double-backed real registers."
        )
    elif not integer:
        caveats.append(
            "Uses Neo4j IEEE-754 float64 arithmetic (no implicit toInteger truncation)."
        )
    else:
        caveats.append(
            "Uses Neo4j 64-bit signed INTEGER arithmetic with explicit integer-valued attribute guards."
        )

    return CypherEquivalenceMetadata(
        template=template,
        constraint=constraint,
        domain=fam.upper(),
        profile=profile,
        register_semantics=register_semantics,
        equivalence_class="exact_unbounded" if is_star_free else "conditional_unbounded",
        path_mode="WALK" if is_star_free else "TRAIL_SEGMENT",
        numeric_coercion=coercion,
        caveats=tuple(caveats),
    )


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
                     profile='complex', register_semantics='intended'):
    """Build Neo4j 5.26 Cypher existence queries split at source formula-slot boundaries.

    Defaults to `register_semantics='intended'` to avoid silent `toInteger(...)` truncation
    on real-mode (`LRA`/`NRA`) templates (review/Experiment.md E4). Pass
    `register_semantics='source'` explicitly only when reproducing historical legacy runs.
    """
    family(constraint)  # also rejects the removed legacy D13 explicitly
    integer = family(constraint) in ('lia', 'nia')
    if profile not in ('simple', 'complex') or register_semantics not in ('source', 'intended'):
        raise ValueError('Invalid profile or register semantics')
    scale = 1000 if integer and spec.name == 'telecom' else 1
    two_d, scalar, gap, span = [_number(v * scale) for v in
        (spec.two_d_threshold, spec.scalar_threshold, spec.end_gap, spec.range_threshold)]
    q = lambda value: identifier(value, 'cypher')
    # Explicit coercion policy (E4): only truncate real registers in legacy 'source' mode
    reg = lambda value: f'toInteger({value})' if (not integer and register_semantics == 'source') else value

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

        # Exact definedness guards (fixing C5/C6 & D5 missing-y checks):
        # Only require non-NULL on attributes actually read by source guards.
        all_y = constraint in ('D1', 'D2', 'D5', 'D7', 'D8', 'D12')
        if all_y:
            terms.append('all(v IN vals WHERE v.y IS NOT NULL)')
            if integer:
                terms.append('all(v IN vals WHERE v.y = toInteger(v.y))')
        elif constraint == 'D9':
            # D9 reads start.y (B0) only; subsequent nodes' y is never read (C5).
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
            # Exact integer elimination: L = max(1, max_i |a_i - a_{i-1}|),
            # requiring L <= R and 2 * L <= |a_n - a_0|, plus per-node start drift |a_i - a_0| <= R.
            deltas = '(CASE WHEN size(vals) > 1 THEN reduce(m = 0, i IN range(1, size(vals)-1) | CASE WHEN abs(vals[i].x - vals[i-1].x) > m THEN abs(vals[i].x - vals[i-1].x) ELSE m END) ELSE 0 END)'
            lower = f'(CASE WHEN {deltas} > 1 THEN {deltas} ELSE 1 END)'
            terms.append(f'(size(vals) > 1 AND {lower} <= {span} AND 2 * {lower} <= abs(last(vals).x - head(vals).x))')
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


__all__ = [
    "STAR_FREE_TEMPLATES",
    "CypherEquivalenceMetadata",
    "cypher_equivalence_metadata",
    "segments",
    "unbounded_cypher",
]
