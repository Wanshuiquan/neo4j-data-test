import argparse
import subprocess
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from neo4j import GraphDatabase
from neo4j.exceptions import Neo4jError, ServiceUnavailable

from benchmark_core import (
    DatasetConfig,
    run_dataset_benchmark,
    summarize_by_field,
    summarize_query_means,
    write_group_plot,
    write_group_summary,
    write_mean_plot,
    write_mean_summary,
    write_plot,
    write_results,
)
from engine_adapters import DuckPgqAdapter, GraphliteAdapter, Neo4jAdapter


ROOT_DIR = Path(__file__).resolve().parents[1]
IMPORT_SCRIPT = ROOT_DIR / "src" / "import_with_neo4j_admin.py"
RESULTS_DIR = ROOT_DIR / "neo4j-results"


def log(message: str) -> None:
    print(message, flush=True)


DATASETS: dict[str, DatasetConfig] = {
    "icij-paradise": DatasetConfig(
        name="icij-paradise",
        start_label="Officer",
        end_label="Entity",
        a="OFFICER_OF",
        b="REGISTERED_ADDRESS",
        c="CONNECTED_TO",
        id_property="node_id",
        threshold=1000000.0,
        query_timeout_seconds=10.0,
        import_extra_flags=("--skip-bad-relationships",),
    ),
    "icij-leak": DatasetConfig(
        name="icij-leak",
        start_label="Officer",
        end_label="Entity",
        a="officer_of",
        b="registered_address",
        c="intermediary_of",
        id_property="node_id",
        threshold=1000000.0,
        query_timeout_seconds=10.0,
        import_extra_flags=("--skip-bad-relationships", "--multiline-fields"),
    ),
    "soc-pokec": DatasetConfig(
        name="soc-pokec",
        start_label="people",
        end_label="people",
        a="Follow",
        b="Favorite",
        c="FollowAnonymously",
        id_property="AGE",
        threshold=15.0,
        query_timeout_seconds=10.0,
    ),
    "telecom": DatasetConfig(
        name="telecom",
        start_label="cell",
        end_label="user",
        a="lived",
        b="used",
        c="bought",
        id_property="attr1",
        threshold=0.7,
        query_timeout_seconds=10.0,
    ),
    "ldbc01": DatasetConfig(
        name="ldbc01",
        start_label="person",
        end_label="person",
        a="knows",
        b="hasInterest",
        c="hasType",
        id_property="iid",
        threshold=100.0,
        query_timeout_seconds=10.0,
    ),
    "ldbc10": DatasetConfig(
        name="ldbc10",
        start_label="Person",
        end_label="Person",
        a="KNOWS",
        b="HAS_INTEREST",
        c="HAS_TYPE",
        id_property="id",
        threshold=100.0,
        query_timeout_seconds=10.0,
        import_extra_flags=(
            "--skip-duplicate-nodes",
            "--skip-bad-relationships",
            "--bad-tolerance",
            "5000000",
        ),
    ),
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Benchmark graph engines using combinations of query template and pattern functions."
    )
    parser.add_argument(
        "--datasets",
        nargs="+",
        default=["soc-pokec", "telecom", "ldbc01", "ldbc10", "icij-paradise", "icij-leak"],
        choices=sorted(DATASETS.keys()),
        help="Datasets to benchmark.",
    )
    parser.add_argument("--sample-size", type=int, default=100, help="Number of start nodes sampled per dataset.")
    parser.add_argument(
        "--query-timeout-seconds",
        type=float,
        default=None,
        help="Override dataset query timeout (seconds).",
    )
    parser.add_argument(
        "--lia",
        action="store_true",
        help="Use Linear Integer Arithmetic (LIA) query templates (integer-scaled arithmetic).",
    )
    parser.add_argument(
        "--lra",
        action="store_true",
        help="Use Linear Rational Arithmetic (LRA) query templates (floating-point arithmetic).",
    )
    parser.add_argument(
        "--template-group",
        default="regular",
        choices=["regular", "conditions", "all"],
        help="Template family to benchmark: existing regular templates, new condition templates, or both.",
    )
    parser.add_argument("--uri", default="bolt://localhost:7687", help="Neo4j Bolt URI.")
    parser.add_argument("--user", default="neo4j", help="Neo4j username.")
    parser.add_argument("--password", default="password", help="Neo4j password.")
    parser.add_argument("--database", default="neo4j", help="Neo4j database name.")
    parser.add_argument(
        "--engine",
        default="neo4j",
        choices=["neo4j", "graphlite", "duckpgq"],
        help="Benchmark engine backend.",
    )
    parser.add_argument(
        "--allow-scaffold",
        action="store_true",
        help="Allow synthetic benchmark runs for scaffolded adapters (graphlite/duckpgq).",
    )
    parser.add_argument("--skip-import", action="store_true", help="Skip importing datasets before benchmarking.")
    parser.add_argument("--heap-size", default="4G", help="Heap size for neo4j-admin import helper.")
    parser.add_argument("--max-off-heap-memory", default="8G", help="Off-heap memory for neo4j-admin import helper.")
    parser.add_argument("--threads", type=int, default=8, help="Thread count for neo4j-admin import helper.")
    parser.add_argument("--high-parallel-io", default="off", choices=["on", "off", "auto"], help="high-parallel-io mode.")
    parser.add_argument("--results-dir", type=Path, default=RESULTS_DIR, help="Output directory for benchmark artifacts.")
    parser.add_argument(
        "--import-root",
        type=Path,
        default=ROOT_DIR / "neo4j" / "import",
        help="Directory containing converted dataset bundles for non-Neo4j engines.",
    )
    parser.add_argument(
        "--duckdb-path",
        default=":memory:",
        help="DuckDB database path for DuckPGQ engine.",
    )
    parser.add_argument(
        "--graphlite-path",
        default=":memory:",
        help="Directory root for GraphLite database files.",
    )
    parser.add_argument(
        "--graphlite-image",
        default="graphlite-ai-local",
        help="Docker image name for the GraphLite-AI CLI.",
    )
    parser.add_argument(
        "--graphlite-batch-size",
        type=int,
        default=5000,
        help="Batch size for GraphLite dataset loading inserts.",
    )
    parser.add_argument(
        "--graphlite-user",
        default="admin",
        help="GraphLite admin username.",
    )
    parser.add_argument(
        "--graphlite-password",
        default="admin",
        help="GraphLite admin password.",
    )
    return parser.parse_args()


