#!/usr/bin/env python3
"""Summarize DuckPGQ CREATE/path/DROP protocol runs.

The input is the standalone verifier's JSON shape.  This script deliberately
keeps setup and path timings separate and computes latency statistics only from
successful rows; a timeout or memory kill is not a zero-latency observation.
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
from collections import Counter
from pathlib import Path
from typing import Any


def _num(value: Any) -> float | None:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _metric(row: dict[str, Any], *names: str) -> float | None:
    for name in names:
        value = _num(row.get(name))
        if value is not None:
            return value
    return None


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    return statistics.quantiles(values, n=100, method="inclusive")[int(percentile) - 1]


def _summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    statuses = Counter(str(row.get("status", "missing")) for row in rows)
    successful = [row for row in rows if row.get("status") == "ok"]
    def timing(*names: str) -> dict[str, Any]:
        values = [v for row in successful if (v := _metric(row, *names)) is not None]
        return {"count": len(values), "median_ms": statistics.median(values) if values else None,
                "p95_ms": _percentile(values, 95.0)}
    rss = [_metric(row, "rss_peak_bytes") for row in rows]
    rss = [v for v in rss if v is not None]
    post = [_metric(row, "rss_after_bytes", "post_drop_rss_bytes") for row in successful
            if row.get("cleanup") == "drop"]
    post = [v for v in post if v is not None]
    phase_memory = {}
    for phase in ("setup_start", "setup_end", "query_end", "cleanup_end"):
        values = []
        for row in successful:
            for event in row.get("events", []):
                if event.get("phase") == phase and _num(event.get("duckdb_memory")) is not None:
                    values.append(float(event["duckdb_memory"]))
        phase_memory[phase] = {"count": len(values), "median_bytes": statistics.median(values) if values else None,
                               "p95_bytes": _percentile(values, 95.0)}
    def timer(*names: str) -> dict[str, Any]:
        values = [v for row in successful if (v := _metric(row, *names)) is not None]
        return {"count": len(values), "median_ms": statistics.median(values) if values else None,
                "p95_ms": _percentile(values, 95.0)}
    return {
        "rows": len(rows),
        "status_counts": dict(sorted(statuses.items())),
        "success_count": len(successful),
        "generations": sorted({row.get("generation") for row in rows if row.get("generation") is not None}),
        "setup": timing("setup_duration_ms", "setup_ms"),
        "query": timing("query_duration_ms", "path_query_duration_ms", "path_ms", "query_ms"),
        "cleanup": timing("cleanup_duration_ms", "cleanup_ms"),
        "managed_memory_by_phase_bytes": phase_memory,
        "distinct_pid_count": len({row.get("pid") for row in successful if row.get("pid") is not None}),
        "worker_total": timer("total_duration_ms"),
        "parent_elapsed": timer("parent_elapsed_ms"),
        "client_including_startup": timer("client_elapsed_including_startup_ms"),
        "rss_peak_max_bytes": max(rss) if rss else None,
        "post_drop_rss_first20_median_bytes": statistics.median(post[:20]) if post[:20] else None,
        "post_drop_rss_last20_median_bytes": statistics.median(post[-20:]) if post[-20:] else None,
    }


def _case_map(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(row.get("id")): row for row in rows if row.get("id") is not None}


def _comparison(modes: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    shared = _case_map(modes.get("shared", []))
    isolated = _case_map(modes.get("isolated", []))
    ids = sorted(set(shared) | set(isolated))
    rows = []
    for ident in ids:
        left, right = shared.get(ident), isolated.get(ident)
        fields = {}
        for field in ("hit", "record_count", "status"):
            fields[field] = {"shared": left.get(field) if left else None,
                             "isolated": right.get(field) if right else None}
        rows.append({"id": ident, **fields,
                     "equivalent": all(v["shared"] == v["isolated"] for v in fields.values())})
    if "shared" not in modes or "isolated" not in modes:
        return {"status": "unpaired", "available_modes": sorted(modes), "cases": len(rows),
                "equivalent_cases": None, "mismatched_cases": None, "rows": rows}
    return {"status": "paired", "cases": len(rows), "equivalent_cases": sum(r["equivalent"] for r in rows),
            "mismatched_cases": sum(not r["equivalent"] for r in rows), "rows": rows}


def _fixture_check(path: Path, modes: dict[str, list[dict[str, Any]]]) -> dict[str, Any] | None:
    if path.name != "fixture-100.json":
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    cases = payload if isinstance(payload, list) else payload.get("cases", payload.get("queries", []))
    expected = {str(case.get("id")): case.get("expected_hit") for case in cases if isinstance(case, dict)}
    checks = {}
    for mode, rows in modes.items():
        checks[mode] = {"checked": 0, "mismatches": []}
        for row in rows:
            ident = str(row.get("id"))
            if ident not in expected or row.get("status") != "ok":
                continue
            checks[mode]["checked"] += 1
            if row.get("hit") != expected[ident]:
                checks[mode]["mismatches"].append({"id": ident, "expected_hit": expected[ident], "actual_hit": row.get("hit")})
    return {"expected_cases": len(expected), "modes": checks}


def _classification(path: Path, payload: dict[str, Any], modes: dict[str, list[dict[str, Any]]]) -> str:
    stem = path.stem.lower()
    if stem.startswith("fixture-"):
        return "pilot"
    if "readonly" in stem or all(row.get("status") in {"startup_error", "bootstrap_failure"}
                                  for rows in modes.values() for row in rows):
        return "bootstrap_failure"
    if "-100-" in stem:
        return "main100"
    return "pilot"


def _dataset_key(path: Path) -> str:
    stem = path.stem
    for marker in ("-100-", "-3-", "-1-"):
        if marker in stem:
            return stem.split(marker, 1)[0]
    return stem


def summarize(results_root: Path, fixture_path: Path | None) -> dict[str, Any]:
    runs = []
    for path in sorted(results_root.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("modes"), dict):
            continue
        modes = {str(name): rows for name, rows in payload["modes"].items() if isinstance(rows, list)}
        run = {"file": str(path), "classification": _classification(path, payload, modes),
               "dataset_key": _dataset_key(path), "database": payload.get("database"),
               "query_count": payload.get("query_count"),
               "modes": {name: _summary(rows) for name, rows in modes.items()},
               "comparison": _comparison(modes)}
        check = _fixture_check(fixture_path, modes) if fixture_path and _dataset_key(path) == "fixture" else None
        if check is not None:
            run["fixture_check"] = check
        runs.append(run)
    # Pair modes across separate main100 files (for example shared-only and
    # isolated-only runs). Bootstrap failures and pilots remain visible but are
    # excluded from protocol comparisons.
    grouped: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for run in runs:
        if run["classification"] != "main100":
            continue
        bucket = grouped.setdefault(run["dataset_key"], {})
        payload = json.loads(Path(run["file"]).read_text(encoding="utf-8"))
        for mode, rows in payload.get("modes", {}).items():
            bucket.setdefault(mode, []).extend(rows if isinstance(rows, list) else [])
    paired = [{"dataset_key": key, "modes": sorted(modes), "comparison": _comparison(modes)}
              for key, modes in sorted(grouped.items())]
    return {"results_root": str(results_root), "run_count": len(runs), "runs": runs,
            "main100_paired_comparisons": paired}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--results-dir", type=Path, required=True)
    parser.add_argument("--fixture", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = summarize(args.results_dir, args.fixture)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
