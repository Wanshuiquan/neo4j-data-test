#!/usr/bin/env python3
"""Audit one historical D1–D12 batch of the three external engines.

The coverage check expects all four theories, including NIA, and 100 starts
per phase. It cross-checks the phase logs against benchmark_results.json.
A successful audit does not imply that every query returned an answer.

For the paper's D1–D9 workload, see docs/paper-data-map.md. The paper
excludes NIA and uses separate runs for the revised D7–D9 constraints.
Applying this audit to those runs would flag missing historical phases.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any


DATASETS = ("ldbc01", "ldbc10", "pokec", "telecom", "icij-leak", "paradise")
ENGINES = ("neo4j", "duckpgq", "spanner")
THEORIES = ("lia", "lra", "nia", "nra")
COMPLEXITIES = ("simple", "complex")
CONSTRAINTS = {"lra": ("D1", "D2", "D3"), "lia": ("D4", "D5", "D6"),
               "nra": ("D7", "D8", "D9"), "nia": ("D10", "D11", "D12")}
ALLOWED_IMPORT_RE = re.compile(r"^neo4j-import-(?:ldbc01|ldbc10|pokec|telecom|icij-leak|paradise)-(?:real|int)\.log$")
PHASE_RE = re.compile(
    r"^(?P<engine>neo4j|duckpgq|spanner)-(?P<dataset>ldbc01|ldbc10|pokec|telecom|icij-leak|paradise)-"
    r"(?P<mode>real|int)-(?P<theory>lia|lra|nia|nra)-(?P<complexity>simple|complex)-"
    r"(?P<constraint>D\d+)-regular(?P<regular>\d+)\.log$"
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def expected_theories(mode: str) -> tuple[str, ...]:
    return ("lra", "nra") if mode == "real" else ("lia", "nia")


def audit(batch: Path) -> dict[str, Any]:
    phase_dir = batch / "logs" / "phases"
    protocol = {}
    protocol_path = batch / "protocol.json"
    if protocol_path.is_file():
        try:
            protocol = json.loads(protocol_path.read_text())
        except json.JSONDecodeError:
            protocol = {"parse_error": True}
    records: dict[tuple[str, ...], dict[str, Any]] = {}
    malformed: list[str] = []
    duplicates: list[str] = []
    allowed_import_logs: list[str] = []
    unknown_phase_files: list[str] = []
    payload_validation: list[dict[str, Any]] = []
    protocol_errors: list[str] = []
    protocol_requirements = {
        "protocol": "restart-per-template-v2", "sample_size": 100, "seed": 0,
        "timeout_seconds": 10, "spanner_max_hops": 100,
    }
    if not isinstance(protocol, dict):
        protocol_errors.append("protocol.json-not-object")
    else:
        for name, expected in protocol_requirements.items():
            if protocol.get(name) != expected:
                protocol_errors.append(f"protocol-{name}:{protocol.get(name)!r}")
        if protocol.get("query_profiles") != "simple complex":
            protocol_errors.append(f"protocol-query_profiles:{protocol.get('query_profiles')!r}")
        if not isinstance(protocol.get("query_workload_hash"), str) or not re.fullmatch(r"[0-9a-f]{64}", protocol.get("query_workload_hash", "")):
            protocol_errors.append("protocol-query_workload_hash")
    for path in sorted(phase_dir.glob("*.log")):
        match = PHASE_RE.match(path.name)
        if not match:
            if ALLOWED_IMPORT_RE.match(path.name):
                allowed_import_logs.append(path.name)
            else:
                unknown_phase_files.append(path.name)
            continue
        key = tuple(match.group(name) for name in
                    ("engine", "dataset", "mode", "theory", "complexity", "constraint", "regular"))
        key = key[:-1] + (str(int(key[-1])),)
        if key in records:
            duplicates.append(path.name)
            continue
        try:
            text = path.read_text()
            payload = json.loads(text[text.find("{"):])
        except (OSError, json.JSONDecodeError):
            malformed.append(path.name)
            continue
        records[key] = {"path": str(path), "payload": payload}

    for key, record in records.items():
        engine, dataset, mode, theory, complexity, constraint, regular = key
        result_path = batch / "results" / engine / dataset / mode / theory / complexity / constraint / f"regular{int(regular):02d}" / "benchmark_results.json"
        problems: list[str] = []
        rows: Any = None
        try:
            rows = json.loads(result_path.read_text())
        except (OSError, json.JSONDecodeError):
            problems.append("missing-or-invalid-benchmark_results.json")
        if isinstance(rows, list):
            if len(rows) != 100:
                problems.append(f"row-count:{len(rows)}")
            starts = {row.get("start_id") for row in rows}
            if None in starts or "None" in {str(value) for value in starts} or len(starts) != 100:
                problems.append("start-id-count-or-null")
            statuses = Counter(str(row.get("status")) for row in rows)
            expected = {"ok": int(record["payload"].get("status_counts", {}).get("ok", 0)),
                        "timeout": int(record["payload"].get("status_counts", {}).get("timeout", 0)),
                        "overflow": int(record["payload"].get("status_counts", {}).get("overflow", 0)),
                        "error": int(record["payload"].get("status_counts", {}).get("error", 0)),
                        "unsupported": int(record["payload"].get("status_counts", {}).get("unsupported", 0))}
            if any(statuses.get(name, 0) != count for name, count in expected.items()):
                problems.append("status-count-mismatch")
            for row in rows:
                if row.get("engine") != engine or row.get("dataset") != dataset or row.get("arithmetic") != theory:
                    problems.append("identity-mismatch"); break
                if row.get("constraint") != constraint or row.get("template") != f"regular{int(regular):02d}" or row.get("profile") != complexity:
                    problems.append("template-mismatch"); break
                if row.get("execution_protocol") != protocol.get("protocol"):
                    problems.append("execution-protocol-mismatch"); break
                if int(row.get("sampling_seed", -1)) != int(protocol.get("seed", 0)) or row.get("query_workload_fingerprint") != protocol.get("query_workload_hash"):
                    problems.append("protocol-mismatch"); break
                try:
                    if abs(float(row.get("timeout_seconds")) - float(protocol.get("timeout_seconds", 10))) > 1e-9:
                        problems.append("timeout-mismatch"); break
                except (TypeError, ValueError):
                    problems.append("timeout-missing"); break
                if row.get("status") not in {"ok", "timeout", "overflow"}:
                    problems.append("unexpected-status"); break
                if engine == "spanner":
                    if row.get("requested_path_mode") != "unbounded" or row.get("path_mode") != "bounded_approximation" or int(row.get("max_depth", -1)) != int(protocol.get("spanner_max_hops", 100)):
                        problems.append("spanner-bound-mismatch"); break
                elif row.get("max_depth") is not None or row.get("path_mode") != "unbounded":
                    problems.append("path-mode-mismatch"); break
        if problems:
            payload_validation.append({"file": str(result_path), "problems": sorted(set(problems))})

    grouped: dict[tuple[str, ...], Counter[str]] = defaultdict(Counter)
    group_files: Counter[tuple[str, ...]] = Counter()
    bad_record_counts: list[dict[str, Any]] = []
    for key, record in records.items():
        engine, dataset, mode, theory, complexity, constraint, regular = key
        counts = record["payload"].get("status_counts", {})
        group = (engine, dataset, mode, theory)
        group_files[group] += 1
        for name in ("ok", "timeout", "overflow", "error", "unsupported"):
            grouped[group][name] += int(counts.get(name, 0))
        total = int(record["payload"].get("result_rows", 0))
        if total != 100 or sum(int(value) for value in counts.values()) != 100:
            bad_record_counts.append({"file": record["path"], "result_rows": total,
                                      "status_counts": counts})

    expected_keys = set()
    for engine in ENGINES:
        for dataset in DATASETS:
            for mode in ("real", "int"):
                for theory in expected_theories(mode):
                    for complexity in COMPLEXITIES:
                        for constraint in CONSTRAINTS[theory]:
                            for regular in range(1, 13):
                                expected_keys.add((engine, dataset, mode, theory, complexity,
                                                   constraint, str(regular)))
    missing = [list(key) for key in sorted(expected_keys - set(records))]
    unexpected = [list(key) for key in sorted(set(records) - expected_keys)]
    groups = []
    for group in sorted(grouped):
        counts = grouped[group]
        groups.append({"engine": group[0], "dataset": group[1], "mode": group[2],
                       "theory": group[3], "phase_logs": group_files[group],
                       "logical_queries": sum(counts.values()), "status_counts": dict(counts),
                       "non_ok": sum(counts[name] for name in counts if name != "ok")})

    metadata = []
    for name in ("protocol.json", "status.tsv"):
        path = batch / name
        if path.is_file():
            metadata.append({"path": str(path), "bytes": path.stat().st_size, "sha256": sha256(path)})
    return {
        "schema": "cpq.paper-results-audit/v1",
        "batch": str(batch),
        "candidate_status": "candidate-not-confirmed-final",
        "protocol": protocol,
        "coverage": {"expected_phase_logs": len(expected_keys), "observed_phase_logs": len(records),
                      "missing_phase_logs": missing, "unexpected_phase_logs": unexpected,
                      "duplicate_phase_logs": duplicates, "malformed_phase_logs": malformed,
                      "allowed_import_logs": sorted(allowed_import_logs), "unknown_phase_files": sorted(unknown_phase_files)},
        "group_summary": groups,
        "records_with_non_100_counts": bad_record_counts,
        "payload_validation_errors": payload_validation,
        "protocol_validation_errors": protocol_errors,
        "metadata": metadata,
        "interpretation": {
            "exit_code_zero": "process completion only; it is not query success",
            "status_counts": "aggregated from each phase log JSON and cross-checked against benchmark_results.json",
            "logical_queries_per_phase": 100,
            "timeout_seconds": protocol.get("timeout_seconds", 10),
        },
    }


def markdown(report: dict[str, Any]) -> str:
    coverage = report["coverage"]
    lines = ["# Paper results audit", "", f"Status: **{report['candidate_status']}**", "",
             f"Batch: `{report['batch']}`", "",
             "This report is generated from per-template phase summaries and their benchmark_results.json payloads. Status counts come from the phase summaries and are cross-checked against raw result rows. A zero process exit code is not treated as query success.", "",
             "## Coverage", "", f"- Expected phase logs: {coverage['expected_phase_logs']}",
             f"- Observed phase logs: {coverage['observed_phase_logs']}",
             f"- Missing: {len(coverage['missing_phase_logs'])}",
             f"- Unexpected: {len(coverage['unexpected_phase_logs'])}",
             f"- Duplicate: {len(coverage['duplicate_phase_logs'])}",
             f"- Malformed: {len(coverage['malformed_phase_logs'])}",
             f"- Unknown phase files: {len(coverage['unknown_phase_files'])}",
             f"- Benchmark payload errors: {len(report['payload_validation_errors'])}",
             f"- Protocol errors: {len(report['protocol_validation_errors'])}", "",
             "## Aggregate status counts", "", "| Engine | Dataset | Mode | Theory | Phase logs | Queries | OK | Timeout | Overflow | Error | Unsupported |", "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|"]
    for row in report["group_summary"]:
        c = row["status_counts"]
        lines.append("| {engine} | {dataset} | {mode} | {theory} | {phase_logs} | {queries} | {ok} | {timeout} | {overflow} | {error} | {unsupported} |".format(
            engine=row["engine"], dataset=row["dataset"], mode=row["mode"], theory=row["theory"],
            phase_logs=row["phase_logs"], queries=row["logical_queries"], **{name: c.get(name, 0) for name in ("ok", "timeout", "overflow", "error", "unsupported")}))
    lines += ["", "## Reproduction", "", "```text", "python3 scripts/audit_paper_results.py --batch .millennium-query-refresh-full-100-v3", "```", ""]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", type=Path, required=True)
    parser.add_argument("--json-out", type=Path)
    parser.add_argument("--markdown-out", type=Path)
    args = parser.parse_args()
    report = audit(args.batch)
    payload = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(payload)
    if args.markdown_out:
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_out.write_text(markdown(report))
    print(payload, end="")
    coverage = report["coverage"]
    invalid = any(coverage[name] for name in ("missing_phase_logs", "unexpected_phase_logs", "duplicate_phase_logs", "malformed_phase_logs", "unknown_phase_files"))
    invalid = invalid or bool(report["records_with_non_100_counts"]) or bool(report["payload_validation_errors"]) or bool(report["protocol_validation_errors"])
    return 1 if invalid else 0


if __name__ == "__main__":
    raise SystemExit(main())
