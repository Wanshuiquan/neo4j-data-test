"""Lossless Quad Model (`.qm`) graph parser with virtual literal-attribute resolution."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re
from typing import Any


ScalarValue = UnionValue = int | float | str | bool


@dataclass(frozen=True)
class QmNode:
    """A vertex in a `.qm` Quad Model graph."""
    id: str
    labels: tuple[str, ...] = ()
    props: dict[str, Any] = field(default_factory=dict)
    is_literal: bool = False
    literal_value: Any = None


@dataclass(frozen=True)
class QmEdge:
    """A directed edge in a `.qm` Quad Model graph."""
    edge_id: int
    src: str
    dst: str
    label: str
    props: dict[str, Any] = field(default_factory=dict)
    is_literal_attr_edge: bool = False


@dataclass
class QmGraph:
    """Lossless in-memory representation of a `.qm` Quad Model graph.

    Preserves:
      - Arbitrary vertex IDs (`P1`, `NAME1`, `V1`, `H1`, and literal IDs like `100`, `"JJ"`, `1.88`)
      - Multi-labeled and unlabeled vertices
      - Mixed-type inline properties on both vertices and edges
      - All raw edges (including literal attribute edges like `P2->1.88 :stars type:"value"`)
      - Virtual node attributes resolved from literal attribute edges (`resolved_node_props`)
    """
    name: str
    nodes: dict[str, QmNode]
    edges: list[QmEdge]
    source_path: Path | None = None
    source_sha256: str = ""
    _out_index: dict[str, list[QmEdge]] = field(default_factory=dict, repr=False)
    _in_index: dict[str, list[QmEdge]] = field(default_factory=dict, repr=False)
    _resolved_props_cache: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self._out_index = {nid: [] for nid in self.nodes}
        self._in_index = {nid: [] for nid in self.nodes}
        for edge in self.edges:
            self._out_index.setdefault(edge.src, []).append(edge)
            self._in_index.setdefault(edge.dst, []).append(edge)
        self._resolved_props_cache.clear()

    def out_edges(self, node_id: str, label: str | None = None) -> list[QmEdge]:
        edges = self._out_index.get(node_id, [])
        if label is None:
            return list(edges)
        return [e for e in edges if e.label == label]

    def in_edges(self, node_id: str, label: str | None = None) -> list[QmEdge]:
        edges = self._in_index.get(node_id, [])
        if label is None:
            return list(edges)
        return [e for e in edges if e.label == label]

    def incident_edges(self, node_id: str, label: str, direction: str) -> list[tuple[QmEdge, str]]:
        """Return `(edge, target_node_id)` pairs for `direction in ('out', 'in')`."""
        if direction == "out":
            return [(e, e.dst) for e in self.out_edges(node_id, label)]
        if direction == "in":
            return [(e, e.src) for e in self.in_edges(node_id, label)]
        raise ValueError(f"Unsupported edge direction: {direction!r}")

    def has_label(self, node_id: str, label: str) -> bool:
        node = self.nodes.get(node_id)
        if node is None:
            return False
        if not label:
            return True
        return label in node.labels

    def resolved_node_props(self, node_id: str) -> dict[str, Any]:
        """Return merged inline properties + literal-attribute-edge virtual properties.

        Matches MDB `query_property(obj_id, key_id)` in `query_data.h`:
        inline properties take precedence; otherwise an outgoing edge with
        `type == "value"` and label `key` supplies the literal target's value.
        """
        cached = self._resolved_props_cache.get(node_id)
        if cached is not None:
            return dict(cached)
        node = self.nodes.get(node_id)
        if node is None:
            return {}
        merged = dict(node.props)
        for edge in self._out_index.get(node_id, []):
            if edge.is_literal_attr_edge and edge.label not in merged:
                target = self.nodes.get(edge.dst)
                if target is not None and target.is_literal:
                    merged[edge.label] = target.literal_value
                else:
                    merged[edge.label] = _parse_scalar(edge.dst)
        self._resolved_props_cache[node_id] = merged
        return dict(merged)

    def resolved_edge_props(self, edge: QmEdge) -> dict[str, Any]:
        """Return inline properties of `edge`."""
        return dict(edge.props)

    def object_edges(self) -> list[QmEdge]:
        """Return edges excluding `type:"value"` literal attribute edges."""
        return [e for e in self.edges if not e.is_literal_attr_edge]

    def literal_attr_edges(self) -> list[QmEdge]:
        """Return only `type:"value"` literal attribute edges."""
        return [e for e in self.edges if e.is_literal_attr_edge]

    def non_literal_nodes(self) -> list[QmNode]:
        """Return named/object vertices (excluding pure literal value vertices)."""
        return [n for n in self.nodes.values() if not n.is_literal]

    def all_node_labels(self) -> frozenset[str]:
        out: set[str] = set()
        for n in self.nodes.values():
            out.update(n.labels)
        return frozenset(out)

    def all_edge_labels(self) -> frozenset[str]:
        return frozenset(e.label for e in self.edges)

    def all_node_prop_keys(self) -> frozenset[str]:
        out: set[str] = set()
        for nid in self.nodes:
            out.update(self.resolved_node_props(nid).keys())
        return frozenset(out)

    def all_edge_prop_keys(self) -> frozenset[str]:
        out: set[str] = set()
        for e in self.edges:
            out.update(e.props.keys())
        return frozenset(out)


_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?$")
_INT_RE = re.compile(r"^[+-]?\d+$")
_PROP_RE = re.compile(
    r'([A-Za-z_][\w-]*)\s*:\s*("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|\S+)'
)
_EDGE_LINE_RE = re.compile(
    r'^("(?:\\.|[^"\\])*"|\S+)->("(?:\\.|[^"\\])*"|\S+)\s*(.*)$'
)
_NODE_LINE_RE = re.compile(r'^("(?:\\.|[^"\\])*"|\S+)\s*(.*)$')


def _unquote(text: str) -> str:
    quote = text[0]
    inner = text[1:-1]
    return inner.replace(f"\\{quote}", quote).replace("\\\\", "\\")


def _parse_scalar(text: str) -> Any:
    s = text.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return _unquote(s)
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if _INT_RE.fullmatch(s):
        return int(s)
    if _NUM_RE.fullmatch(s):
        return float(s)
    return s


def _is_literal_ident(ident: str) -> tuple[bool, Any]:
    s = ident.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return True, _unquote(s)
    low = s.lower()
    if low == "true":
        return True, True
    if low == "false":
        return True, False
    if _INT_RE.fullmatch(s):
        return True, int(s)
    if _NUM_RE.fullmatch(s):
        return True, float(s)
    return False, None


def _parse_props(text: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for m in _PROP_RE.finditer(text):
        out[m.group(1)] = _parse_scalar(m.group(2))
    return out


def _make_default_node(ident: str) -> QmNode:
    is_lit, val = _is_literal_ident(ident)
    return QmNode(id=ident, labels=(), props={}, is_literal=is_lit, literal_value=val)


def parse_qm_text(text: str, *, name: str = "<memory>", source_path: Path | None = None) -> QmGraph:
    """Parse a `.qm` Quad Model graph string losslessly."""
    raw_bytes = text.encode("utf-8")
    nodes: dict[str, QmNode] = {}
    edges: list[QmEdge] = []
    next_edge_id = 0

    for line_no, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue

        em = _EDGE_LINE_RE.match(line)
        if em:
            src, dst, tail = em.groups()
            lm = re.search(r":([^\s]+)", tail)
            if not lm:
                raise ValueError(f"{name}:{line_no}: edge missing :label: {line!r}")
            label = lm.group(1)
            props = _parse_props(tail[lm.end():])
            is_lit_edge = props.get("type") == "value"
            edges.append(
                QmEdge(
                    edge_id=next_edge_id,
                    src=src,
                    dst=dst,
                    label=label,
                    props=props,
                    is_literal_attr_edge=is_lit_edge,
                )
            )
            next_edge_id += 1
            nodes.setdefault(src, _make_default_node(src))
            nodes.setdefault(dst, _make_default_node(dst))
            continue

        vm = _NODE_LINE_RE.match(line)
        if not vm:
            raise ValueError(f"{name}:{line_no}: invalid vertex line: {line!r}")
        ident, tail = vm.groups()
        # Labels are leading :label tokens before key:value properties.
        lm = re.match(r"^(?:\s*:[^\s]+)+", tail)
        labels = tuple(re.findall(r":([^\s]+)", lm.group(0))) if lm else ()
        rest = tail[lm.end():] if lm else tail
        props = _parse_props(rest)
        is_lit, val = _is_literal_ident(ident)

        old = nodes.get(ident)
        if old is None:
            nodes[ident] = QmNode(
                id=ident,
                labels=labels,
                props=props,
                is_literal=is_lit,
                literal_value=val,
            )
        else:
            merged_labels = tuple(dict.fromkeys(old.labels + labels))
            merged_props = dict(old.props)
            merged_props.update(props)
            nodes[ident] = QmNode(
                id=ident,
                labels=merged_labels,
                props=merged_props,
                is_literal=old.is_literal and not merged_labels and not merged_props,
                literal_value=old.literal_value,
            )

    return QmGraph(
        name=name,
        nodes=nodes,
        edges=edges,
        source_path=source_path,
        source_sha256=hashlib.sha256(raw_bytes).hexdigest(),
    )


def parse_qm_file(path: str | Path) -> QmGraph:
    """Parse a `.qm` file from disk."""
    p = Path(path)
    raw = p.read_bytes()
    graph = parse_qm_text(raw.decode("utf-8"), name=p.stem, source_path=p)
    graph.source_sha256 = hashlib.sha256(raw).hexdigest()
    return graph


__all__ = [
    "QmNode",
    "QmEdge",
    "QmGraph",
    "parse_qm_text",
    "parse_qm_file",
]
