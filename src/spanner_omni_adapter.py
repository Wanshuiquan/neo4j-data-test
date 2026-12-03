"""Google Spanner Omni adapter for the shared benchmark pipeline.

The adapter talks to a local Spanner Omni deployment through the official
Cloud Spanner Python client. Imports are handled by the Omni CLI; benchmark
processes only query already prepared databases.
"""
from __future__ import annotations

import random
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from benchmark_core import DatasetConfig, EngineAdapter, QueryResult


def _load_spanner_client():
    try:
        from google.cloud import spanner
        from google.cloud.spanner_v1 import param_types
    except ImportError as exc:  # pragma: no cover - optional runtime dependency
        raise RuntimeError(
            "SpannerOmniAdapter requires google-cloud-spanner>=3.65.0"
        ) from exc
    return spanner, param_types


def _read_cgroup_memory(pid: int) -> int | None:
    """Return total container cgroup memory for *pid* on cgroup v1 or v2."""
    try:
        memberships = Path(f"/proc/{pid}/cgroup").read_text().splitlines()
    except (OSError, ValueError):
        return None
    candidates: list[Path] = []
    for line in memberships:
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        controllers, relative = parts[1], parts[2].lstrip("/")
        candidates.append(Path("/sys/fs/cgroup") / relative / "memory.current")
        if not controllers or "memory" in controllers.split(","):
            candidates.append(
                Path("/sys/fs/cgroup/memory") / relative / "memory.usage_in_bytes"
            )
    for candidate in candidates:
        try:
            return int(candidate.read_text().strip())
        except (OSError, ValueError):
            pass
    return None


def _is_spanner_timeout_exception(exc: Exception) -> bool:
    if any(cls.__name__ == "DeadlineExceeded" for cls in type(exc).__mro__):
        return True
    for attr in ("code", "grpc_status_code"):
        val = getattr(exc, attr, None)
        if callable(val):
            try:
                val = val()
            except Exception:
                val = None
        if val is None:
            continue
        if getattr(val, "name", None) == "DEADLINE_EXCEEDED":
            return True
        if "DEADLINE_EXCEEDED" in str(val).upper():
            return True
    msg_upper = str(exc).upper()
    return "DEADLINE_EXCEEDED" in msg_upper or "DEADLINEEXCEEDED" in msg_upper


