from __future__ import annotations

import csv
import inspect
import json
import statistics
import time
import resource
import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

import query_template as qt
import query_template_conditions as qt_conditions
import query_template_conditions_lia as qt_conditions_lia
import query_template_lia as qt_lia


def _current_rss_bytes() -> int | None:
    try:
        pages = int(Path('/proc/self/statm').read_text().split()[1])
        return pages * (getattr(__import__('os'), 'sysconf')('SC_PAGE_SIZE'))
    except (OSError, IndexError, ValueError):
        return None


@dataclass(frozen=True)
class DatasetConfig:
    name: str
    start_label: str
    end_label: str
    a: str
    b: str
    c: str
    id_property: str
    second_property: str | None = None
    threshold: float = 0
    query_timeout_seconds: float | None = None
    import_extra_flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class QueryResult:
    duration_ms: float
    record_count: int
    status: str
    error: str
    # Optional observability fields.  The legacy runner did not collect
    # memory, so None is deliberately preferable to a made-up value.
    memory_scope: str | None = None
    memory_source: str | None = None
    memory_before_bytes: int | None = None
    memory_after_bytes: int | None = None
    memory_peak_bytes: int | None = None
    timing_scope: str = "client_end_to_end"
    adjacency_build_ms: float | None = None
    query_execution_ms: float | None = None
    cleanup_duration_ms: float | None = None
    timeout_source: str | None = None


@dataclass(frozen=True)
class QueryCase:
    """One logical query and its native alternatives.

    Alternatives are tried in order and stop at the first hit.  This keeps
    the old benchmark's existence-query semantics in one shared loop.
    """

    query_name: str
    alternatives: tuple[str, ...] | list[str]
    start_id: str
    dataset: DatasetConfig | None = None
    template_name: str = ""
    pattern_name: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


_INTEGER_OVERFLOW_RE = re.compile(
    r"(?:\b(?:int(?:eger)?(?:8|16|32|64)?|long|bigint|signed)\b).*\boverflow\b"
    r"|\boverflow\b.*(?:\b(?:int(?:eger)?(?:8|16|32|64)?|long|bigint|signed)\b)",
    re.IGNORECASE,
)


def is_integer_overflow_error(message: str) -> bool:
    return bool(_INTEGER_OVERFLOW_RE.search(message or ""))


def normalize_query_result(result: QueryResult) -> QueryResult:
    if result.status == "error" and is_integer_overflow_error(result.error):
        return replace(result, status="overflow")
    return result


def is_tolerated_status(status: str) -> bool:
    return status in {"ok", "timeout", "overflow"}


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
        lia: bool = False,
    ) -> QueryResult:
        raise NotImplementedError

    def execute_compiled_query(
        self,
        query_text: str,
        start_id: str,
        timeout_seconds: float | None,
        dataset: DatasetConfig | None = None,
        template_name: str = "",
        pattern_name: str = "",
        **_: Any,
    ) -> QueryResult:
        """Execute a prepared native query while retaining old adapters."""
        if dataset is None:
            raise ValueError("dataset is required by the legacy execute_query API")
        return self.execute_query(
            query_text, start_id, timeout_seconds, dataset,
            template_name, pattern_name,
        )