def import_dataset(args: argparse.Namespace, dataset: DatasetConfig) -> None:
    command = [
        str(Path(args.python_exec)),
        str(IMPORT_SCRIPT),
        dataset.name,
        "--heap-size",
        args.heap_size,
        "--max-off-heap-memory",
        args.max_off_heap_memory,
        "--threads",
        str(args.threads),
        "--high-parallel-io",
        args.high_parallel_io,
    ]
    command.extend(dataset.import_extra_flags)
    subprocess.run(command, check=True)


def wait_for_neo4j(uri: str, user: str, password: str, database: str, timeout_seconds: int = 300) -> None:
    started = time.time()
    last_error = ""
    while time.time() - started < timeout_seconds:
        driver = GraphDatabase.driver(uri, auth=(user, password))
        try:
            with driver.session(database=database) as session:
                session.run("RETURN 1").single()
            return
        except (Neo4jError, ServiceUnavailable) as exc:  # pragma: no cover - runtime path
            last_error = str(exc)
            time.sleep(2)
        finally:
            driver.close()
    raise RuntimeError(f"Neo4j did not become ready within {timeout_seconds}s. Last error: {last_error}")


def build_adapter(args: argparse.Namespace):
    if args.engine == "neo4j":
        return Neo4jAdapter(uri=args.uri, user=args.user, password=args.password, database=args.database)
    if args.engine == "graphlite":
        return GraphliteAdapter(
            uri=args.uri,
            user=args.graphlite_user,
            password=args.graphlite_password,
            database=args.database,
            allow_scaffold=args.allow_scaffold,
            import_root=args.import_root,
            graphlite_path=args.graphlite_path,
            graphlite_image=args.graphlite_image,
            graphlite_batch_size=args.graphlite_batch_size,
        )
    if args.engine == "duckpgq":
        return DuckPgqAdapter(
            uri=args.uri,
            user=args.user,
            password=args.password,
            database=args.database,
            allow_scaffold=args.allow_scaffold,
            import_root=args.import_root,
            duckdb_path=args.duckdb_path,
        )
    raise ValueError(f"Unsupported engine: {args.engine}")