class _ContainerMemorySampler:
    def __init__(
        self,
        container: str | None,
        interval_seconds: float = 0.02,
        pid: int | None = None,
    ):
        self.container = container
        self.interval_seconds = interval_seconds
        self.before: int | None = None
        self.after: int | None = None
        self.peak: int | None = None
        self._pid: int | None = pid
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _read(self) -> int | None:
        return _read_cgroup_memory(self._pid) if self._pid else None

    def _sample(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            value = self._read()
            if value is not None:
                self.peak = value if self.peak is None else max(self.peak, value)

    def __enter__(self):
        if not self.container:
            return self
        if self._pid is None:
            try:
                completed = subprocess.run(
                    ["docker", "inspect", "--format", "{{.State.Pid}}", self.container],
                    check=True,
                    text=True,
                    capture_output=True,
                    timeout=5,
                )
                self._pid = int(completed.stdout.strip())
            except (OSError, ValueError, subprocess.SubprocessError):
                return self
        self.before = self._read()
        self.peak = self.before
        self._thread = threading.Thread(target=self._sample, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)
        self.after = self._read()
        if self.after is not None:
            self.peak = self.after if self.peak is None else max(self.peak, self.after)


class SpannerOmniAdapter(EngineAdapter):
    """Execute Spanner Graph GQL against a local Spanner Omni database."""

    engine_name = "spanner"
    memory_scope = "server_container"

    def __init__(
        self,
        endpoint: str = "127.0.0.1:15000",
        project: str = "default",
        instance: str = "default",
        database: str = "cpq",
        container: str | None = "cpq-millennium-full-spanneromni",
        *,
        client: Any | None = None,
        param_types_module: Any | None = None,
    ):
        if client is None:
            spanner, param_types_module = _load_spanner_client()
            client = spanner.Client(
                project=project,
                experimental_host=endpoint,
                use_plain_text=True,
                instance_type="omni",
            )
        self._client = client
        self._database = client.instance(instance).database(database)
        self._param_types = param_types_module
        self._container = container
        self._container_pid: int | None = None

    def _resolve_container_pid(self) -> int | None:
        if not self._container:
            return None
        cached = getattr(self, "_container_pid", None)
        if cached is not None and Path(f"/proc/{cached}").exists():
            return cached
        try:
            completed = subprocess.run(
                ["docker", "inspect", "--format", "{{.State.Pid}}", self._container],
                check=True,
                text=True,
                capture_output=True,
                timeout=5,
            )
            pid = int(completed.stdout.strip())
            if pid > 0:
                self._container_pid = pid
                return pid
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        self._container_pid = None
        return None

    def close(self) -> None:
        close = getattr(self._client, "close", None)
        if callable(close):
            close()

    def _query(
        self,
        sql: str,
        *,
        timeout_seconds: float | None,
        params: dict[str, object] | None = None,
        param_types: dict[str, object] | None = None,
        request_tag: str | None = None,
    ) -> list[object]:
        with self._database.snapshot() as snapshot:
            rows = snapshot.execute_sql(
                sql,
                params=params,
                param_types=param_types,
                timeout=timeout_seconds,
                request_options=( {"request_tag": request_tag[:50]} if request_tag else None ),
            )
            return list(rows)

    def sample_start_nodes(
        self, dataset: DatasetConfig, sample_size: int, seed: int | None = None
    ) -> list[str]:
        params = {"label": dataset.start_label.lower()}
        types = (
            {"label": self._param_types.STRING}
            if self._param_types is not None
            else None
        )
        rows = self._query(
            "SELECT qm_id FROM cpq_nodes "
            "WHERE label = @label ORDER BY qm_id",
            timeout_seconds=None,
            params=params,
            param_types=types,
        )
        pool = [str(row[0]) for row in rows]
        if len(pool) < sample_size:
            raise ValueError(
                f"Need {sample_size} unique starting nodes, but only {len(pool)} are available"
            )
        return random.Random(seed).sample(pool, sample_size)

    def validate_native_counts(self, expected: dict[str, object]) -> dict[str, object]:
        """Validate native table totals and dynamic label/kind group counts."""
        totals = self._query("SELECT (SELECT COUNT(*) FROM cpq_nodes), (SELECT COUNT(*) FROM cpq_edges)", timeout_seconds=30)
        if not totals:
            raise RuntimeError("Spanner native count query returned no row")
        row = totals[0]
        actual = {"nodes": int(row[0]), "edges": int(row[1])}
        labels = self._query("SELECT label, COUNT(*) FROM cpq_nodes GROUP BY label ORDER BY label", timeout_seconds=30)
        kinds = self._query("SELECT kind, COUNT(*) FROM cpq_edges GROUP BY kind ORDER BY kind", timeout_seconds=30)
        actual["label_counts"] = {str(r[0]).lower(): int(r[1]) for r in labels}
        actual["kind_counts"] = {str(r[0]).lower(): int(r[1]) for r in kinds}
        for key in ("nodes", "edges", "label_counts", "kind_counts"):
            if key in expected and actual[key] != expected[key]:
                raise ValueError(f"Spanner native {key} mismatch: expected {expected[key]!r}, got {actual[key]!r}")
        return actual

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
        params = {"start_id": str(start_id)}
        types = ({"start_id": self._param_types.STRING} if self._param_types is not None else None)
        request_tag = "cpq-" + "-".join(filter(None, (str(dataset.name) if dataset else "db", template_name, pattern_name)))
        pid = self._resolve_container_pid()
        sampler = _ContainerMemorySampler(self._container, pid=pid)
        duration_ms = 0.0
        with sampler:
            started = time.perf_counter_ns()
            try:
                rows = self._query(
                    query_text,
                    timeout_seconds=timeout_seconds,
                    params=params,
                    param_types=types,
                    request_tag=request_tag,
                )
                status, error, count, timeout_source = "ok", "", len(rows), "none"
            except Exception as exc:  # client exception classes are optional imports
                message = str(exc)
                if _is_spanner_timeout_exception(exc):
                    status, timeout_source = "timeout", "server_error"
                else:
                    status, timeout_source = "error", "none"
                error, count = message, 0
            finally:
                duration_ms = round((time.perf_counter_ns() - started) / 1_000_000, 3)
        return QueryResult(
            duration_ms=duration_ms,
            record_count=count,
            status=status,
            error=error,
            memory_scope=self.memory_scope,
            memory_source="docker_cgroup",
            memory_before_bytes=sampler.before,
            memory_after_bytes=sampler.after,
            memory_peak_bytes=sampler.peak,
            timing_scope="client_end_to_end",
            adjacency_build_ms=None,
            query_execution_ms=duration_ms,
            cleanup_duration_ms=None,
            timeout_source=timeout_source,
        )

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
        del lia
        return self.execute_compiled_query(
            query_text,
            start_id,
            timeout_seconds,
            dataset,
            template_name,
            pattern_name,
        )
