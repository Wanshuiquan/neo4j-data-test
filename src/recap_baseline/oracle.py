"""Independent exact bounded-WALK oracle and dq-v2 truth verification."""
from __future__ import annotations

import csv
import gzip
from collections import deque
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

import duckdb

from . import (
    canonical_dataset_name,
    ensure_scratch_env,
    normalize_shape,
    parse_edge_selector,
    shape_to_template_id,
)


def _to_decimal(val: Any) -> Decimal | None:
    if val is None:
        return None
    if isinstance(val, Decimal):
        return val
    if isinstance(val, int):
        return Decimal(val)
    return Decimal(str(val))


@dataclass(frozen=True)
class OracleAnswer:
    hit: bool
    min_hops: int | None
    witness_nodes: tuple[str, ...] | None = None
    witness_slots: tuple[int, ...] | None = None


@dataclass(frozen=True)
class _Box:
    u_lo: Decimal
    u_hi: Decimal
    v_lo: Decimal
    v_hi: Decimal

    def contains(self, other: "_Box") -> bool:
        return (
            self.u_lo <= other.u_lo
            and self.u_hi >= other.u_hi
            and self.v_lo <= other.v_lo
            and self.v_hi >= other.v_hi
        )


def _shape_automaton(shape: str) -> tuple[dict[int, list[tuple[int, int]]], frozenset[int]]:
    norm = normalize_shape(shape)
    if norm == "Q3":
        return {0: [(1, 1)], 1: [(2, 2)], 2: [(3, 3)], 3: []}, frozenset({3})
    if norm == "Q4":
        return {0: [(1, 0), (2, 1)], 1: []}, frozenset({1})
    raise ValueError(f"Unsupported shape: {shape!r}")


