#!/usr/bin/env python3
"""Run externally generated queries against the live MDB REMP baseline.

This program does not translate, rewrite, bound, or repair input queries.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile

from adapters import AdapterError, execute, generate, request, validate_generated
from compare import compare_results
from corpus import discover_pairs
from native import Millennium, read_csv

TARGETS = ("gql", "cypher", "sqlpgq")
WORKSPACE = Path(__file__).resolve().parents[3]


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def write_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def case_id(pair):
    # Include the graph and full relative query path; do not overwrite cases
    # when multiple graph fixtures share a query or subdirectories share names.
    graph = Path(pair.graph_id).with_suffix("")
    query = Path(*Path(pair.query_id).parts[1:]).with_suffix("")
    return (graph / query).as_posix()


def input_query(root: Path, ident: str, target: str) -> dict:
    base = root / ident
    candidates = [base / f"{target}.query", base / f"{target}.json"]
    found = [p for p in candidates if p.is_file()]
    if len(found) != 1:
        raise AdapterError(f"expected exactly one translated input: {candidates[0]} or {candidates[1]}")
    path = found[0]
    value = {"query": path.read_text(encoding="utf-8")} if path.suffix == ".query" else json.loads(path.read_text(encoding="utf-8"))
    result = validate_generated(value)
    result["input_file"] = str(path.resolve())
    return result


def load_config(path):
    if path is None:
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("config must be an object")
    targets = value.get("targets", {})
    if not isinstance(targets, dict) or set(targets) - set(TARGETS):
        raise ValueError("config targets must be gql, cypher, and/or sqlpgq")
    for spec in targets.values():
        if not isinstance(spec, dict):
            raise ValueError("each target config must be an object")
    return value


def summarize(report):
    sources = report["sources"]
    results = report["comparisons"]
    report["summary"] = {
        "graph_count": len({s["graph_id"] for s in sources}),
        "query_file_count": len({s["query_path"] for s in sources}),
        "graph_query_count": len(sources),
        "source_status": dict(Counter(s["status"] for s in sources)),
        "fixture_disagreements": sum(s.get("fixture_equal") is False for s in sources),
        "comparison_count": len(results),
        "comparison_status": dict(Counter(r["status"] for r in results)),
        "all_targets_agree": (
            report["mode"] == "check" and bool(sources)
            and len(results) == len(sources) * len(TARGETS)
            and all(s["status"] == "ok" for s in sources)
            and all(r["status"] == "pass" for r in results)
        ),
    }
    return report["summary"]


def evaluate_targets(pair, baseline, args, config, report):
    ident = case_id(pair)
    for target in TARGETS:
        directory = args.output / "cases" / ident / target
        directory.mkdir(parents=True, exist_ok=True)
        entry = {"case_id": ident, "target": target, "status": "pending"}
        report["comparisons"].append(entry)
        if baseline is None:
            entry.update(status="source_error", error="no successful live MDB result to compare")
            continue
        spec = config.get("targets", {}).get(target, {})
        generator = spec.get("generator", config.get("generator"))
        payload = request(ident, pair.query.text, pair.query.path, pair.graph.path,
                          pair.query.source_sha256, target, pair.graph.source_sha256)
        try:
            if args.queries is not None:
                generated = input_query(args.queries, ident, target)
            elif generator is not None:
                generated = generate(generator, payload, directory)
            else:
                entry.update(status="missing_translation", error="configure a generator or supply --queries")
                continue
            query = generated["query"]
            (directory / "query.txt").write_text(query, encoding="utf-8")
            entry["query_sha256"] = hashlib.sha256(query.encode("utf-8")).hexdigest()
            write_json(directory / "generated.json", generated)
        except Exception as exc:
            entry.update(status="generation_error", error=f"{type(exc).__name__}: {exc}")
            continue
        executor = spec.get("executor")
        if executor is None:
            entry.update(status="engine_unavailable", error=f"no {target} executor configured")
            continue
        try:
            result = execute(executor, payload, generated, directory)
            write_json(directory / "result.json", result)
            difference = compare_results(baseline, result, ordered=args.ordered)
            write_json(directory / "comparison.json", difference)
            entry.update(status="pass" if difference["equal"] else "mismatch", comparison=difference)
        except Exception as exc:
            entry.update(status="execution_error", error=f"{type(exc).__name__}: {exc}")


def run(args):
    pairs = discover_pairs(args.millennium)
    if not pairs:
        raise ValueError(f"no data_test graph/query pairs found under {args.millennium}")
    if len({case_id(p) for p in pairs}) != len(pairs):
        raise ValueError("duplicate case identifiers in corpus")
    args.output.mkdir(parents=True, exist_ok=True)
    if (args.output / "report.json").exists() or (args.output / "manifest.json").exists():
        raise ValueError("output already contains a run; use a fresh directory to preserve evidence")
    config = load_config(args.config)
    manifest = []
    for pair in pairs:
        row = pair.manifest_row()
        row.update(case_id=case_id(pair), graph_path=str(pair.graph.path.resolve()),
                   query_path=str(pair.query.path.resolve()))
        manifest.append(row)
    write_json(args.output / "manifest.json", manifest)
    if args.mode == "inventory":
        print(json.dumps({"graph_query_count": len(pairs), "manifest": str(args.output / "manifest.json")}))
        return 0
    if not args.mdb.is_file():
        raise ValueError(f"MDB executable not found: {args.mdb}")
    report = {"mode": args.mode, "started_at": datetime.now(timezone.utc).isoformat(),
              "mdb_binary": str(args.mdb.resolve()), "mdb_sha256": sha256(args.mdb),
              "sources": [], "comparisons": [],
              "comparison_contract": "full columns and row multiset; numeric formatting normalized; witnesses retained",
              "ordered": args.ordered}
    groups = defaultdict(list)
    for pair in pairs:
        groups[pair.graph.path].append(pair)
    for graph_path, group in groups.items():
        with tempfile.TemporaryDirectory(prefix="remp-agree-mdb-") as temporary:
            server = Millennium(args.mdb, graph_path, Path(temporary), timeout=args.timeout)
            startup_error = None
            try:
                server.__enter__()
            except Exception as exc:
                startup_error = f"{type(exc).__name__}: {exc}"
            try:
                for pair in group:
                    ident = case_id(pair)
                    directory = args.output / "cases" / ident
                    directory.mkdir(parents=True, exist_ok=True)
                    source = pair.manifest_row()
                    source.update(case_id=ident, query_path=str(pair.query.path.resolve()), status="error")
                    report["sources"].append(source)
                    baseline = None
                    try:
                        if startup_error:
                            raise RuntimeError(startup_error)
                        baseline = server.query(pair.query.text)
                        (directory / "source.mql").write_text(pair.query.text, encoding="utf-8")
                        (directory / "mdb.csv").write_text(baseline["raw"], encoding="utf-8")
                        write_json(directory / "mdb.json", baseline)
                        source.update(status="ok", row_count=len(baseline["rows"]))
                        fixture = pair.query.path.with_suffix(".csv")
                        # Extra graphs have no paired expected CSV in MDB's own
                        # test runner. Their live source result remains the oracle.
                        if pair.graph_role == "primary" and fixture.is_file():
                            source["fixture_equal"] = compare_results(read_csv(fixture), baseline, ordered=args.ordered)["equal"]
                    except Exception as exc:
                        source.update(status="error", error=f"{type(exc).__name__}: {exc}")
                        baseline = None
                    if args.mode == "check":
                        evaluate_targets(pair, baseline, args, config, report)
                    summarize(report)
                    write_json(args.output / "report.json", report)
                print(f"{graph_path.parent.name}/{graph_path.name}: {len(group)} source queries", flush=True)
            finally:
                server.__exit__(None, None, None)
                logs = args.output / "mdb-logs" / Path(group[0].graph_id).with_suffix("")
                logs.mkdir(parents=True, exist_ok=True)
                for name in ("import.log", "server.log"):
                    path = Path(temporary) / name
                    if path.exists():
                        (logs / name).write_bytes(path.read_bytes())
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    summary = summarize(report)
    write_json(args.output / "report.json", report)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.mode == "baseline":
        return 0 if all(s["status"] == "ok" for s in report["sources"]) else 1
    return 0 if summary["all_targets_agree"] else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("inventory", "baseline", "check"))
    parser.add_argument("--millennium", type=Path, default=WORKSPACE / "MillenniumDB")
    parser.add_argument("--mdb", type=Path, default=WORKSPACE / "MillenniumDB/build/Release/bin/mdb")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--queries", type=Path, help="directory of externally generated target queries")
    parser.add_argument("--config", type=Path, help="generator/executor argv JSON configuration")
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--ordered", action="store_true", help="compare row order as well as duplicate counts")
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    try:
        return run(args)
    except Exception as exc:
        print(f"agreement runner: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
