"""LIA (Linear Integer Arithmetic) query template variants.

Replaces floating-point constants with integer-scaled equivalents,
following the MillenniumDB integer-benchmark methodology:
  - 0.5 * x  →  5 * x   (scale factor 10)
  - All threshold comparisons use integer arithmetic via scaling.

These templates are used with the `--lia` flag in benchmark_template_queries.py.
"""

from __future__ import annotations

from typing import Callable

# LIA scale factor: multiply float constants by this to get integers.
# 0.5 * 10 = 5, so 0.5 * x becomes (5 * x) and the comparison is done
# entirely with integer arithmetic.
LIA_SCALE = 10


def _compile_rpq_to_path_fragments(rpq: str, a: str, b: str, c: str) -> list[str]:
    """Compile supported RPQ templates into concrete Cypher path fragments."""

    def _quote_rel_type(rel_type: str) -> str:
        return f"`{rel_type.replace('`', '``')}`"

    normalized = "".join(rpq.split())
    rel_a = _quote_rel_type(a)
    rel_b = _quote_rel_type(b)
    rel_c = _quote_rel_type(c)
    alt_abc = f"{rel_a}|{rel_b}|{rel_c}"

    mapping = {
        "(a|b|c)*": [f"[:{alt_abc}*]"],
        "a*": [f"[:{rel_a}*]"],
        "a/b/c": [f"[:{rel_a}]->()-[:{rel_b}]->()-[:{rel_c}]"],
        "a*/b": [f"[:{rel_a}*]->()-[:{rel_b}]"],
        "(a|b|c)": [f"[:{alt_abc}]"],
        "a+": [f"[:{rel_a}*1..]"],
        "a?/b?/c?": [f"[:{rel_a}*0..1]->()-[:{rel_b}*0..1]->()-[:{rel_c}*0..1]"],
        "a/(b|c)": [f"[:{rel_a}]->()-[:{rel_b}|{rel_c}]"],
        "a/b?/c?": [f"[:{rel_a}]->()-[:{rel_b}*0..1]->()-[:{rel_c}*0..1]"],
        "(a/b*)|c": [
            f"[:{rel_a}]->()-[:{rel_b}*]",
            f"[:{rel_c}]",
        ],
        "a?/b*": [f"[:{rel_a}*0..1]->()-[:{rel_b}*]"],
        "a/b/c*": [f"[:{rel_a}]->()-[:{rel_b}]->()-[:{rel_c}*]"],
    }

    try:
        return mapping[normalized]
    except KeyError as exc:
        raise ValueError(f"Unsupported RPQ pattern: {rpq}") from exc


def _path_match_with_pattern(start_label, end_label, pattern, a, b, c):
    rpq = pattern(a, b, c)
    fragments = _compile_rpq_to_path_fragments(rpq, a, b, c)

    if len(fragments) == 1:
        return f"""
MATCH (start:{start_label})
WHERE elementId(start) = $start_id
MATCH p = (start)-{fragments[0]}->(b:{end_label})
"""

    unions = []
    for fragment in fragments:
        unions.append(
            f"""MATCH p = (start)-{fragment}->(b:{end_label})
RETURN p"""
        )
    union_block = "\nUNION\n".join(unions)

    return f"""
MATCH (start:{start_label})
WHERE elementId(start) = $start_id
CALL (start) {{
{union_block}
}}
"""


def path_match_with_pattern(start_label, end_label, pattern, a, b, c):
    return _path_match_with_pattern(start_label, end_label, pattern, a, b, c)


# ---------------------------------------------------------------------------
# LIA templates: integer-scaled arithmetic
# ---------------------------------------------------------------------------

def lia_regular1(
    start_label, end_label, pattern, a, b, c, property1, property2, threshold=0.0
):
    """Identical to regular1 — no float constants to replace."""
    del property2, threshold
    return (
        _path_match_with_pattern(start_label, end_label, pattern, a, b, c)
        + f"""
WITH p, [n IN nodes(p) WHERE n.{property1} IS NOT NULL | toFloat(n.{property1})] AS values
WHERE size(values) > 0
RETURN p,
       reduce(mx = head(values), v IN values | CASE WHEN v > mx THEN v ELSE mx END) AS max_value,
       reduce(mn = head(values), v IN values | CASE WHEN v < mn THEN v ELSE mn END) AS min_value
"""
    )