def main() -> None:
    args = parse_args()
    if args.lia and args.lra:
        raise SystemExit("Choose only one arithmetic mode: --lia or --lra")

    lia_mode = args.lia
    args.python_exec = str((ROOT_DIR / ".venv" / "bin" / "python").resolve())

    run_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    engine_dir_name = "duckdb" if args.engine == "duckpgq" else args.engine
    output_dir = args.results_dir / "by-engine" / engine_dir_name / f"{args.engine}_template_benchmark_{run_stamp}"

    all_results: list[dict[str, Any]] = []

    if args.engine != "neo4j" and not args.skip_import:
        log(f"Using adapter-managed dataset load for engine={args.engine}.")

    for dataset_name in args.datasets:
        dataset = DATASETS[dataset_name]
        if args.query_timeout_seconds is not None:
            dataset = replace(dataset, query_timeout_seconds=args.query_timeout_seconds)
        if lia_mode:
            dataset = replace(dataset, name=dataset.name + "-integer")
        log(f"\n=== Processing dataset: {dataset.name} (engine={args.engine}) ===")
        if args.engine == "neo4j" and not args.skip_import:
            log("Importing dataset into Neo4j...")
            import_dataset(args, dataset)

        if args.engine == "neo4j":
            log("Waiting for Neo4j readiness...")
            wait_for_neo4j(args.uri, args.user, args.password, args.database)

        log("Running benchmark queries...")
        if lia_mode:
            log("  (LIA mode: integer-scaled arithmetic)")
        else:
            log("  (LRA mode: floating-point arithmetic)")
        if args.template_group != "regular":
            log(f"  (template group: {args.template_group})")
        adapter = build_adapter(args)
        try:
            dataset_results = run_dataset_benchmark(
                adapter,
                dataset,
                args.sample_size,
                log,
                lia=lia_mode,
                template_group=args.template_group,
            )
        except NotImplementedError as exc:
            raise SystemExit(
                f"Engine '{args.engine}' is scaffolded but not fully implemented yet: {exc}"
            ) from exc
        finally:
            close_fn = getattr(adapter, "close", None)
            if callable(close_fn):
                close_fn()

        all_results.extend(dataset_results)
        ok_count = sum(1 for row in dataset_results if row["status"] == "ok")
        timeout_count = sum(1 for row in dataset_results if row["status"] == "timeout")
        log(f"Completed {len(dataset_results)} runs for {dataset.name} ({ok_count} successful, {timeout_count} timed out)")

        # Write checkpoint outputs for each dataset as soon as it finishes.
        dataset_output_dir = output_dir / dataset.name
        write_results(dataset_results, dataset_output_dir)
        dataset_summary_rows = summarize_query_means(dataset_results)
        write_mean_summary(dataset_summary_rows, dataset_output_dir)
        dataset_template_rows = summarize_by_field(dataset_summary_rows, "template")
        dataset_pattern_rows = summarize_by_field(dataset_summary_rows, "pattern")
        write_group_summary(dataset_template_rows, dataset_output_dir, "mean_duration_by_template", "template")
        write_group_summary(dataset_pattern_rows, dataset_output_dir, "mean_duration_by_pattern", "pattern")
        write_plot(dataset_results, dataset_output_dir)
        write_mean_plot(dataset_summary_rows, dataset_output_dir)
        write_group_plot(dataset_template_rows, dataset_output_dir, "template", "mean_duration_by_template.png", "Mean Duration by Regular Template")
        write_group_plot(dataset_pattern_rows, dataset_output_dir, "pattern", "mean_duration_by_pattern.png", "Mean Duration by Pattern")
        log(f"Checkpoint saved for {dataset.name}: {dataset_output_dir}")

    write_results(all_results, output_dir)
    summary_rows = summarize_query_means(all_results)
    write_mean_summary(summary_rows, output_dir)
    template_rows = summarize_by_field(summary_rows, "template")
    pattern_rows = summarize_by_field(summary_rows, "pattern")
    write_group_summary(template_rows, output_dir, "mean_duration_by_template", "template")
    write_group_summary(pattern_rows, output_dir, "mean_duration_by_pattern", "pattern")
    write_plot(all_results, output_dir)
    write_mean_plot(summary_rows, output_dir)
    write_group_plot(template_rows, output_dir, "template", "mean_duration_by_template.png", "Mean Duration by Regular Template")
    write_group_plot(pattern_rows, output_dir, "pattern", "mean_duration_by_pattern.png", "Mean Duration by Pattern")

    log(f"\nSaved benchmark artifacts to: {output_dir}")


if __name__ == "__main__":
    main()