def run_query_cases(
    adapter: Any,
    cases: list[QueryCase],
    *,
    timeout_seconds: float | None = None,
    log: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Run compiled alternatives through one common result-producing loop."""
    rows: list[dict[str, Any]] = []
    for index, case in enumerate(cases, 1):
        harness_started = time.perf_counter_ns()
        result: QueryResult | None = None
        executed = 0
        hit: bool | None = False
        preset_status = case.metadata.get("_status")
        if preset_status:
            result = QueryResult(0.0, 0, str(preset_status), str(case.metadata.get("_error", "")))
        total_duration_ms = 0.0
        total_adjacency_build_ms = 0.0
        has_adjacency_build = False
        total_query_execution_ms = 0.0
        total_cleanup_duration_ms = 0.0
        has_cleanup = False
        last_branch_duration_ms = 0.0
        operation_durations_ms: list[float] = []
        rss_before = _current_rss_bytes()
        case_executor = getattr(adapter, "execute_compiled_case", None)
        if not preset_status and case_executor is not None and case.alternatives:
            # A backend may submit all alternatives as one native existence
            # query.  The hook receives the case timeout, so the timeout is
            # still total per logical query rather than per alternative.
            executed = len(case.alternatives)
            branch_started = time.perf_counter_ns()
            try:
                result = case_executor(
                    case.alternatives, case.start_id, timeout_seconds, case.dataset,
                    case.template_name, case.pattern_name,
                )
            except NotImplementedError as exc:
                result = QueryResult(0.0, 0, "unsupported", str(exc))
            except Exception as exc:  # adapters expose engine failures as rows
                fallback_ms = round((time.perf_counter_ns() - branch_started) / 1_000_000, 3)
                result = QueryResult(fallback_ms, 0, "error", str(exc))
            result = normalize_query_result(result)
            b_dur = round(float(result.duration_ms), 3)
            total_duration_ms += b_dur
            if result.adjacency_build_ms is not None:
                has_adjacency_build = True
                total_adjacency_build_ms += float(result.adjacency_build_ms)
            b_qexec = float(result.query_execution_ms) if result.query_execution_ms is not None else b_dur
            total_query_execution_ms += b_qexec
            if result.cleanup_duration_ms is not None:
                has_cleanup = True
                total_cleanup_duration_ms += float(result.cleanup_duration_ms)
            last_branch_duration_ms = b_dur
            operation_durations_ms.append(b_dur)
            hit = result.status == "ok" and result.record_count > 0
        else:
            for query in () if preset_status else case.alternatives:
                executed += 1
                branch_started = time.perf_counter_ns()
                try:
                    result = adapter.execute_compiled_query(
                        query, case.start_id, timeout_seconds, case.dataset,
                        case.template_name, case.pattern_name,
                    )
                except NotImplementedError as exc:
                    result = QueryResult(0.0, 0, "unsupported", str(exc))
                except Exception as exc:  # adapters expose engine failures as rows
                    fallback_ms = round((time.perf_counter_ns() - branch_started) / 1_000_000, 3)
                    result = QueryResult(fallback_ms, 0, "error", str(exc))
                result = normalize_query_result(result)
                b_dur = round(float(result.duration_ms), 3)
                total_duration_ms += b_dur
                if result.adjacency_build_ms is not None:
                    has_adjacency_build = True
                    total_adjacency_build_ms += float(result.adjacency_build_ms)
                b_qexec = float(result.query_execution_ms) if result.query_execution_ms is not None else b_dur
                total_query_execution_ms += b_qexec
                if result.cleanup_duration_ms is not None:
                    has_cleanup = True
                    total_cleanup_duration_ms += float(result.cleanup_duration_ms)
                last_branch_duration_ms = b_dur
                operation_durations_ms.append(b_dur)
                if result.status != "ok":
                    break
                if result.record_count > 0:
                    hit = True
                    break
                hit = False
        if result is None:
            result = QueryResult(0.0, 0, "unsupported", "No executable query alternative")
        harness_wall_ms = round((time.perf_counter_ns() - harness_started) / 1_000_000, 3)
        rss_after = _current_rss_bytes()
        peak_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
        memory_scope = getattr(adapter, "memory_scope", "client_process")
        memory_source = "procfs/getrusage"
        timeout_source = (
            result.timeout_source
            if result.timeout_source is not None
            else ("server_error" if result.status == "timeout" else "none")
        )
        timeout_scope = (
            "adjacency_build_and_query_independently"
            if has_adjacency_build
            else "native_case" if case_executor is not None
            else "per_alternative"
        )
        row = {
            "query_name": case.query_name,
            "start_id": case.start_id,
            "duration_ms": round(total_duration_ms, 3),
            "last_branch_duration_ms": last_branch_duration_ms,
            "operation_durations_ms": operation_durations_ms,
            "timing_scope": result.timing_scope or "client_end_to_end",
            "adjacency_build_ms": round(total_adjacency_build_ms, 3) if has_adjacency_build else None,
            "query_execution_ms": round(total_query_execution_ms, 3),
            "cleanup_duration_ms": round(total_cleanup_duration_ms, 3) if has_cleanup else None,
            "timeout_source": timeout_source,
            "timeout_scope": timeout_scope,
            "harness_wall_ms": harness_wall_ms,
            "record_count": result.record_count,
            "status": result.status,
            "error": result.error,
            "hit": hit if result.status == "ok" else None,
            "branch_count": len(case.alternatives),
            "executed_branches": executed,
            "memory_scope": result.memory_scope or memory_scope,
            "memory_source": result.memory_source or memory_source,
            "memory_before_bytes": result.memory_before_bytes if result.memory_before_bytes is not None else rss_before,
            "memory_after_bytes": result.memory_after_bytes if result.memory_after_bytes is not None else rss_after,
            "memory_peak_bytes": result.memory_peak_bytes if result.memory_peak_bytes is not None else peak_rss,
        }
        row.update(case.metadata)
        row.pop("_status", None)
        row.pop("_error", None)
        rows.append(row)
        if log:
            log(f"Progress: {index}/{len(cases)} queries")
    return rows


def template_functions(lia: bool = False, template_group: str = "regular") -> list[tuple[str, Callable[..., str]]]:
    regular_templates = (
        [
            ("regular1", qt_lia.lia_regular1),
            ("regular2", qt_lia.lia_regular2),
            ("regular3", qt_lia.lia_regular3),
            ("regular4", qt_lia.lia_regular4),
            ("regular5", qt_lia.lia_regular5),
        ]
        if lia
        else [
            ("regular1", qt.regular1),
            ("regular2", qt.regular2),
            ("regular3", qt.regular3),
            ("regular4", qt.regular4),
            ("regular5", qt.regular5),
        ]
    )
    condition_templates = (
        list(qt_conditions_lia.LIA_CONDITION_TEMPLATES.items())
        if lia
        else list(qt_conditions.CONDITION_TEMPLATES.items())
    )

    if template_group == "regular":
        return regular_templates
    if template_group == "conditions":
        return condition_templates
    if template_group == "all":
        return regular_templates + condition_templates
    raise ValueError(f"Unsupported template group: {template_group}")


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
    lia: bool = False,
    template_group: str = "regular",
) -> list[dict[str, Any]]:
    templates = template_functions(lia=lia, template_group=template_group)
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
                query_name = f"lia_{template_name}_{pattern_name}" if lia else f"{template_name}_{pattern_name}"
                query_text = build_query(template_fn, pattern_fn, dataset)
                query_result = adapter.execute_query(
                    query_text=query_text,
                    start_id=start_id,
                    timeout_seconds=dataset.query_timeout_seconds,
                    dataset=dataset,
                    template_name=template_name,
                    pattern_name=pattern_name,
                    lia=lia,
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

    base_fields = [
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

    optional_fields = [
        "query_name", "dialect", "arithmetic", "profile", "constraint", "max_depth",
        "path_mode", "register_semantics", "hit", "branch_count", "executed_branches", "last_branch_duration_ms",
        "timing_scope", "adjacency_build_ms", "query_execution_ms", "cleanup_duration_ms",
        "timeout_source", "harness_wall_ms",
        "sampling_seed", "sampling_method", "sampling_pool_size", "data_verified",
        "memory_scope", "memory_source", "memory_before_bytes", "memory_after_bytes", "memory_peak_bytes",
    ]
    fieldnames = base_fields + [
        field for field in optional_fields
        if any(field in row for row in results) and field not in base_fields
    ]
    # Preserve arbitrary metadata without making the Millennium runner own a
    # second writer implementation.
    fieldnames += [field for field in sorted({k for row in results for k in row} - set(fieldnames))]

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
        timeout_rows = [row for row in rows if row["status"] == "timeout"]
        overflow_rows = [row for row in rows if row["status"] == "overflow"]
        durations = [float(row["duration_ms"]) for row in ok_rows]
        adj_builds = [
            float(row["adjacency_build_ms"])
            for row in ok_rows
            if row.get("adjacency_build_ms") is not None
        ]
        q_execs = [
            float(row["query_execution_ms"])
            for row in ok_rows
            if row.get("query_execution_ms") is not None
        ]
        summary.append(
            {
                "engine": engine,
                "dataset": dataset,
                "query_name": query_name,
                "template": template,
                "pattern": pattern,
                "total_runs": len(rows),
                "ok_runs": len(ok_rows),
                "timeout_runs": len(timeout_rows),
                "overflow_runs": len(overflow_rows),
                "error_runs": len(rows) - len(ok_rows) - len(timeout_rows) - len(overflow_rows),
                "mean_duration_ms": round(statistics.fmean(durations), 3) if durations else None,
                "median_duration_ms": round(statistics.median(durations), 3) if durations else None,
                "mean_adjacency_build_ms": round(statistics.fmean(adj_builds), 3) if adj_builds else None,
                "median_adjacency_build_ms": round(statistics.median(adj_builds), 3) if adj_builds else None,
                "mean_query_execution_ms": round(statistics.fmean(q_execs), 3) if q_execs else None,
                "median_query_execution_ms": round(statistics.median(q_execs), 3) if q_execs else None,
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
        "timeout_runs",
        "overflow_runs",
        "error_runs",
        "mean_duration_ms",
        "median_duration_ms",
        "mean_adjacency_build_ms",
        "median_adjacency_build_ms",
        "mean_query_execution_ms",
        "median_query_execution_ms",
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
