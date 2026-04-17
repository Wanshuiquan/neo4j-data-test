from __future__ import annotations

import csv
import inspect
import json
import statistics
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import query_template as qt


@dataclass(frozen=True)
class DatasetConfig:
    name: str
    start_label: str
    end_label: str
    a: str
    b: str
    c: str
    id_property: str
    threshold: float
    query_timeout_seconds: float | None = None
    import_extra_flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class QueryResult:
    duration_ms: float
    record_count: int
    status: str
    error: str


class EngineAdapter:
    engine_name = "unknown"

    def sample_start_nodes(self, dataset: DatasetConfig, sample_size: int) -> list[str]:
        raise NotImplementedError

    def execute_query(
        self,
        query_text: str,
        start_id: str,
        timeout_seconds: float | None,
        dataset: DatasetConfig,
        template_name: str,
        pattern_name: str,
    ) -> QueryResult:
        raise NotImplementedError


def template_functions() -> list[tuple[str, Callable[..., str]]]:
    return [
        ("regular1", qt.regular1),
        ("regular2", qt.regular2),
        ("regular3", qt.regular3),
        ("regular4", qt.regular4),
        ("regular5", qt.regular5),
    ]


def pattern_functions() -> list[tuple[str, Callable[[str, str, str], str]]]:
    return [(f"pattern{i}", getattr(qt, f"pattern{i}")) for i in range(1, 13)]


def build_query(
    template_fn: Callable[..., str],
    pattern_fn: Callable[[str, str, str], str],
    dataset: DatasetConfig,
) -> str:
    params = inspect.signature(template_fn).parameters
    kwargs: dict[str, Any] = {
        "start_label": dataset.start_label,
        "end_label": dataset.end_label,
        "pattern": pattern_fn,
        "a": dataset.a,
        "b": dataset.b,
        "c": dataset.c,
        "property1": dataset.id_property,
        "property2": dataset.id_property,
    }
    if "threshold" in params:
        kwargs["threshold"] = dataset.threshold
    query_text = template_fn(**kwargs)
    return query_text + qt.Limit()


