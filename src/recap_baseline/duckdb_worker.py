"""Isolated persistent DuckDB subprocess worker with READ_ONLY snapshot attach.

Handles:
  - `recap_official`: unmodified upstream ReCAP compiler over shared `edges` + `transitions`
  - `recap_style_sql`: ReCAP-style bounded `UNION ALL` SQL (src/remp read-only)
  - `remp_bounded_union_sql`: bounded fixed-point `UNION` control
"""
from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import EVAL_ROOT, ensure_scratch_env, load_dataset_spec, normalize_shape
from .compiler_bridge import (
    RealTypeMode,
    build_shared_edges_sql,
    build_start_lookup_sql,
    compile_recap_d1_for_start,
    compile_shape_automaton,
    import_upstream_recap,
    transitions_table_name,
)
from .recap_style_sql import compile_recap_style_bounded_sql


def _process_rss_bytes(pid: int) -> int | None:
    try:
        for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (FileNotFoundError, ProcessLookupError, ValueError):
        return None
    return None


def _kill_process_group(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _parse_memory_limit_bytes(limit_str: str) -> int:
    text = limit_str.strip().upper()
    multipliers = [
        ("GIB", 1024**3),
        ("GB", 1000**3),
        ("MIB", 1024**2),
        ("MB", 1000**2),
        ("KIB", 1024),
        ("KB", 1000),
        ("B", 1),
    ]
    for suffix, mult in multipliers:
        if text.endswith(suffix):
            return int(float(text[: -len(suffix)].strip()) * mult)
    return int(text)


def _execute_with_timer(
    conn: Any,
    duckdb_mod: Any,
    sql: str,
    params: list[Any] | None,
    timeout_seconds: float | None,
    *,
    fetch_all: bool = False,
) -> tuple[str, Any, str, bool]:
    lock = threading.Lock()
    done = False
    interrupted = False

    def _interrupt() -> None:
        nonlocal interrupted
        with lock:
            if done:
                return
            interrupted = True
            try:
                conn.interrupt()
            except Exception:
                pass

    timer: threading.Timer | None = None
    if timeout_seconds is not None:
        timer = threading.Timer(max(0.0, float(timeout_seconds)), _interrupt)
        timer.daemon = True
        timer.start()

    try:
        cur = conn.execute(sql, params) if params is not None else conn.execute(sql)
        data = cur.fetchall() if fetch_all else cur.fetchone()
        with lock:
            done = True
        if timer is not None:
            timer.cancel()
        return "ok", data, "", interrupted
    except Exception as exc:
        with lock:
            done = True
        if timer is not None:
            timer.cancel()
        msg = str(exc)
        if isinstance(exc, duckdb_mod.InterruptException) or (
            interrupted and "interrupt" in msg.lower()
        ):
            return "timeout", None, msg, True
        return "error", None, msg, interrupted


def _worker_main() -> None:
    import duckdb

    init = json.loads(sys.stdin.readline())
    engine = init["engine"]
    db_path = init["db_path"]
    graph_name = init["graph_name"]
    threads = int(init.get("threads", 4))
    memory_limit = str(init.get("memory_limit", "12GB"))
    real_type: RealTypeMode = init.get("real_type", "decimal")
    scratch_dir = ensure_scratch_env(init.get("scratch_dir"))
    worker_tmp = scratch_dir / f"duckdb-worker-{os.getpid()}"
    worker_tmp.mkdir(parents=True, exist_ok=True)
    shapes = [normalize_shape(s) for s in init.get("shapes", ["Q3", "Q4"])]

    spec = load_dataset_spec(graph_name)
    t_setup = time.perf_counter_ns()
    conn = duckdb.connect(
        ":memory:",
        config={
            "temp_directory": str(worker_tmp),
            "threads": threads,
            "memory_limit": memory_limit,
        },
    )
    escaped_db = str(Path(db_path).resolve()).replace("'", "''")
    conn.execute(f"ATTACH '{escaped_db}' AS snap (READ_ONLY)")

    relations: dict[str, Any] = {}
    warnings_map: dict[str, str | None] = {}
    edge_columns: set[str] = set()
    start_lookup_sql = build_start_lookup_sql(spec, real_type=real_type, snap_schema="snap")

    if engine == "recap_official":
        rc = import_upstream_recap()
        slots_needed: set[int] = set()
        if "Q3" in shapes:
            slots_needed.update((1, 2, 3))
        if "Q4" in shapes:
            slots_needed.update((1, 2))
        edges_sql = build_shared_edges_sql(
            spec,
            real_type=real_type,
            snap_schema="snap",
            edges_table="edges",
            slots=tuple(sorted(slots_needed)),
        )
        conn.execute(edges_sql)
        edge_columns = {row[0] for row in conn.execute("DESCRIBE edges").fetchall()}
        for sh in shapes:
            _pat, rel, warn = compile_shape_automaton(sh)
            relations[sh] = rel
            warnings_map[sh] = warn
            rc["materialize_transitions"](conn, rel, table_name=transitions_table_name(sh))

    setup_ms = round((time.perf_counter_ns() - t_setup) / 1_000_000, 3)
    print(
        json.dumps(
            {
                "ready": True,
                "setup_ms": setup_ms,
                "duckdb_version": duckdb.__version__,
                "ambiguity_warnings": warnings_map,
            }
        ),
        flush=True,
    )

    try:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            req = json.loads(line)
            op = req.get("op")
            if op == "stop":
                break
            if op == "run_start":
                shape = normalize_shape(req["shape"])
                hop_bound = int(req["hop_bound"])
                start_id = str(req["start_id"])
                timeout_seconds = req.get("timeout_seconds")
                timeout_f = float(timeout_seconds) if timeout_seconds is not None else None
                t0 = time.perf_counter_ns()
                deadline = (time.perf_counter() + timeout_f) if timeout_f is not None else None
                compile_ms = 0.0
                exec_ms = 0.0
                sql_text = ""

                try:
                    if engine == "recap_official":
                        rem = max(0.0, deadline - time.perf_counter()) if deadline is not None else None
                        st_lookup, row, err_lookup, intr = _execute_with_timer(
                            conn, duckdb, start_lookup_sql, [start_id], rem, fetch_all=False
                        )
                        if st_lookup != "ok":
                            client_ms = round((time.perf_counter_ns() - t0) / 1_000_000, 3)
                            print(
                                json.dumps(
                                    {
                                        "status": st_lookup,
                                        "hit": None,
                                        "client_ms": client_ms,
                                        "compile_ms": 0.0,
                                        "exec_ms": client_ms,
                                        "interrupted": intr,
                                        "error": err_lookup,
                                        "sql": "",
                                    }
                                ),
                                flush=True,
                            )
                            continue
                        if row is None:
                            client_ms = round((time.perf_counter_ns() - t0) / 1_000_000, 3)
                            print(
                                json.dumps(
                                    {
                                        "status": "ok",
                                        "hit": False,
                                        "client_ms": client_ms,
                                        "compile_ms": 0.0,
                                        "exec_ms": client_ms,
                                        "interrupted": False,
                                        "error": "",
                                        "sql": "",
                                    }
                                ),
                                flush=True,
                            )
                            continue
                        vid, x0, y0 = row
                        t_comp = time.perf_counter_ns()
                        compiled = compile_recap_d1_for_start(
                            start_vid=int(vid),
                            x0=x0,
                            y0=y0,
                            threshold_c=spec.two_d_threshold,
                            shape=shape,
                            hop_bound=hop_bound,
                            relation=relations[shape],
                            real_type=real_type,
                            edge_columns=edge_columns,
                            edges_table="edges",
                            transitions_table=transitions_table_name(shape),
                            validate=bool(req.get("validate", True)),
                            ambiguity_warning=warnings_map.get(shape),
                        )
                        compile_ms = round((time.perf_counter_ns() - t_comp) / 1_000_000, 3)
                        sql_text = compiled.boolean_sql
                    else:
                        union_mode = "UNION ALL" if engine == "recap_style_sql" else "UNION"
                        t_comp = time.perf_counter_ns()
                        compiled_style = compile_recap_style_bounded_sql(
                            spec=spec,
                            shape=shape,
                            hop_bound=hop_bound,
                            start_id=start_id,
                            constraint=req.get("constraint", "D1"),
                            profile=req.get("profile", "simple"),
                            union_mode=union_mode,
                            real_type=real_type,
                            snap_schema="snap",
                        )
                        compile_ms = round((time.perf_counter_ns() - t_comp) / 1_000_000, 3)
                        sql_text = compiled_style.sql

                    rem = max(0.0, deadline - time.perf_counter()) if deadline is not None else None
                    t_exec = time.perf_counter_ns()
                    status, data, err, intr = _execute_with_timer(
                        conn, duckdb, sql_text, None, rem, fetch_all=False
                    )
                    exec_ms = round((time.perf_counter_ns() - t_exec) / 1_000_000, 3)
                    client_ms = round((time.perf_counter_ns() - t0) / 1_000_000, 3)
                    hit = bool(data[0]) if (status == "ok" and data is not None) else None
                    print(
                        json.dumps(
                            {
                                "status": status,
                                "hit": hit,
                                "client_ms": client_ms,
                                "compile_ms": compile_ms,
                                "exec_ms": exec_ms,
                                "interrupted": intr,
                                "error": err,
                                "sql": sql_text if req.get("return_sql") else "",
                            }
                        ),
                        flush=True,
                    )
                except Exception as exc:
                    client_ms = round((time.perf_counter_ns() - t0) / 1_000_000, 3)
                    print(
                        json.dumps(
                            {
                                "status": "error",
                                "hit": None,
                                "client_ms": client_ms,
                                "compile_ms": compile_ms,
                                "exec_ms": exec_ms,
                                "interrupted": False,
                                "error": f"{type(exc).__name__}: {exc}",
                                "sql": sql_text if req.get("return_sql") else "",
                            }
                        ),
                        flush=True,
                    )
            elif op == "diagnose_start":
                shape = normalize_shape(req["shape"])
                hop_bound = int(req["hop_bound"])
                start_id = str(req["start_id"])
                timeout_f = float(req.get("timeout_seconds", 10.0))
                if engine == "recap_official":
                    row = conn.execute(start_lookup_sql, [start_id]).fetchone()
                    if row is None:
                        print(
                            json.dumps(
                                {
                                    "status": "ok",
                                    "intermediate_paths": 0,
                                    "explain": "",
                                    "sql": "",
                                    "error": "",
                                }
                            ),
                            flush=True,
                        )
                        continue
                    vid, x0, y0 = row
                    compiled = compile_recap_d1_for_start(
                        start_vid=int(vid),
                        x0=x0,
                        y0=y0,
                        threshold_c=spec.two_d_threshold,
                        shape=shape,
                        hop_bound=hop_bound,
                        relation=relations[shape],
                        real_type=real_type,
                        edge_columns=edge_columns,
                        edges_table="edges",
                        transitions_table=transitions_table_name(shape),
                        validate=True,
                    )
                    count_sql = compiled.prefix_count_sql
                    explain_target = compiled.boolean_sql
                else:
                    union_mode = "UNION ALL" if engine == "recap_style_sql" else "UNION"
                    compiled_style = compile_recap_style_bounded_sql(
                        spec=spec,
                        shape=shape,
                        hop_bound=hop_bound,
                        start_id=start_id,
                        union_mode=union_mode,
                        real_type=real_type,
                        snap_schema="snap",
                    )
                    explain_target = compiled_style.sql
                    count_sql = ""
                explain_rows = conn.execute(f"EXPLAIN {explain_target}").fetchall()
                explain_text = "\n".join(f"{r[0]}: {r[1]}" for r in explain_rows)
                intermediate_paths = None
                diag_status = "ok"
                diag_err = ""
                if count_sql:
                    st_c, data_c, err_c, _intr = _execute_with_timer(
                        conn, duckdb, count_sql, None, timeout_f, fetch_all=False
                    )
                    diag_status = st_c
                    diag_err = err_c
                    if st_c == "ok" and data_c is not None:
                        intermediate_paths = int(data_c[0])
                print(
                    json.dumps(
                        {
                            "status": diag_status,
                            "intermediate_paths": intermediate_paths,
                            "explain": explain_text,
                            "sql": explain_target,
                            "error": diag_err,
                        }
                    ),
                    flush=True,
                )
            else:
                print(
                    json.dumps({"status": "error", "error": f"Unknown op: {op}"}),
                    flush=True,
                )
    finally:
        conn.close()


@dataclass
class DuckDBQueryOutcome:
    status: str
    hit: bool | None
    client_ms: float
    setup_ms: float
    compile_ms: float
    exec_ms: float
    peak_rss_mb: float | None
    recovery_ms: float
    error: str
    sql: str = ""


class DuckDBRecapWorker:
    """Manages an isolated persistent DuckDB subprocess for ReCAP / ReCAP-style SQL."""

    def __init__(
        self,
        *,
        engine: str,
        db_path: Path | str,
        graph_name: str,
        shapes: list[str],
        threads: int = 4,
        memory_limit: str = "12GB",
        real_type: RealTypeMode = "decimal",
        scratch_dir: Path | None = None,
        python_bin: str | None = None,
        grace_seconds: float = 5.0,
    ) -> None:
        self.engine = engine
        self.db_path = str(Path(db_path).resolve())
        self.graph_name = graph_name
        self.shapes = [normalize_shape(s) for s in shapes]
        self.threads = int(threads)
        self.memory_limit = memory_limit
        self.memory_limit_bytes = _parse_memory_limit_bytes(memory_limit)
        self.real_type = real_type
        self.scratch_dir = ensure_scratch_env(scratch_dir)
        self.python_bin = python_bin or sys.executable
        self.grace_seconds = float(grace_seconds)
        self._proc: subprocess.Popen[str] | None = None
        self.last_setup_ms: float = 0.0
        self.duckdb_version: str = ""
        self.ambiguity_warnings: dict[str, str | None] = {}

    def start(self) -> float:
        if self._proc is not None and self._proc.poll() is None:
            return self.last_setup_ms
        self._kill()
        env = os.environ.copy()
        scratch_str = str(self.scratch_dir)
        for var in ("TMPDIR", "TMP", "TEMP", "GOTMPDIR", "SQLITE_TMPDIR"):
            env[var] = scratch_str
        src_path = str(EVAL_ROOT / "src")
        prev_py = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_path}:{prev_py}" if prev_py else src_path
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        proc = subprocess.Popen(
            [self.python_bin, "-m", "recap_baseline.duckdb_worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            bufsize=1,
            env=env,
        )
        assert proc.stdin is not None and proc.stdout is not None
        init_payload = {
            "engine": self.engine,
            "db_path": self.db_path,
            "graph_name": self.graph_name,
            "shapes": self.shapes,
            "threads": self.threads,
            "memory_limit": self.memory_limit,
            "real_type": self.real_type,
            "scratch_dir": scratch_str,
        }
        proc.stdin.write(json.dumps(init_payload) + "\n")
        proc.stdin.flush()

        ready, _, _ = select.select([proc.stdout], [], [], 120.0)
        if not ready:
            _kill_process_group(proc)
            out, err = proc.communicate()
            raise RuntimeError(f"DuckDB worker startup timed out: {err or out}")
        ready_line = proc.stdout.readline()
        if not ready_line:
            out, err = proc.communicate()
            raise RuntimeError(f"DuckDB worker died on startup ({proc.returncode}): {err or out}")
        info = json.loads(ready_line)
        if not info.get("ready"):
            _kill_process_group(proc)
            raise RuntimeError(f"DuckDB worker failed to initialize: {info}")
        self._proc = proc
        self.last_setup_ms = float(info["setup_ms"])
        self.duckdb_version = str(info.get("duckdb_version", ""))
        self.ambiguity_warnings = dict(info.get("ambiguity_warnings") or {})
        return self.last_setup_ms

    def _kill(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        _kill_process_group(proc)
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                if proc.stdin is not None:
                    proc.stdin.write(json.dumps({"op": "stop"}) + "\n")
                    proc.stdin.flush()
                    proc.stdin.close()
                    proc.stdin = None
                proc.wait(timeout=5)
            except Exception:
                _kill_process_group(proc)
                try:
                    proc.communicate(timeout=5)
                except Exception:
                    pass
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass

    def run_start(
        self,
        *,
        start_id: str,
        shape: str,
        hop_bound: int,
        timeout_seconds: float,
        return_sql: bool = False,
        validate: bool = True,
    ) -> DuckDBQueryOutcome:
        recovery_ms = 0.0
        if self._proc is None or self._proc.poll() is not None:
            t_rec = time.perf_counter_ns()
            self.start()
            recovery_ms = round((time.perf_counter_ns() - t_rec) / 1_000_000, 3)

        proc = self._proc
        assert proc is not None and proc.stdin is not None and proc.stdout is not None
        peak_rss = _process_rss_bytes(proc.pid) or 0
        stop_mon = threading.Event()
        rss_exceeded = threading.Event()

        def _monitor() -> None:
            nonlocal peak_rss
            while not stop_mon.is_set() and proc.poll() is None:
                rss = _process_rss_bytes(proc.pid)
                if rss is not None:
                    if rss > peak_rss:
                        peak_rss = rss
                    if self.memory_limit_bytes > 0 and rss > self.memory_limit_bytes:
                        rss_exceeded.set()
                        _kill_process_group(proc)
                        return
                stop_mon.wait(0.02)

        mon = threading.Thread(target=_monitor, daemon=True)
        mon.start()
        t_wall = time.perf_counter_ns()
        try:
            proc.stdin.write(
                json.dumps(
                    {
                        "op": "run_start",
                        "start_id": start_id,
                        "shape": shape,
                        "hop_bound": hop_bound,
                        "timeout_seconds": timeout_seconds,
                        "return_sql": return_sql,
                        "validate": validate,
                    }
                )
                + "\n"
            )
            proc.stdin.flush()
            wait_s = max(1.0, float(timeout_seconds)) + self.grace_seconds
            ready, _, _ = select.select([proc.stdout], [], [], wait_s)
            if not ready:
                wall_ms = round((time.perf_counter_ns() - t_wall) / 1_000_000, 3)
                stop_mon.set()
                mon.join(timeout=1)
                self._kill()
                if rss_exceeded.is_set():
                    return DuckDBQueryOutcome(
                        status="error",
                        hit=None,
                        client_ms=wall_ms,
                        setup_ms=self.last_setup_ms,
                        compile_ms=0.0,
                        exec_ms=wall_ms,
                        peak_rss_mb=round(peak_rss / (1024**2), 3) if peak_rss else None,
                        recovery_ms=recovery_ms,
                        error=f"memory_limit_exceeded ({self.memory_limit})",
                    )
                return DuckDBQueryOutcome(
                    status="timeout",
                    hit=None,
                    client_ms=wall_ms,
                    setup_ms=self.last_setup_ms,
                    compile_ms=0.0,
                    exec_ms=wall_ms,
                    peak_rss_mb=round(peak_rss / (1024**2), 3) if peak_rss else None,
                    recovery_ms=recovery_ms,
                    error=f"watchdog_kill_after_interrupt_grace ({wait_s:.1f}s)",
                )
            resp_line = proc.stdout.readline()
            wall_ms = round((time.perf_counter_ns() - t_wall) / 1_000_000, 3)
            stop_mon.set()
            mon.join(timeout=1)
            if not resp_line:
                self._kill()
                if rss_exceeded.is_set():
                    return DuckDBQueryOutcome(
                        status="error",
                        hit=None,
                        client_ms=wall_ms,
                        setup_ms=self.last_setup_ms,
                        compile_ms=0.0,
                        exec_ms=wall_ms,
                        peak_rss_mb=round(peak_rss / (1024**2), 3) if peak_rss else None,
                        recovery_ms=recovery_ms,
                        error=f"memory_limit_exceeded ({self.memory_limit})",
                    )
                return DuckDBQueryOutcome(
                    status="error",
                    hit=None,
                    client_ms=wall_ms,
                    setup_ms=self.last_setup_ms,
                    compile_ms=0.0,
                    exec_ms=wall_ms,
                    peak_rss_mb=round(peak_rss / (1024**2), 3) if peak_rss else None,
                    recovery_ms=recovery_ms,
                    error="DuckDB worker exited unexpectedly",
                )
            resp = json.loads(resp_line)
            if rss_exceeded.is_set():
                self._kill()
                return DuckDBQueryOutcome(
                    status="error",
                    hit=None,
                    client_ms=wall_ms,
                    setup_ms=self.last_setup_ms,
                    compile_ms=float(resp.get("compile_ms", 0.0)),
                    exec_ms=float(resp.get("exec_ms", wall_ms)),
                    peak_rss_mb=round(peak_rss / (1024**2), 3) if peak_rss else None,
                    recovery_ms=recovery_ms,
                    error=f"memory_limit_exceeded ({self.memory_limit})",
                )
            if resp.get("status") != "ok" or resp.get("interrupted"):
                # Reset worker after any timeout/error/interrupt so memory/cache
                # state cannot leak into the next start.
                self._kill()
            return DuckDBQueryOutcome(
                status=str(resp["status"]),
                hit=resp.get("hit"),
                client_ms=float(resp.get("client_ms", wall_ms)),
                setup_ms=self.last_setup_ms,
                compile_ms=float(resp.get("compile_ms", 0.0)),
                exec_ms=float(resp.get("exec_ms", 0.0)),
                peak_rss_mb=round(peak_rss / (1024**2), 3) if peak_rss else None,
                recovery_ms=recovery_ms,
                error=str(resp.get("error", "")),
                sql=str(resp.get("sql", "")),
            )
        finally:
            stop_mon.set()
            mon.join(timeout=1)

    def diagnose_start(
        self,
        *,
        start_id: str,
        shape: str,
        hop_bound: int,
        timeout_seconds: float = 10.0,
    ) -> dict[str, Any]:
        if self._proc is None or self._proc.poll() is not None:
            self.start()
        proc = self._proc
        assert proc is not None and proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(
            json.dumps(
                {
                    "op": "diagnose_start",
                    "start_id": start_id,
                    "shape": shape,
                    "hop_bound": hop_bound,
                    "timeout_seconds": timeout_seconds,
                }
            )
            + "\n"
        )
        proc.stdin.flush()
        ready, _, _ = select.select([proc.stdout], [], [], max(5.0, timeout_seconds) + self.grace_seconds)
        if not ready:
            self._kill()
            return {"status": "timeout", "intermediate_paths": None, "explain": "", "sql": "", "error": "diag timeout"}
        line = proc.stdout.readline()
        if not line:
            self._kill()
            return {"status": "error", "intermediate_paths": None, "explain": "", "sql": "", "error": "diag worker died"}
        return json.loads(line)


if __name__ == "__main__":
    _worker_main()
