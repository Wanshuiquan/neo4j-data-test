"""Additional path-condition templates for integer-scaled (LIA) benchmarking."""

from __future__ import annotations

from typing import Callable

import query_template_lia as qt_lia


LIA_SCALE = qt_lia.LIA_SCALE


def lia_condition_diff_from_first(
    start_label, end_label, pattern, a, b, c, property1, property2, threshold=0.0
):
    del property2, threshold
    return (
        qt_lia.path_match_with_pattern(start_label, end_label, pattern, a, b, c)
        + f"""
WITH p, start, toFloat(start.{property1}) AS start_value
WHERE start_value IS NOT NULL
  AND length(p) > 0
  AND all(n IN nodes(p)[1..] WHERE
      n.{property1} IS NOT NULL
      AND toFloat(n.{property1}) <> start_value
  )
RETURN p
"""
    )


def lia_condition_increasing(start_label, end_label, pattern, a, b, c, property1, property2, threshold):
    del property2, threshold
    return (
        qt_lia.path_match_with_pattern(start_label, end_label, pattern, a, b, c)
        + f"""
WITH p, [n IN nodes(p) WHERE n.{property1} IS NOT NULL | toFloat(n.{property1})] AS values
WHERE size(values) = size(nodes(p))
  AND size(values) > 1
  AND all(i IN range(1, size(values) - 1) WHERE values[i] > values[i - 1])
RETURN p
"""
    )


def lia_condition_sum_below_threshold(
    start_label, end_label, pattern, a, b, c, property1, property2, threshold
):
    del property2
    lia_threshold = threshold * LIA_SCALE
    return (
        qt_lia.path_match_with_pattern(start_label, end_label, pattern, a, b, c)
        + f"""
WITH p, [n IN nodes(p) WHERE n.{property1} IS NOT NULL | toFloat(n.{property1})] AS values
WHERE size(values) = size(nodes(p))
  AND {LIA_SCALE} * reduce(total = 0.0, v IN values | total + v) <= {lia_threshold}
RETURN p
"""
    )


def lia_condition_parity_constant(start_label, end_label, pattern, a, b, c, property1, property2, threshold):
    del property2, threshold
    return (
        qt_lia.path_match_with_pattern(start_label, end_label, pattern, a, b, c)
        + f"""
WITH p, [n IN nodes(p)[1..] WHERE n.{property1} IS NOT NULL | toFloat(n.{property1})] AS values
WHERE size(values) = length(p)
  AND size(values) >= 2
WITH p,
     [i IN range(0, size(values) - 1) WHERE i % 2 = 0 | values[i]] AS odd_values,
     [i IN range(0, size(values) - 1) WHERE i % 2 = 1 | values[i]] AS even_values
WHERE size(odd_values) > 0
  AND size(even_values) > 0
  AND all(v IN odd_values WHERE v = odd_values[0])
  AND all(v IN even_values WHERE v = even_values[0])
  AND odd_values[0] <> even_values[0]
RETURN p
"""
    )


def lia_condition_cycle_preserve_amount(
    start_label, end_label, pattern, a, b, c, property1, property2, threshold
):
    del property2, threshold
    return (
        qt_lia.path_match_with_pattern(start_label, end_label, pattern, a, b, c)
        + f"""
WITH p, start, endNode(p) AS finish,
     toFloat(start.{property1}) AS start_value,
     toFloat(endNode(p).{property1}) AS end_value
WHERE length(p) > 0
  AND start = finish
  AND start_value IS NOT NULL
  AND end_value IS NOT NULL
  AND start_value = end_value
RETURN p
"""
    )


LIA_CONDITION_TEMPLATES: dict[str, Callable[..., str]] = {
    "condition_diff_from_first": lia_condition_diff_from_first,
    "condition_increasing": lia_condition_increasing,
    "condition_sum_below_threshold": lia_condition_sum_below_threshold,
    "condition_parity_constant": lia_condition_parity_constant,
    "condition_cycle_preserve_amount": lia_condition_cycle_preserve_amount,
}
