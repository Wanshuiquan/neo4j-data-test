#!/usr/bin/env python3
"""CLI entrypoint for MDB vs. official ReCAP bounded-WALK comparison."""
from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

EVAL_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = EVAL_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from recap_baseline import (  # noqa: E402
    DEFAULT_DATA_ROOT,
    DEFAULT_MILLENNIUM_ROOT,
    DEFAULT_SCRATCH_DIR,
    DEFAULT_TRUTH_PATH,
    ensure_scratch_env,
    normalize_shape,
)
from recap_baseline.runner import RunOptions, WorkloadConfig, run_comparison  # noqa: E402


def _stage_workloads(stage: str) -> list[WorkloadConfig]:
    key = stage.upper()
    out: list[WorkloadConfig] = []
    if "A" in key:
        out.append(WorkloadConfig(graph="ldbc01", shape="Q3", hop_bound=3))
    if "B" in key:
        out.append(WorkloadConfig(graph="ldbc01", shape="Q4", hop_bound=6))
        out.append(WorkloadConfig(graph="ldbc01", shape="Q4", hop_bound=3))
    if "C" in key:
        out.append(WorkloadConfig(graph="paradise", shape="Q3", hop_bound=3))
        out.append(WorkloadConfig(graph="paradise", shape="Q4", hop_bound=6))
        out.append(WorkloadConfig(graph="paradise", shape="Q4", hop_bound=3))
    if not out or any(ch not in "ABC" for ch in key):
        raise ValueError(f"Unsupported --stage {stage!r}; use combinations of A, B, C")
    return out


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--stage", default=None, help="Preset stage: A, B, C, AB, BC, or ABC")
    p.add_argument("--graphs", default=None, help="Comma-separated graphs (e.g. ldbc01,paradise)")
    p.add_argument("--shapes", default=None, help="Comma-separated shapes (e.g. Q3,Q4)")
    p.add_argument("--hop-bounds", default=None, help="Comma-separated hop bounds (e.g. 3,6)")
    p.add_argument(
        "--engines",
        default="mdb,recap_official",
        help="Comma-separated engines: mdb,recap_official,recap_style_sql,remp_bounded_union_sql",
    )
    p.add_argument("--run-id", default=None, help="Run ID under runs/recap-bounded-<run-id>/")
    p.add_argument("--output-dir", type=Path, default=None, help="Explicit output directory")
    p.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p.add_argument("--millennium-root", type=Path, default=DEFAULT_MILLENNIUM_ROOT)
    p.add_argument("--truth-path", type=Path, default=DEFAULT_TRUTH_PATH)
    p.add_argument("--scratch-dir", type=Path, default=DEFAULT_SCRATCH_DIR)
    p.add_argument("--upstream-repo-dir", type=Path, default=None)
    p.add_argument("--timeout-seconds", type=float, default=10.0)
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--warmup-count", type=int, default=3)
    p.add_argument("--limit-starts", type=int, default=100)
    p.add_argument("--duckdb-threads", type=int, default=4)
    p.add_argument("--duckdb-memory-limit", default="12GB")
    p.add_argument("--real-type", choices=("decimal", "double"), default="decimal")
    p.add_argument("--mdb-port", type=int, default=18088)
    p.add_argument("--no-verify-oracle", action="store_true")
    p.add_argument("--allow-discrepancies", action="store_true")
    p.add_argument("--diagnostics", action="store_true")
    p.add_argument("--no-validate-recap-agg", action="store_true")
    p.add_argument("--python-bin", default=None, help="Python executable for DuckDB worker")
    return p.parse_args()


def main() -> int:
    args = _parse_args()
    scratch = ensure_scratch_env(args.scratch_dir)

    if args.stage:
        workloads = _stage_workloads(args.stage)
        if args.shapes:
            allowed_shapes = {normalize_shape(s) for s in args.shapes.split(",") if s.strip()}
            workloads = [w for w in workloads if w.shape in allowed_shapes]
        if args.hop_bounds:
            allowed_bounds = {int(x) for x in args.hop_bounds.split(",") if x.strip()}
            workloads = [w for w in workloads if w.hop_bound in allowed_bounds]
    elif args.graphs and args.shapes and args.hop_bounds:
        workloads = [
            WorkloadConfig(graph=g.strip(), shape=normalize_shape(s), hop_bound=int(h))
            for g in args.graphs.split(",")
            if g.strip()
            for s in args.shapes.split(",")
            if s.strip()
            for h in args.hop_bounds.split(",")
            if h.strip()
        ]
    else:
        raise SystemExit("Specify --stage (A/B/C/AB/ABC) or all of --graphs, --shapes, --hop-bounds")

    if not workloads:
        raise SystemExit("No workloads selected after filtering")

    engines = tuple(e.strip() for e in args.engines.split(",") if e.strip())
    valid_engines = {"mdb", "recap_official", "recap_style_sql", "remp_bounded_union_sql"}
    bad = [e for e in engines if e not in valid_engines]
    if bad:
        raise SystemExit(f"Unsupported engine(s): {bad}; valid: {sorted(valid_engines)}")

    if args.output_dir is not None:
        output_dir = args.output_dir
    else:
        run_id = args.run_id or dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
        output_dir = EVAL_ROOT / "runs" / f"recap-bounded-{run_id}"

    opts = RunOptions(
        workloads=tuple(workloads),
        engines=engines,
        output_dir=output_dir,
        data_root=args.data_root,
        millennium_root=args.millennium_root,
        truth_path=args.truth_path,
        scratch_dir=scratch,
        upstream_repo_dir=args.upstream_repo_dir,
        timeout_seconds=args.timeout_seconds,
        repeats=args.repeats,
        warmup_count=args.warmup_count,
        limit_starts=args.limit_starts,
        duckdb_threads=args.duckdb_threads,
        duckdb_memory_limit=args.duckdb_memory_limit,
        real_type=args.real_type,
        mdb_port=args.mdb_port,
        verify_oracle=not args.no_verify_oracle,
        allow_discrepancies=args.allow_discrepancies,
        diagnostics=args.diagnostics,
        python_bin=args.python_bin,
        validate_recap_agg=not args.no_validate_recap_agg,
    )
    summary = run_comparison(opts)
    md_path = output_dir / "summary.md"
    if md_path.exists():
        print(md_path.read_text(encoding="utf-8"), end="")
    print(f"\n[recap-bounded] Output written to: {output_dir}")
    print(f"[recap-bounded] Discrepancies: {summary['discrepancy_count']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