class BoundedWalkOracle:
    """Independent exact Decimal BFS oracle for D1 simple Q3/Q4 bounded WALK."""

    def __init__(
        self,
        *,
        spec: Any,
        nodes: dict[int, tuple[str, int, Decimal | None, Decimal | None]],
        qm_to_id: dict[str, int],
        adj: dict[int, dict[int, list[int]]],
    ) -> None:
        self.spec = spec
        self.threshold = _to_decimal(spec.two_d_threshold)
        assert self.threshold is not None
        self.nodes = nodes
        self.qm_to_id = qm_to_id
        self.adj = adj

    @classmethod
    def from_duckdb(
        cls,
        db_path: Path | str,
        spec: Any,
        *,
        scratch_dir: Path | None = None,
    ) -> "BoundedWalkOracle":
        scratch = ensure_scratch_env(scratch_dir)
        cfg = {
            "temp_directory": str(scratch / "oracle-duckdb"),
            "threads": 4,
            "preserve_insertion_order": False,
        }
        labels = tuple(spec.node_labels)
        slots = [parse_edge_selector(edge) for edge in spec.edge_labels]

        with duckdb.connect(str(db_path), read_only=True, config=cfg) as con:
            nodes: dict[int, tuple[str, int, Decimal | None, Decimal | None]] = {}
            qm_to_id: dict[str, int] = {}
            for nid, qm_id, raw_labels, x, y in con.execute(
                "SELECT id, qm_id, replace(labels, ':', '|'), x, y FROM cpq_nodes"
            ).fetchall():
                label_str = raw_labels or ""
                mask = 0
                for idx, lbl in enumerate(labels):
                    if f"|{lbl}|" in label_str:
                        mask |= 1 << idx
                nid_int = int(nid)
                qm_str = str(qm_id) if qm_id is not None else str(nid_int)
                if qm_id is not None:
                    qm_to_id[qm_str] = nid_int
                if mask:
                    nodes[nid_int] = (qm_str, mask, _to_decimal(x), _to_decimal(y))

            adj: dict[int, dict[int, list[int]]] = {1: {}, 2: {}, 3: {}}
            for slot_idx, (kind, is_reverse) in enumerate(slots, 1):
                req_bit = 1 << slot_idx
                rows = con.execute(
                    "SELECT src, dst FROM cpq_edges WHERE kind = ?", [kind]
                ).fetchall()
                slot_adj = adj[slot_idx]
                for src, dst in rows:
                    u, v = (int(dst), int(src)) if is_reverse else (int(src), int(dst))
                    nv = nodes.get(v)
                    if nv is not None and (nv[1] & req_bit):
                        slot_adj.setdefault(u, []).append(v)

        return cls(spec=spec, nodes=nodes, qm_to_id=qm_to_id, adj=adj)

    def solve_start(
        self,
        start_id: str,
        shape: str,
        hop_bound: int,
        *,
        constraint: str = "D1",
        profile: str = "simple",
    ) -> OracleAnswer:
        if constraint != "D1" or profile != "simple":
            raise ValueError(f"Oracle only implements D1 simple, got {constraint} {profile}")
        if hop_bound < 0:
            raise ValueError(f"hop_bound must be >= 0, got {hop_bound}")

        trans, accepting = _shape_automaton(shape)
        vid = self.qm_to_id.get(start_id)
        if vid is None:
            return OracleAnswer(hit=False, min_hops=None)
        node = self.nodes.get(vid)
        if node is None:
            return OracleAnswer(hit=False, min_hops=None)
        qm_str, mask, x0, y0 = node
        if not (mask & 1) or x0 is None or y0 is None:
            return OracleAnswer(hit=False, min_hops=None)

        c = self.threshold
        b0 = _Box(x0 + y0 - c, x0 + y0 + c, x0 - y0 - c, x0 - y0 + c)
        if b0.u_lo > b0.u_hi or b0.v_lo > b0.v_hi:
            return OracleAnswer(hit=False, min_hops=None)

        if 0 in accepting:
            return OracleAnswer(hit=True, min_hops=0, witness_nodes=(qm_str,), witness_slots=())

        # Each entry in queue: (depth, node_id, state, box, parent_idx, via_slot)
        states: list[tuple[int, int, int, _Box, int | None, int | None]] = [
            (0, vid, 0, b0, None, None)
        ]
        # seen[(node_id, automaton_state)] = list of (depth, box).
        # Because BFS expands depths in non-decreasing order, an existing
        # (d_prev, box_prev) with d_prev <= nd and box_prev.contains(nb)
        # strictly dominates (nd, nb) while preserving shortest witness length.
        seen: dict[tuple[int, int], list[tuple[int, _Box]]] = {(vid, 0): [(0, b0)]}
        head = 0

        def _reconstruct(idx: int) -> tuple[tuple[str, ...], tuple[int, ...]]:
            rev_nodes: list[str] = []
            rev_slots: list[int] = []
            cur: int | None = idx
            while cur is not None:
                _d, n_id, _st, _bx, parent_idx, via_slot = states[cur]
                rev_nodes.append(self.nodes[n_id][0])
                if via_slot is not None:
                    rev_slots.append(via_slot)
                cur = parent_idx
            rev_nodes.reverse()
            rev_slots.reverse()
            return tuple(rev_nodes), tuple(rev_slots)

        while head < len(states):
            depth, u, st, box, _parent, _slot = states[head]
            cur_idx = head
            head += 1
            if depth >= hop_bound:
                continue
            nd = depth + 1
            for slot, next_st in trans[st]:
                for w in self.adj[slot].get(u, ()):
                    _wqm, _wmask, wx, wy = self.nodes[w]
                    if wx is None or wy is None:
                        continue
                    nulo = max(box.u_lo, wx + wy - c)
                    nuhi = min(box.u_hi, wx + wy + c)
                    if nulo > nuhi:
                        continue
                    nvlo = max(box.v_lo, wx - wy - c)
                    nvhi = min(box.v_hi, wx - wy + c)
                    if nvlo > nvhi:
                        continue
                    nb = _Box(nulo, nuhi, nvlo, nvhi)
                    if next_st in accepting:
                        nodes_path, slots_path = _reconstruct(cur_idx)
                        return OracleAnswer(
                            hit=True,
                            min_hops=nd,
                            witness_nodes=nodes_path + (self.nodes[w][0],),
                            witness_slots=slots_path + (slot,),
                        )
                    if nd >= hop_bound or not trans[next_st]:
                        continue
                    key = (w, next_st)
                    existing = seen.setdefault(key, [])
                    if any(prev_d <= nd and prev_b.contains(nb) for prev_d, prev_b in existing):
                        continue
                    existing[:] = [
                        (prev_d, prev_b)
                        for prev_d, prev_b in existing
                        if not (prev_d == nd and nb.contains(prev_b))
                    ]
                    existing.append((nd, nb))
                    states.append((nd, w, next_st, nb, cur_idx, slot))

        return OracleAnswer(hit=False, min_hops=None)