def run_dataset_benchmark(
    adapter: EngineAdapter,
    dataset: DatasetConfig,
    sample_size: int,
    log: Callable[[str], None],
) -> list[dict[str, Any]]:
    templates = template_functions()
    patterns = pattern_functions()

    start_ids = adapter.sample_start_nodes(dataset, sample_size)
    results: list[dict[str, Any]] = []
    total_runs = len(start_ids) * len(templates) * len(patterns)
    progress_interval = max(1, min(100, total_runs // 10 if total_runs else 1))
    completed_runs = 0
    timeout_runs = 0

    for start_id in start_ids:
        for template_name, template_fn in templates:
            for pattern_name, pattern_fn in patterns:
                query_name = f"{template_name}_{pattern_name}"
                query_text = build_query(template_fn, pattern_fn, dataset)
                query_result = adapter.execute_query(
                    query_text=query_text,
                    start_id=start_id,
                    timeout_seconds=dataset.query_timeout_seconds,
                    dataset=dataset,
                    template_name=template_name,
                    pattern_name=pattern_name,
                )

                results.append(
                    {
                        "engine": adapter.engine_name,
                        "dataset": dataset.name,
                        "start_label": dataset.start_label,
                        "start_id": start_id,
                        "template": template_name,
                        "pattern": pattern_name,
                        "query_name": query_name,
                        "duration_ms": query_result.duration_ms,
                        "record_count": query_result.record_count,
                        "status": query_result.status,
                        "error": query_result.error,
                    }
                )
                completed_runs += 1
                if query_result.status == "timeout":
                    timeout_runs += 1
                if completed_runs % progress_interval == 0 or completed_runs == total_runs:
                    log(
                        f"Progress {dataset.name} ({adapter.engine_name}): {completed_runs}/{total_runs} queries "
                        f"(timeouts={timeout_runs})"
                    )

    return results


def write_results(results: list[dict[str, Any]], output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    csv_path = output_dir / "benchmark_results.csv"
    json_path = output_dir / "benchmark_results.json"

    fieldnames = [
        "engine",
        "dataset",
        "start_label",
        "start_id",
        "template",
        "pattern",
        "query_name",
        "duration_ms",
        "record_count",
        "status",
        "error",
    ]

    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(results)

    json_path.write_text(json.dumps(results, indent=2), encoding="utf-8")


def summarize_query_means(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in results:
        key = (row["engine"], row["dataset"], row["query_name"], row["template"], row["pattern"])
        grouped[key].append(row)

    summary: list[dict[str, Any]] = []
    for (engine, dataset, query_name, template, pattern), rows in sorted(grouped.items()):
        ok_rows = [row for row in rows if row["status"] == "ok"]
        durations = [float(row["duration_ms"]) for row in ok_rows]
        summary.append(
            {
                "engine": engine,
                "dataset": dataset,
                "query_name": query_name,
                "template": template,
                "pattern": pattern,
                "total_runs": len(rows),
                "ok_runs": len(ok_rows),
                "error_runs": len(rows) - len(ok_rows),
                "mean_duration_ms": round(statistics.fmean(durations), 3) if durations else None,
                "median_duration_ms": round(statistics.median(durations), 3) if durations else None,
            }
        )
    return summary


def write_mean_summary(summary_rows: list[dict[str, Any]], output_dir: Path) -> None:
    csv_path = output_dir / "mean_duration_by_query.csv"
    json_path = output_dir / "mean_duration_by_query.json"
    fieldnames = [
        "engine",
        "dataset",
        "query_name",
        "template",
        "pattern",
        "total_runs",
        "ok_runs",
        "error_runs",
        "mean_duration_ms",
        "median_duration_ms",
    ]

    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(summary_rows)

    json_path.write_text(json.dumps(summary_rows, indent=2), encoding="utf-8")


def summarize_by_field(summary_rows: list[dict[str, Any]], group_field: str) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in summary_rows:
        grouped[(row["engine"], row["dataset"], row[group_field])].append(row)

    aggregated: list[dict[str, Any]] = []
    for (engine, dataset, field_value), rows in sorted(grouped.items()):
        valid_means = [float(row["mean_duration_ms"]) for row in rows if row["mean_duration_ms"] is not None]
        aggregated.append(
            {
                "engine": engine,
                "dataset": dataset,
                group_field: field_value,
                "num_instantiated_queries": len(rows),
                "mean_duration_ms": round(statistics.fmean(valid_means), 3) if valid_means else None,
                "median_duration_ms": round(statistics.median(valid_means), 3) if valid_means else None,
            }
        )
    return aggregated


def write_group_summary(rows: list[dict[str, Any]], output_dir: Path, base_name: str, group_field: str) -> None:
    csv_path = output_dir / f"{base_name}.csv"
    json_path = output_dir / f"{base_name}.json"
    fieldnames = ["engine", "dataset", group_field, "num_instantiated_queries", "mean_duration_ms", "median_duration_ms"]

    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    json_path.write_text(json.dumps(rows, indent=2), encoding="utf-8")


def write_plot(results: list[dict[str, Any]], output_dir: Path) -> None:
    ok_rows = [row for row in results if row["status"] == "ok"]
    if not ok_rows:
        return

    try:
        import matplotlib.pyplot as plt
    except ModuleNotFoundError:
        print("matplotlib not installed; skipped visualization")
        return

    dataset_names = sorted({f"{row['engine']}:{row['dataset']}" for row in ok_rows})
    data = [
        [row["duration_ms"] for row in ok_rows if f"{row['engine']}:{row['dataset']}" == name]
        for name in dataset_names
    ]

    fig, ax = plt.subplots(figsize=(11, 6))
    ax.boxplot(data, tick_labels=dataset_names, showfliers=False)
    ax.set_title("Query Duration Distribution by Engine and Dataset")
    ax.set_ylabel("Duration (ms)")
    ax.set_xlabel("Engine:Dataset")
    ax.grid(axis="y", alpha=0.25)

    fig.tight_layout()
    fig.savefig(output_dir / "duration_boxplot_by_dataset.png", dpi=160)
    plt.close(fig)


def write_mean_plot(summary_rows: list[dict[str, Any]], output_dir: Path) -> None:
    rows = [row for row in summary_rows if row["mean_duration_ms"] is not None]
    if not rows:
        return

    try:
        import matplotlib.pyplot as plt
    except ModuleNotFoundError:
        print("matplotlib not installed; skipped mean-plot visualization")
        return

    query_names = sorted({row["query_name"] for row in rows})
    engine_datasets = sorted({(row["engine"], row["dataset"]) for row in rows})

    fig, ax = plt.subplots(figsize=(16, 7))
    x = list(range(len(query_names)))
    for engine, dataset in engine_datasets:
        y_vals = []
        index = {
            row["query_name"]: row["mean_duration_ms"]
            for row in rows
            if row["engine"] == engine and row["dataset"] == dataset
        }
        for qn in query_names:
            y_vals.append(index.get(qn))
        ax.plot(x, y_vals, marker="o", linewidth=1.4, markersize=3, label=f"{engine}:{dataset}")

    ax.set_title("Mean Duration per Instantiated Query")
    ax.set_xlabel("Instantiated Query (template_pattern)")
    ax.set_ylabel("Mean Duration (ms)")
    ax.set_xticks(x)
    ax.set_xticklabels(query_names, rotation=90, fontsize=8)
    ax.grid(axis="y", alpha=0.25)
    ax.legend()
    fig.tight_layout()
    fig.savefig(output_dir / "mean_duration_by_query.png", dpi=160)
    plt.close(fig)


def write_group_plot(rows: list[dict[str, Any]], output_dir: Path, group_field: str, filename: str, title: str) -> None:
    rows = [row for row in rows if row["mean_duration_ms"] is not None]
    if not rows:
        return

    try:
        import matplotlib.pyplot as plt
    except ModuleNotFoundError:
        print(f"matplotlib not installed; skipped {filename}")
        return

    groups = sorted({row[group_field] for row in rows})
    engine_datasets = sorted({(row["engine"], row["dataset"]) for row in rows})

    fig, ax = plt.subplots(figsize=(12, 6))
    x = list(range(len(groups)))
    for engine, dataset in engine_datasets:
        index = {
            row[group_field]: row["mean_duration_ms"]
            for row in rows
            if row["engine"] == engine and row["dataset"] == dataset
        }
        y_vals = [index.get(g) for g in groups]
        ax.plot(x, y_vals, marker="o", linewidth=1.6, markersize=4, label=f"{engine}:{dataset}")

    ax.set_title(title)
    ax.set_xlabel(group_field.capitalize())
    ax.set_ylabel("Mean Duration (ms)")
    ax.set_xticks(x)
    ax.set_xticklabels(groups)
    ax.grid(axis="y", alpha=0.25)
    ax.legend()
    fig.tight_layout()
    fig.savefig(output_dir / filename, dpi=160)
    plt.close(fig)
