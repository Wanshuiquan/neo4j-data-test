"""Compare complete observable results, including duplicates and witnesses."""
from __future__ import annotations

from collections import Counter
from decimal import Decimal, InvalidOperation
import json
import math
import re

_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z")


def printable(value):
    """Adapters may return scalars, or explicit node/path values.

    Path equality uses MDB's observable CSV representation. It cannot recover
    distinct parallel edge identities when MDB itself omits them from CSV.
    No path is shortened, reordered, or replaced by its endpoints.
    """
    if isinstance(value, dict):
        kind = value.get("type")
        if kind == "node" and isinstance(value.get("id"), str):
            return value["id"]
        if kind == "path":
            nodes, edges = value.get("nodes"), value.get("edges")
            if not isinstance(nodes, list) or not nodes or not all(isinstance(n, str) for n in nodes):
                raise ValueError("path nodes must be a non-empty list of MDB node identifiers")
            if not isinstance(edges, list) or len(edges) + 1 != len(nodes):
                raise ValueError("path needs one more node than edges")
            result = "[(" + nodes[0] + ")"
            for edge, node in zip(edges, nodes[1:]):
                if not isinstance(edge, dict) or not isinstance(edge.get("label"), str):
                    raise ValueError("path edge needs a label")
                if edge.get("direction") == "out":
                    result += "-[:" + edge["label"] + "]->(" + node + ")"
                elif edge.get("direction") == "in":
                    result += "<-[:" + edge["label"] + "]-(" + node + ")"
                else:
                    raise ValueError("path edge direction must be in or out")
            return result + "]"
        raise ValueError("unknown structured value; adapter must serialize it explicitly")
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float, Decimal)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("non-finite result number")
        return str(value)
    raise ValueError("unsupported result value type")


def canonical(value):
    text = printable(value)
    if text is None:
        return ("null", "")
    if _NUMBER.fullmatch(text):
        try:
            return ("number", Decimal(text))
        except InvalidOperation:
            pass
    return ("text", text)


def compare_results(source: dict, target: dict, *, ordered: bool = False) -> dict:
    """No endpoint projection, DISTINCT, tolerance, or witness substitution."""
    if source["columns"] != target["columns"]:
        return {"equal": False, "reason": "columns", "source_columns": source["columns"],
                "target_columns": target["columns"]}
    width = len(source["columns"])
    for data in (source, target):
        if any(len(row) != width for row in data["rows"]):
            raise ValueError("result row width differs from column count")
    left = [tuple(canonical(x) for x in row) for row in source["rows"]]
    right = [tuple(canonical(x) for x in row) for row in target["rows"]]
    equal = left == right if ordered else Counter(left) == Counter(right)
    return {"equal": equal, "reason": "equal" if equal else "rows",
            "ordered": ordered, "source_row_count": len(left), "target_row_count": len(right),
            "missing_rows": sum((Counter(left) - Counter(right)).values()),
            "extra_rows": sum((Counter(right) - Counter(left)).values())}