def load_dq_v2_unbounded_truth(
    truth_csv_gz: Path | str,
    dataset: str,
    *,
    constraint: str = "D1",
    profile: str = "simple",
    shape: str,
) -> dict[str, bool]:
    """Load frozen unbounded ground truth from review/dq-v2/instances.csv.gz."""
    canon_ds = canonical_dataset_name(dataset)
    d_num = constraint.removeprefix("D")
    q_num = str(shape_to_template_id(shape))
    out: dict[str, bool] = {}
    with gzip.open(Path(truth_csv_gz), "rt", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if (
                row["dataset"] == canon_ds
                and row["D"] == d_num
                and row["Q"] == q_num
                and row["profile"] == profile
            ):
                out[row["start_id"]] = row["expected_hit"] == "1"
    return out


def verify_monotonicity_and_q3_truth(
    *,
    dataset: str,
    starts: Iterable[str],
    oracle_results: dict[tuple[str, int, str], OracleAnswer],
    truth_csv_gz: Path | str,
    constraint: str = "D1",
    profile: str = "simple",
) -> dict[str, Any]:
    """Verify Q3 matches dq-v2 truth and Q4 positives are monotone in H <= unbounded."""
    start_list = list(starts)
    report: dict[str, Any] = {
        "q3_checked": 0,
        "q3_mismatches": [],
        "q4_monotonicity_violations": [],
        "q4_unbounded_violations": [],
    }

    q3_keys = [(s, h, sid) for (s, h, sid) in oracle_results if s == "Q3" and h == 3]
    if q3_keys:
        dq_q3 = load_dq_v2_unbounded_truth(
            truth_csv_gz, dataset, constraint=constraint, profile=profile, shape="Q3"
        )
        for sid in start_list:
            key = ("Q3", 3, sid)
            if key not in oracle_results:
                continue
            expected = dq_q3.get(sid)
            if expected is None:
                report["q3_mismatches"].append(
                    {"start_id": sid, "oracle": oracle_results[key].hit, "dq_v2": None}
                )
            elif oracle_results[key].hit != expected:
                report["q3_mismatches"].append(
                    {"start_id": sid, "oracle": oracle_results[key].hit, "dq_v2": expected}
                )
            report["q3_checked"] += 1

    q4_bounds = sorted({h for (s, h, _sid) in oracle_results if s == "Q4"})
    if q4_bounds:
        dq_q4 = load_dq_v2_unbounded_truth(
            truth_csv_gz, dataset, constraint=constraint, profile=profile, shape="Q4"
        )
        for i in range(len(q4_bounds) - 1):
            lo_h, hi_h = q4_bounds[i], q4_bounds[i + 1]
            for sid in start_list:
                lo_ans = oracle_results.get(("Q4", lo_h, sid))
                hi_ans = oracle_results.get(("Q4", hi_h, sid))
                if lo_ans is not None and hi_ans is not None and lo_ans.hit and not hi_ans.hit:
                    report["q4_monotonicity_violations"].append(
                        {"start_id": sid, "lo_h": lo_h, "hi_h": hi_h}
                    )
        for h in q4_bounds:
            for sid in start_list:
                ans = oracle_results.get(("Q4", h, sid))
                unb = dq_q4.get(sid)
                if ans is not None and unb is not None and ans.hit and not unb:
                    report["q4_unbounded_violations"].append(
                        {"start_id": sid, "hop_bound": h, "oracle": ans.hit, "dq_v2_unbounded": unb}
                    )

    if (
        report["q3_mismatches"]
        or report["q4_monotonicity_violations"]
        or report["q4_unbounded_violations"]
    ):
        raise AssertionError(f"Oracle truth gate failed for {dataset}: {report}")
    return report
