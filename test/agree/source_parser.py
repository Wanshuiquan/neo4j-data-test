"""Discovery and lossless-ish IR for MillenniumDB ``data_test`` fixtures.

This module deliberately does not read the expected CSV files.  They are an
oracle for MillenniumDB's own tests, not an input to a translation.  The
returned graph keeps literal value vertices and attribute edges, since those
are observable in MQL path results.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import csv
import hashlib
import re
from typing import Any


@dataclass(frozen=True)
class Vertex:
    ident: str
    labels: tuple[str, ...] = ()
    attrs: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Edge:
    src: str
    dst: str
    label: str
    attrs: dict[str, Any] = field(default_factory=dict)


@dataclass
class GraphFixture:
    name: str
    path: Path
    vertices: dict[str, Vertex]
    edges: list[Edge]
    source_sha256: str


@dataclass(frozen=True)
class PathAtom:
    text: str
    kind: str  # node, edge, group
    inverse: bool = False
    repeat: str = ""
    guard: str = ""
    children: tuple["PathAtom", ...] = ()


@dataclass(frozen=True)
class QueryFixture:
    path: Path
    source_sha256: str
    start: str
    end: str
    mode: str
    register: str | None
    expression: str
    path_ast: tuple[PathAtom, ...]
    returns: tuple[str, ...]
    limit: int | None


@dataclass(frozen=True)
class RawQuery:
    """A source query accepted by the corpus runner without parsing it."""
    path: Path
    source_sha256: str
    text: str


def _value(text: str) -> Any:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    if text.lower() == "true": return True
    if text.lower() == "false": return False
    try:
        return float(text) if any(c in text for c in ".eE") else int(text)
    except ValueError:
        return text


def _fields(text: str) -> dict[str, Any]:
    # Attributes are space separated key:value pairs; quoted values may contain
    # spaces.  csv's quote handling gives us a small, dependency-free lexer.
    out: dict[str, Any] = {}
    for m in re.finditer(r"([A-Za-z_][\w-]*)\s*:\s*(\"[^\"]*\"|'[^']*'|\S+)", text):
        out[m.group(1)] = _value(m.group(2))
    return out


def parse_qm(path: Path) -> GraphFixture:
    vertices: dict[str, Vertex] = {}
    edges: list[Edge] = []
    raw = path.read_bytes()
    for line_no, line in enumerate(raw.decode("utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        em = re.match(r"^([^\s]+)->([^\s]+)\s*(.*)$", line)
        if em:
            src, dst, tail = em.groups()
            lm = re.search(r":([^\s]+)", tail)
            if not lm:
                raise ValueError(f"{path}:{line_no}: edge has no label")
            label = lm.group(1)
            attrs = _fields(tail[lm.end():])
            edges.append(Edge(src, dst, label, attrs))
            vertices.setdefault(src, Vertex(src))
            vertices.setdefault(dst, Vertex(dst))
            continue
        vm = re.match(r"^([^\s]+)\s*(.*)$", line)
        if not vm:
            raise ValueError(f"{path}:{line_no}: invalid graph line")
        ident, tail = vm.groups()
        lm = re.match(r"(?:\s*:[^\s]+)+", tail)
        labels = tuple(re.findall(r":([^\s]+)", lm.group(0))) if lm else ()
        # Labels can be followed by attributes, and attributes can contain
        # quoted text.  Remove label tokens before parsing the attribute map.
        rest = tail[lm.end():] if lm else tail
        old = vertices.get(ident)
        if old is None:
            vertices[ident] = Vertex(ident, labels, _fields(rest))
        else:
            # Some fixtures declare a vertex before and after an edge.  Merge
            # declarations so the raw graph is never silently discarded.
            merged_labels = tuple(dict.fromkeys(old.labels + labels))
            merged_attrs = dict(old.attrs)
            merged_attrs.update(_fields(rest))
            vertices[ident] = Vertex(ident, merged_labels, merged_attrs)
    return GraphFixture(path.stem, path, vertices, edges,
                        hashlib.sha256(raw).hexdigest())


def discover_data_tests(root: Path) -> list[GraphFixture]:
    """Return every graph fixture whose directory starts with ``data_test``."""
    out = []
    for qm in sorted(root.glob("**/test_suites/data_test*/data_test*.qm")):
        out.append(parse_qm(qm))
    return out


def _balanced(text: str, pos: int) -> tuple[str, int]:
    if text[pos] != "(": raise ValueError("expected parenthesis")
    depth, quote, i = 0, None, pos
    while i < len(text):
        c = text[i]
        if quote:
            if c == quote and (i == 0 or text[i - 1] != "\\"): quote = None
        elif c in "\"'": quote = c
        elif c == "(": depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0: return text[pos + 1:i], i + 1
        i += 1
    raise ValueError("unclosed path expression")


def _top_split(text: str, sep: str) -> list[str]:
    out, start, depth, quote = [], 0, 0, None
    for i, c in enumerate(text):
        if quote:
            if c == quote and (i == 0 or text[i - 1] != "\\"): quote = None
        elif c in "\"'": quote = c
        elif c == "(": depth += 1
        elif c == ")": depth -= 1
        elif c == sep and depth == 0:
            out.append(text[start:i].strip()); start = i + 1
    out.append(text[start:].strip())
    return [x for x in out if x]


def parse_path(expression: str) -> tuple[PathAtom, ...]:
    expression = expression.strip()
    if expression.startswith("("):
        body, end = _balanced(expression, 0)
        if expression[end:].strip() in ("", "+", "*"):
            suffix = expression[end:].strip()
            # A parenthesized sequence is a group; an atom with a label/guard
            # is a node or edge.  This distinction is enough for all fixtures.
            if _top_split(body, "/") != [body] or "|" in body or body.startswith("^"):
                return (PathAtom(body, "group", repeat=suffix,
                                 children=parse_path(body)),)
            inv = body.lstrip().startswith("^")
            atom = body.lstrip()[1:].strip() if inv else body.strip()
            kind = "edge" if atom.startswith(":") else "node"
            gm = re.search(r"\{(.*)\}", atom, re.S)
            return (PathAtom(atom, kind, inv, suffix,
                             gm.group(1).strip() if gm else ""),)
    parts = _top_split(expression, "/")
    if len(parts) > 1:
        out: list[PathAtom] = []
        for part in parts: out.extend(parse_path(part))
        return tuple(out)
    parts = _top_split(expression, "|")
    if len(parts) > 1:
        children = tuple(a for part in parts for a in parse_path(part))
        return (PathAtom(expression, "group", children=children),)
    if expression.startswith("^"):
        children = parse_path(expression[1:].strip())
        return (PathAtom(expression[1:].strip(), "group", True,
                         children=children),)
    raise ValueError(f"unsupported path expression: {expression!r}")


def parse_text(text: str, path: Path | None = None) -> QueryFixture:
    raw = text.encode("utf-8")
    compact = re.sub(r"//.*", "", text).replace("\n", " ")
    m = re.search(r"MATCH\s*\(([^)]*)\)\s*=\[\s*DATA_TEST\s+([^\]]+)\]\s*=>\s*\(([^)]*)\)", compact, re.I)
    if not m: raise ValueError(f"{path or '<text>'}: DATA_TEST MATCH not understood")
    start, body, end = m.groups()
    tokens = body.strip().split(None, 3)
    if len(tokens) < 3: raise ValueError(f"{path or '<text>'}: malformed DATA_TEST header")
    kind, profile = tokens[:2]
    rest = " ".join(tokens[2:])
    register = None
    if rest.startswith("?"):
        register, rest = rest.split(None, 1)
    expression = rest.strip()
    ret = re.search(r"RETURN\s+(.+?)(?:\s+LIMIT\s+(\d+))?\s*$", compact, re.I)
    if not ret: raise ValueError(f"{path or '<text>'}: RETURN clause not understood")
    returns = tuple(x.strip().lstrip("?") for x in ret.group(1).split(","))
    return QueryFixture(path or Path("<text>"), hashlib.sha256(raw).hexdigest(), start.strip(), end.strip(),
                        f"{kind}_{profile}", register, expression, parse_path(expression),
                        returns, int(ret.group(2)) if ret.group(2) else None)


def parse_mql(path: Path) -> QueryFixture:
    return parse_text(path.read_text(encoding="utf-8"), path)


def discover_queries(root: Path) -> list[QueryFixture]:
    return [parse_mql(p) for p in sorted(root.glob("**/test_suites/data_test*/queries/*.mql"))]


def discover_raw_queries(root: Path) -> list[RawQuery]:
    return [RawQuery(p, hashlib.sha256(p.read_bytes()).hexdigest(),
                     p.read_text(encoding="utf-8"))
            for p in sorted(root.glob("**/test_suites/data_test*/queries/*.mql"))]


__all__ = ["Vertex", "Edge", "GraphFixture", "PathAtom", "QueryFixture", "RawQuery",
           "parse_qm", "parse_text", "parse_mql", "discover_data_tests",
           "discover_queries", "discover_raw_queries"]
