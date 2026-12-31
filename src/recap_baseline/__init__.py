"""Bounded WALK comparison harness pairing MillenniumDB with official ReCAP."""
from __future__ import annotations

import importlib.util
import os
import re
import sys
from pathlib import Path
from typing import Any

UPSTREAM_RECAP_COMMIT = "225f94b643a6dbba9f582d9d21eb1b3091daaee5"
EVAL_ROOT = Path(__file__).resolve().parents[2]
WORKSPACE_ROOT = EVAL_ROOT.parent
DEFAULT_MILLENNIUM_ROOT = Path(
    os.environ.get("MILLENNIUM_ROOT", str(WORKSPACE_ROOT / "MillenniumDB"))
)
DEFAULT_QUERY_SUITE_PATH = Path(
    os.environ.get(
        "MILLENNIUM_QUERY_SUITE",
        str(DEFAULT_MILLENNIUM_ROOT / "evaluation" / "query_suite.py"),
    )
)
DEFAULT_SCRATCH_DIR = WORKSPACE_ROOT / ".tmp" / "recap-bounded"
DEFAULT_DATA_ROOT = EVAL_ROOT / "runs" / ".millennium-full" / "data"
DEFAULT_TRUTH_PATH = WORKSPACE_ROOT / "review" / "dq-v2" / "instances.csv.gz"

DATASET_ALIASES = {
    "soc-pokec": "pokec",
    "icij-paradise": "paradise",
}

_EDGE_SELECTOR_RE = re.compile(r"^(\^?):([A-Za-z_][A-Za-z0-9_]*)$")
_QUERY_SUITE_MOD: Any = None


def ensure_scratch_env(scratch_dir: Path | str | None = None) -> Path:
    """Create workspace-local scratch dir and redirect temp env vars away from /tmp."""
    target = Path(scratch_dir).resolve() if scratch_dir is not None else DEFAULT_SCRATCH_DIR.resolve()
    target.mkdir(parents=True, exist_ok=True)
    target_str = str(target)
    for var in ("TMPDIR", "TMP", "TEMP", "GOTMPDIR", "SQLITE_TMPDIR"):
        current = os.environ.get(var, "")
        if not current or current.startswith("/tmp") or current.startswith("/var/tmp"):
            os.environ[var] = target_str
    return target


def canonical_dataset_name(graph_name: str) -> str:
    return DATASET_ALIASES.get(graph_name, graph_name)


def load_query_suite(query_suite_path: Path | None = None) -> Any:
    """Load MillenniumDB's authoritative query_suite.py without modifying it."""
    global _QUERY_SUITE_MOD
    path = Path(query_suite_path) if query_suite_path is not None else DEFAULT_QUERY_SUITE_PATH
    if query_suite_path is None and _QUERY_SUITE_MOD is not None:
        return _QUERY_SUITE_MOD
    spec = importlib.util.spec_from_file_location("_cpq_recap_query_suite", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load query_suite.py from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    if query_suite_path is None:
        _QUERY_SUITE_MOD = mod
    return mod


def load_dataset_spec(graph_name: str, query_suite_path: Path | None = None) -> Any:
    """Return the authoritative DatasetQuerySpec for a dataset name or alias."""
    qs = load_query_suite(query_suite_path)
    canon = canonical_dataset_name(graph_name)
    if canon not in qs.QUERY_SPECS:
        raise ValueError(f"Unknown dataset {graph_name!r}; expected one of {sorted(qs.QUERY_SPECS)}")
    return qs.QUERY_SPECS[canon]


def parse_edge_selector(label: str) -> tuple[str, bool]:
    """Parse ':KIND' or '^:KIND' into (kind, is_reverse)."""
    match = _EDGE_SELECTOR_RE.match(label)
    if not match:
        raise ValueError(f"Unrecognized edge selector {label!r}")
    return match.group(2), bool(match.group(1))


def normalize_start_id(raw_id: object) -> str:
    """Normalize a node identifier string to match cpq_nodes.qm_id (e.g. 'N95099')."""
    text = str(raw_id).strip()
    if not text:
        raise ValueError("Empty start_id")
    if text.startswith("N"):
        return text
    if text.isdigit():
        return f"N{text}"
    return text


def start_id_number(raw_id: object) -> str:
    """Strip a single leading 'N' for MQL '(N<id>)' formatting."""
    text = str(raw_id).strip()
    return text[1:] if text.startswith("N") else text


def normalize_shape(shape: str) -> str:
    """Normalize shape identifiers ('Q3'/'regular03'/'3' -> 'Q3', 'Q4'/'regular04'/'4' -> 'Q4')."""
    s = str(shape).strip().upper()
    if s in {"Q3", "REGULAR03", "3"}:
        return "Q3"
    if s in {"Q4", "REGULAR04", "4"}:
        return "Q4"
    raise ValueError(f"Unsupported shape {shape!r}; expected Q3 or Q4")


def shape_to_template_id(shape: str) -> int:
    return 3 if normalize_shape(shape) == "Q3" else 4


__all__ = [
    "UPSTREAM_RECAP_COMMIT",
    "EVAL_ROOT",
    "WORKSPACE_ROOT",
    "DEFAULT_MILLENNIUM_ROOT",
    "DEFAULT_QUERY_SUITE_PATH",
    "DEFAULT_SCRATCH_DIR",
    "DEFAULT_DATA_ROOT",
    "DEFAULT_TRUTH_PATH",
    "ensure_scratch_env",
    "canonical_dataset_name",
    "load_query_suite",
    "load_dataset_spec",
    "parse_edge_selector",
    "normalize_start_id",
    "start_id_number",
    "normalize_shape",
    "shape_to_template_id",
]
