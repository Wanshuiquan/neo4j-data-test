import argparse
import ast
import csv
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from neo4j import GraphDatabase
from neo4j.exceptions import Neo4jError


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MILLENNIUM_ROOT = Path(os.environ.get("MILLENNIUM_ROOT", str(PROJECT_ROOT.parent / "MillenniumDB")))
DEFAULT_QUERY_ROOT = Path(
    os.environ.get(
        "MILLENNIUM_QUERY_ROOT",
        str(MILLENNIUM_ROOT / "evaluation" / "script"),
    )
)
DEFAULT_RESULTS_DIR = PROJECT_ROOT / "results"
SUPPORTED_QUERY_SUFFIXES = {".cypher", ".cql"}
CYPHER_LIKE_PATTERN = re.compile(
    r"\b(MATCH|CALL|RETURN|CREATE|MERGE|UNWIND|WITH|LOAD\s+CSV|PROFILE|EXPLAIN)\b",
    re.IGNORECASE,
)


@dataclass
class QuerySpec:
    name: str
    query: str
    source_file: Path
    parameter_sets: list[dict[str, Any]] = field(default_factory=lambda: [{}])
    repeat: int = 1


@dataclass
class DiscoveryReport:
    runnable: list[QuerySpec] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)


def looks_like_cypher(query: str) -> bool:
    return bool(CYPHER_LIKE_PATTERN.search(query))


def discover_from_query_file(path: Path) -> QuerySpec | None:
    query = path.read_text(encoding="utf-8").strip()
    if not query:
        return None
    return QuerySpec(name=path.stem, query=query, source_file=path)


def discover_from_json(path: Path) -> list[QuerySpec]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    entries = payload if isinstance(payload, list) else [payload]
    specs: list[QuerySpec] = []

    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"JSON query entry #{index} in {path} must be an object")
        query = str(entry.get("query", "")).strip()
        if not query:
            raise ValueError(f"JSON query entry #{index} in {path} is missing a non-empty 'query'")
        parameter_sets = entry.get("parameters", [{}])
        if isinstance(parameter_sets, dict):
            parameter_sets = [parameter_sets]
        if not isinstance(parameter_sets, list) or not all(isinstance(item, dict) for item in parameter_sets):
            raise ValueError(f"JSON query entry #{index} in {path} has invalid 'parameters'")
        specs.append(
            QuerySpec(
                name=str(entry.get("name") or f"{path.stem}_{index}"),
                query=query,
                source_file=path,
                parameter_sets=parameter_sets or [{}],
                repeat=int(entry.get("repeat", 1)),
            )
        )

    return specs


def discover_from_python(path: Path) -> tuple[list[QuerySpec], list[dict[str, str]]]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    specs: list[QuerySpec] = []
    skipped: list[dict[str, str]] = []

    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            continue
        target = node.targets[0].id
        if not target.isupper():
            continue
        if not isinstance(node.value, ast.Constant) or not isinstance(node.value.value, str):
            continue
        query = node.value.value.strip()
        if not query:
            continue
        if looks_like_cypher(query):
            specs.append(QuerySpec(name=target.lower(), query=query, source_file=path))
        else:
            skipped.append(
                {
                    "source_file": str(path),
                    "query_name": target,
                    "reason": "String constant is not Cypher-compatible; MillenniumDB path-query syntax cannot be sent directly to Neo4j.",
                }
            )

    return specs, skipped


def discover_queries(root: Path) -> DiscoveryReport:
    report = DiscoveryReport()
    if not root.exists():
        raise FileNotFoundError(f"Query root does not exist: {root}")

    for path in sorted(candidate for candidate in root.rglob("*") if candidate.is_file()):
        suffix = path.suffix.lower()
        if suffix in SUPPORTED_QUERY_SUFFIXES:
            spec = discover_from_query_file(path)
            if spec is not None:
                report.runnable.append(spec)
            continue

        if suffix == ".json":
            for spec in discover_from_json(path):
                if looks_like_cypher(spec.query):
                    report.runnable.append(spec)
                else:
                    report.skipped.append(
                        {
                            "source_file": str(path),
                            "query_name": spec.name,
                            "reason": "JSON query is not Cypher-compatible.",
                        }
                    )
            continue

        if suffix == ".py":
            specs, skipped = discover_from_python(path)
            report.runnable.extend(specs)
            report.skipped.extend(skipped)

    return report


