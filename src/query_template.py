"""Query templates used for benchmark query generation.

All template functions return executable Neo4j Cypher and expect `$start_id`
to identify the sampled start node via `elementId(start) = $start_id`.
"""

MAX_PATTERN_HOPS = 12


def query(
    template, start_label, end_label, pattern, property1, property2, a, b, c, threshold
):
    return (
        template(
            start_label, end_label, pattern, a, b, c, property1, property2, threshold
        )
        + Limit()
    )


def Limit():
    return "\nLIMIT 1"


def _quote_rel_type(rel_type: str) -> str:
    return f"`{rel_type.replace('`', '``')}`"


def _compile_rpq_to_path_fragments(rpq: str, a: str, b: str, c: str) -> list[str]:
    """Compile supported RPQ templates into concrete Cypher path fragments."""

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


def regular1(
    start_label, end_label, pattern, a, b, c, property1, property2, threshold=0.0
):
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


def regular2(start_label, end_label, pattern, a, b, c, property1, property2, threshold):
    del property2
    return (
        _path_match_with_pattern(start_label, end_label, pattern, a, b, c)
        + f"""
WITH p, [n IN nodes(p) WHERE n.{property1} IS NOT NULL | toFloat(n.{property1})] AS values
WHERE size(values) > 0
  AND (
      reduce(mx = head(values), v IN values | CASE WHEN v > mx THEN v ELSE mx END)
      - reduce(mn = head(values), v IN values | CASE WHEN v < mn THEN v ELSE mn END)
  ) <= {threshold}
RETURN p
"""
    )


def regular3(start_label, end_label, pattern, a, b, c, property1, property2, threshold):
    return (
        _path_match_with_pattern(start_label, end_label, pattern, a, b, c)
        + f"""
WITH p, start, toFloat(start.{property1}) AS p1, toFloat(start.{property2}) AS p2
WHERE p1 IS NOT NULL AND p2 IS NOT NULL
  AND all(n IN nodes(p)[1..] WHERE
      n.{property1} IS NOT NULL
      AND n.{property2} IS NOT NULL
      AND toFloat(n.{property1}) >= 0.5 * p1
      AND abs(p2 - toFloat(n.{property2})) <= {threshold}
  )
RETURN p
"""
    )


def regular4(start_label, end_label, pattern, a, b, c, property1, property2, threshold):
    del property2
    return (
        _path_match_with_pattern(start_label, end_label, pattern, a, b, c)
        + f"""
WITH p, [n IN nodes(p) WHERE n.{property1} IS NOT NULL | toFloat(n.{property1})] AS values
WHERE size(values) > 0
WITH p, values,
     reduce(total = 0.0, v IN values | total + v) / toFloat(size(values)) AS avg_value
WITH p, avg_value, [v IN values | abs(v - avg_value)] AS deviations
WHERE reduce(mx = 0.0, d IN deviations | CASE WHEN d > mx THEN d ELSE mx END) <= {threshold}
RETURN p
"""
    )


def regular5(start_label, end_label, pattern, a, b, c, property1, property2, threshold):
    return (
        _path_match_with_pattern(start_label, end_label, pattern, a, b, c)
        + f"""
WITH p, start, toFloat(start.{property1}) AS p1, toFloat(start.{property2}) AS p2
WHERE start.{property1} IS NOT NULL
    AND start.{property2} IS NOT NULL
    AND all(n IN nodes(p)[1..] WHERE
        n.{property1} IS NOT NULL
        AND n.{property2} IS NOT NULL
        AND abs(p1 - toFloat(n.{property1})) + abs(p2 - toFloat(n.{property2})) <= {threshold}
    )
RETURN p
"""
    )


pattern1 = lambda a, b, c: "(a|b|c)*"
pattern2 = lambda a, b, c: "a*"
pattern3 = lambda a, b, c: "a/b/c"
pattern4 = lambda a, b, c: "a*/b"
pattern5 = lambda a, b, c: "(a|b|c)"
pattern6 = lambda a, b, c: "a+"
pattern7 = lambda a, b, c: "a?/b?/c?"
pattern8 = lambda a, b, c: "a/(b|c)"
pattern9 = lambda a, b, c: "a/b?/c?"
pattern10 = lambda a, b, c: "(a/b*)|c"
pattern11 = lambda a, b, c: "a?/b*"
pattern12 = lambda a, b, c: "a/b/c*"