def lia_regular2(start_label, end_label, pattern, a, b, c, property1, property2, threshold):
    """LIA regular2: threshold is scaled by LIA_SCALE for integer arithmetic."""
    del property2
    lia_threshold = threshold * LIA_SCALE
    return (
        _path_match_with_pattern(start_label, end_label, pattern, a, b, c)
        + f"""
WITH p, [n IN nodes(p) WHERE n.{property1} IS NOT NULL | toFloat(n.{property1})] AS values
WHERE size(values) > 0
  AND (
      {LIA_SCALE} * reduce(mx = head(values), v IN values | CASE WHEN v > mx THEN v ELSE mx END)
      - {LIA_SCALE} * reduce(mn = head(values), v IN values | CASE WHEN v < mn THEN v ELSE mn END)
  ) <= {lia_threshold}
RETURN p
"""
    )


def lia_regular3(start_label, end_label, pattern, a, b, c, property1, property2, threshold):
    """LIA regular3: 0.5 * p1 → 5 * p1 (scaled ×10), threshold also scaled."""
    lia_threshold = threshold * LIA_SCALE
    return (
        _path_match_with_pattern(start_label, end_label, pattern, a, b, c)
        + f"""
WITH p, start, toFloat(start.{property1}) AS p1, toFloat(start.{property2}) AS p2
WHERE p1 IS NOT NULL AND p2 IS NOT NULL
  AND all(n IN nodes(p)[1..] WHERE
      n.{property1} IS NOT NULL
      AND n.{property2} IS NOT NULL
      AND {LIA_SCALE} * toFloat(n.{property1}) >= 5 * p1
      AND {LIA_SCALE} * abs(p2 - toFloat(n.{property2})) <= {lia_threshold}
  )
RETURN p
"""
    )


def lia_regular4(start_label, end_label, pattern, a, b, c, property1, property2, threshold):
    """LIA regular4: threshold scaled for integer arithmetic."""
    del property2
    lia_threshold = threshold * LIA_SCALE
    return (
        _path_match_with_pattern(start_label, end_label, pattern, a, b, c)
        + f"""
WITH p, [n IN nodes(p) WHERE n.{property1} IS NOT NULL | toFloat(n.{property1})] AS values
WHERE size(values) > 0
WITH p, values,
     reduce(total = 0.0, v IN values | total + v) / toFloat(size(values)) AS avg_value
WITH p, avg_value, [v IN values | {LIA_SCALE} * abs(v - avg_value)] AS deviations
WHERE reduce(mx = 0.0, d IN deviations | CASE WHEN d > mx THEN d ELSE mx END) <= {lia_threshold}
RETURN p
"""
    )


def lia_regular5(start_label, end_label, pattern, a, b, c, property1, property2, threshold):
    """LIA regular5: threshold scaled for integer arithmetic."""
    lia_threshold = threshold * LIA_SCALE
    return (
        _path_match_with_pattern(start_label, end_label, pattern, a, b, c)
        + f"""
WITH p, start, toFloat(start.{property1}) AS p1, toFloat(start.{property2}) AS p2
WHERE start.{property1} IS NOT NULL
    AND start.{property2} IS NOT NULL
    AND all(n IN nodes(p)[1..] WHERE
        n.{property1} IS NOT NULL
        AND n.{property2} IS NOT NULL
        AND {LIA_SCALE} * (abs(p1 - toFloat(n.{property1})) + abs(p2 - toFloat(n.{property2}))) <= {lia_threshold}
    )
RETURN p
"""
    )


# ---------------------------------------------------------------------------
# LIA template registry
# ---------------------------------------------------------------------------

LIA_TEMPLATES: dict[str, Callable[..., str]] = {
    "regular1": lia_regular1,
    "regular2": lia_regular2,
    "regular3": lia_regular3,
    "regular4": lia_regular4,
    "regular5": lia_regular5,
}