def benchmark_queries(
    query_specs: list[QuerySpec],
    uri: str,
    user: str,
    password: str,
    database: str,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    driver = GraphDatabase.driver(uri, auth=(user, password))

    try:
        with driver.session(database=database) as session:
            for spec in query_specs:
                for parameter_index, parameters in enumerate(spec.parameter_sets, start=1):
                    for iteration in range(1, spec.repeat + 1):
                        started = time.perf_counter_ns()
                        error_message = ""
                        record_count = 0
                        try:
                            result = session.run(spec.query, parameters)
                            records = list(result)
                            result.consume()
                            record_count = len(records)
                        except Neo4jError as exc:  # pragma: no cover - runtime path
                            error_message = str(exc)
                        finished = time.perf_counter_ns()

                        results.append(
                            {
                                "query_name": spec.name,
                                "source_file": str(spec.source_file),
                                "parameter_index": parameter_index,
                                "iteration": iteration,
                                "duration_ms": round((finished - started) / 1_000_000, 3),
                                "record_count": record_count,
                                "status": "ok" if not error_message else "error",
                                "error": error_message,
                                "parameters": json.dumps(parameters, sort_keys=True),
                            }
                        )
    finally:
        driver.close()

    return results


def write_results(results_dir: Path, rows: list[dict[str, Any]], skipped: list[dict[str, str]]) -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = results_dir / f"benchmark_{timestamp}"
    run_dir.mkdir(parents=True, exist_ok=True)

    csv_path = run_dir / "results.csv"
    json_path = run_dir / "results.json"
    skipped_path = run_dir / "skipped.json"

    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "query_name",
                "source_file",
                "parameter_index",
                "iteration",
                "duration_ms",
                "record_count",
                "status",
                "error",
                "parameters",
            ],
        )
        writer.writeheader()
        writer.writerows(rows)

    json_path.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    skipped_path.write_text(json.dumps(skipped, indent=2), encoding="utf-8")
    return run_dir


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run and time Neo4j Cypher queries discovered from a directory.")
    parser.add_argument("--query-root", type=Path, default=DEFAULT_QUERY_ROOT, help="Directory containing .cypher/.cql files, JSON query specs, or Python files with Cypher constants.")
    parser.add_argument("--uri", default="bolt://localhost:7687", help="Neo4j Bolt URI.")
    parser.add_argument("--user", default="neo4j", help="Neo4j username.")
    parser.add_argument("--password", default="password", help="Neo4j password.")
    parser.add_argument("--database", default="neo4j", help="Neo4j database name.")
    parser.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS_DIR, help="Directory where benchmark results will be written.")
    parser.add_argument("--fail-on-empty", action="store_true", help="Exit with an error if no runnable Cypher queries are discovered.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    report = discover_queries(args.query_root)

    if not report.runnable:
        output_dir = write_results(args.results_dir, [], report.skipped)
        print(f"Discovered 0 runnable Cypher queries under {args.query_root}")
        print(f"Skipped {len(report.skipped)} unsupported queries")
        print(output_dir)
        if args.fail_on_empty:
            raise SystemExit(1)
        return

    results = benchmark_queries(report.runnable, args.uri, args.user, args.password, args.database)
    output_dir = write_results(args.results_dir, results, report.skipped)

    ok_count = sum(1 for row in results if row["status"] == "ok")
    error_count = len(results) - ok_count
    print(f"Executed {len(results)} benchmark runs across {len(report.runnable)} query definition(s)")
    print(f"Successful runs: {ok_count}")
    print(f"Failed runs: {error_count}")
    print(f"Skipped unsupported queries: {len(report.skipped)}")
    print(output_dir)


if __name__ == "__main__":
    main()