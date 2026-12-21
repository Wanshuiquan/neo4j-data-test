from __future__ import annotations

import csv
import concurrent.futures
import hashlib
import itertools
import json
import os
import re as _re
import select
import signal
import subprocess
import tempfile
import threading
import uuid
import fcntl
from contextlib import contextmanager
import sys
import importlib.machinery
import importlib.util
import time
from pathlib import Path

# Increase CSV field size limit for datasets with very wide rows (e.g. telecom
# with 1000+ integer columns).  Python default is 131072; 2 MiB is safe.
csv.field_size_limit(2 * 1024 * 1024)

# The repository has a top-level neo4j/ data directory and DuckPGQ-only
# environments do not install the Neo4j driver. Load it only for Neo4jAdapter.
GraphDatabase = Query = None
Neo4jError = ServiceUnavailable = ()

from benchmark_core import DatasetConfig, EngineAdapter, QueryResult


ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_IMPORT_ROOT = ROOT_DIR / "neo4j" / "import"
GRAPH_LOADER_MARKER_VERSION = 3


def _load_neo4j_driver():
    """Load installed neo4j while excluding this repository's data directory."""
    search_path = []
    for entry in sys.path:
        candidate = Path(entry or os.getcwd()).resolve()
        if candidate in {ROOT_DIR, ROOT_DIR / "src"}:
            continue
        search_path.append(entry)
    spec = importlib.machinery.PathFinder.find_spec("neo4j", search_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(
            "Neo4jAdapter requires the 'neo4j' Python package; "
            "DuckPGQ and GraphLite adapters do not require it"
        )
    module = importlib.util.module_from_spec(spec)
    previous = sys.modules.get("neo4j")
    sys.modules["neo4j"] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        if previous is None:
            sys.modules.pop("neo4j", None)
        else:
            sys.modules["neo4j"] = previous
        raise
    return module, module.exceptions.Neo4jError, module.exceptions.ServiceUnavailable


def _quote_ident(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _quote_gql_identifier(identifier: str) -> str:
    return "`" + identifier.replace("`", "``") + "`"


def _gql_identifier(identifier: str) -> str:
    if identifier and (identifier[0].isalpha() or identifier[0] == "_") and all(
        ch.isalnum() or ch == "_" for ch in identifier
    ):
        return identifier
    return _quote_gql_identifier(identifier)


def _safe_table_name(prefix: str, dataset_name: str) -> str:
    sanitized = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in dataset_name)
    return f"{prefix}_{sanitized}"


def _graphlite_graph_name(dataset_name: str) -> str:
    sanitized = "".join(ch if ch.isalnum() else "_" for ch in dataset_name)
    return sanitized or "dataset"


def _chunked(items: list, size: int):
    for index in range(0, len(items), size):
        yield items[index : index + size]


def _gql_string_literal(value: str) -> str:
    escaped_parts: list[str] = []
    for char in value:
        codepoint = ord(char)
        if char == "\\":
            escaped_parts.append("\\\\")
        elif char == "'":
            escaped_parts.append("\\'")
        elif char == "\n":
            escaped_parts.append("\\n")
        elif char == "\r":
            escaped_parts.append("\\r")
        elif char == "\t":
            escaped_parts.append("\\t")
        elif codepoint < 32 or codepoint > 126:
            escaped_parts.append(f"\\u{codepoint:04x}")
        else:
            escaped_parts.append(char)
    return "'" + "".join(escaped_parts) + "'"


def _gql_property_name(name: str) -> str:
    if name.replace("_", "a").isalnum() and not name[0].isdigit():
        return name
    return _quote_gql_identifier(name)


def _gql_value(value: str, type_name: str | None) -> str | None:
    if value in (None, ""):
        return None
    if type_name in {"integer", "float"}:
        return value
    lowered = value.lower()
    if lowered in {"true", "false"}:
        return lowered.upper()
    return _gql_string_literal(value)


def _pattern_matches(pattern_name: str, rels: list[str], a: str, b: str, c: str) -> bool:
    if not rels:
        return pattern_name in {"pattern1", "pattern2", "pattern7", "pattern11"}
    abc = {a, b, c}

    if pattern_name == "pattern1":
        return all(r in abc for r in rels)
    if pattern_name == "pattern2":
        return all(r == a for r in rels)
    if pattern_name == "pattern3":
        return rels == [a, b, c]
    if pattern_name == "pattern4":
        return rels[-1] == b and all(r == a for r in rels[:-1])
    if pattern_name == "pattern5":
        return len(rels) == 1 and rels[0] in abc
    if pattern_name == "pattern6":
        return all(r == a for r in rels)
    if pattern_name == "pattern7":
        valid = [[a], [b], [c], [a, b], [a, c], [b, c], [a, b, c]]
        return rels in valid
    if pattern_name == "pattern8":
        return len(rels) == 2 and rels[0] == a and rels[1] in {b, c}
    if pattern_name == "pattern9":
        return rels in [[a], [a, b], [a, c], [a, b, c]]
    if pattern_name == "pattern10":
        return rels == [c] or (rels[0] == a and all(r == b for r in rels[1:]))
    if pattern_name == "pattern11":
        return all(r == b for r in rels) or (rels[0] == a and all(r == b for r in rels[1:]))
    if pattern_name == "pattern12":
        return len(rels) >= 2 and rels[0] == a and rels[1] == b and all(r == c for r in rels[2:])
    return False


def _max_depth_for_pattern(pattern_name: str) -> int:
    depths = {
        "pattern1": 4,
        "pattern2": 4,
        "pattern3": 3,
        "pattern4": 4,
        "pattern5": 1,
        "pattern6": 4,
        "pattern7": 3,
        "pattern8": 2,
        "pattern9": 3,
        "pattern10": 4,
        "pattern11": 4,
        "pattern12": 4,
    }
    return depths.get(pattern_name, 4)


def _enumerate_pattern_sequences(pattern_name: str, a: str, b: str, c: str) -> list[list[str]]:
    rel_types = [a, b, c]
    sequences: list[list[str]] = []
    for depth in range(0, _max_depth_for_pattern(pattern_name) + 1):
        for rels in itertools.product(rel_types, repeat=depth):
            rel_list = list(rels)
            if _pattern_matches(pattern_name, rel_list, a, b, c):
                sequences.append(rel_list)
    return sequences


def _rpq_to_path_types_regex(pattern_name: str, a: str, b: str, c: str) -> str:
    """Return a full-match regex for the comma-separated path_types string.

    Translates each RPQ pattern (the same ones in query_template.py) into a
    regex over the accumulated `path_types` column so the engine can filter
    paths natively rather than in Python post-processing.
    """
    A = _re.escape(a)
    B = _re.escape(b)
    C = _re.escape(c)
    mapping = {
        "pattern1":  f"(({A}|{B}|{C})(,({A}|{B}|{C}))*)?",      # (a|b|c)*
        "pattern2":  f"({A}(,{A})*)?",                          # a*
        "pattern3":  f"{A},{B},{C}",                             # a/b/c
        "pattern4":  f"({A},)*{B}",                              # a*/b
        "pattern5":  f"({A}|{B}|{C})",                          # (a|b|c)
        "pattern6":  f"{A}(,{A})*",                             # a+
        "pattern7":  f"({A}|{B}|{C}|{A},{B}|{A},{C}|{B},{C}|{A},{B},{C})?",  # a?/b?/c?
        "pattern8":  f"{A},({B}|{C})",                          # a/(b|c)
        "pattern9":  f"({A}|{A},{B}|{A},{C}|{A},{B},{C})",      # a/b?/c?
        "pattern10": f"({C}|{A}(,{B})*)",                       # (a/b*)|c
        "pattern11": f"({B}(,{B})*|{A}(,{B})*)?",              # a?/b*
        "pattern12": f"{A},{B}(,{C})*",                         # a/b/c*
    }
    inner = mapping.get(pattern_name, f"({A}|{B}|{C})(,({A}|{B}|{C}))*")
    return f"^{inner}$"


def _template_sql_where(
    template_name: str,
    threshold: float,
    engine: str,
    end_prop_expr: str,
) -> tuple[str, list]:
    """Return (WHERE fragment, extra params) for the given query template.

    engine: 'duckdb' uses boolean ok3/ok5 directly; 'sqlite' uses INTEGER 1/0.
    The fragment is ANDed into the final SELECT WHERE clause.
    """
    bool_true = "" if engine == "duckdb" else " = 1"
    if template_name == "regular1":
        return "w.count_v > 0", []
    if template_name == "regular2":
        return "w.count_v > 0 AND (w.max_v - w.min_v) <= ?", [threshold]
    if template_name == "regular3":
        return f"w.ok3{bool_true}", []
    if template_name == "regular4":
        # max(|max_v - avg|, |avg - min_v|) <= threshold
        # equivalent to both deviations <= threshold individually
        return (
            "w.count_v > 0 AND w.max_v IS NOT NULL"
            " AND ABS(w.max_v - w.sum_v / NULLIF(w.count_v, 0)) <= ?"
            " AND ABS(w.sum_v / NULLIF(w.count_v, 0) - w.min_v) <= ?",
            [threshold, threshold],
        )
    if template_name == "regular5":
        return f"w.ok5{bool_true}", []
    if template_name == "condition_diff_from_first":
        return "w.depth > 0 AND w.all_diff_start", []
    if template_name == "condition_increasing":
        return "w.depth > 0 AND w.strict_inc", []
    if template_name == "condition_sum_below_threshold":
        return "w.count_v > 0 AND w.sum_v <= ?", [threshold]
    if template_name == "condition_parity_constant":
        return "w.depth > 1 AND w.parity_ok AND w.odd_set AND w.even_set", []
    if template_name == "condition_cycle_preserve_amount":
        return (
            f"w.depth > 0 AND w.node_id = ? AND w.start_v IS NOT NULL AND {end_prop_expr} IS NOT NULL "
            f"AND {end_prop_expr} = w.start_v",
            [],
        )
    return "1=1", []


_ADJACENCY_CREATE_RE = _re.compile(
    r"^\s*CREATE\s+OR\s+REPLACE\s+TEMP\s+TABLE\s+(?:temp\.main\.)?cpq_millennium_adjacency\s+AS\b",
    _re.IGNORECASE,
)


def split_sqlpgq_adjacency_statement(sql: str) -> tuple[str | None, str]:
    """Split an optional SQL/PGQ adjacency temp-table setup from the main query."""
    if not _ADJACENCY_CREATE_RE.match(sql):
        return None, sql
    in_single_quote = False
    paren_depth = 0
    semi_idx: int | None = None
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if in_single_quote:
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    i += 2
                    continue
                in_single_quote = False
        else:
            if ch == "'":
                in_single_quote = True
            elif ch == "(":
                paren_depth += 1
            elif ch == ")":
                if paren_depth > 0:
                    paren_depth -= 1
            elif ch == ";" and paren_depth == 0:
                semi_idx = i
                break
        i += 1
    if semi_idx is None:
        return None, sql
    setup_sql = sql[:semi_idx].strip()
    query_sql = sql[semi_idx + 1:].strip()
    if "GRAPH_TABLE" not in setup_sql.upper() or not query_sql:
        return None, sql
    return setup_sql, query_sql


def _execute_duckdb_with_interrupt(
    conn: Any,
    duckdb_mod: Any,
    sql: str,
    timeout_seconds: float | None,
    *,
    fetch: bool = True,
) -> tuple[str, list[Any], str, str, bool]:
    """Execute one DuckDB SQL statement with lock-guarded con.interrupt()."""
    lock = threading.Lock()
    done = False
    interrupted = False

    def _interrupt() -> None:
        nonlocal interrupted
        with lock:
            if done:
                return
            interrupted = True
            interrupt_fn = getattr(conn, "interrupt", None)
            if callable(interrupt_fn):
                try:
                    interrupt_fn()
                except Exception:
                    pass

    timer: threading.Timer | None = None
    if timeout_seconds is not None:
        timer = threading.Timer(max(0.0, float(timeout_seconds)), _interrupt)
        timer.daemon = True
        timer.start()

    interrupt_exc = getattr(duckdb_mod, "InterruptException", ()) if duckdb_mod is not None else ()
    try:
        cur = conn.execute(sql)
        rows = cur.fetchall() if fetch else []
        with lock:
            done = True
        if timer is not None:
            timer.cancel()
        return "ok", rows, "", "none", interrupted
    except Exception as exc:
        with lock:
            done = True
        if timer is not None:
            timer.cancel()
        if (interrupt_exc and isinstance(exc, interrupt_exc)) or (
            interrupted and "interrupt" in str(exc).lower()
        ):
            return "timeout", [], str(exc), "engine_interrupt", True
        return "error", [], str(exc), "none", interrupted


def _duckdb_temp_config() -> dict[str, str]:
    temp_root = os.environ.get("TMPDIR")
    return {"temp_directory": str(Path(temp_root) / f"cpq-duckdb-{os.getpid()}")} if temp_root else {}


def _execute_with_duckdb_timeout(conn, sql: str, params: list[object], timeout_seconds: float | None):
    if timeout_seconds is None:
        return conn.execute(sql, params).fetchall()

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        future = executor.submit(lambda: conn.execute(sql, params).fetchall())
        try:
            return future.result(timeout=timeout_seconds)
        except concurrent.futures.TimeoutError as exc:
            # Cancel the currently running statement on this connection.
            conn.interrupt()
            raise TimeoutError(f"query exceeded timeout ({timeout_seconds}s)") from exc
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def _process_rss_bytes(pid: int) -> int | None:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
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


def _execute_duckpgq_isolated(
    database: str,
    extension_directory: str,
    sql: str,
    timeout_seconds: float | None,
    memory_limit_bytes: int,
) -> QueryResult:
    """Execute one native DuckPGQ statement in a disposable process.

    DuckDB's connection interrupt does not guarantee that extension-owned
    memory has been released before the caller continues. A process boundary
    makes timeout cancellation and memory reclamation deterministic.
    """
    process = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--duckpgq-query-worker",
         database, extension_directory],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        bufsize=1,
    )
    peak_rss = 0
    stop_monitor = threading.Event()
    memory_exceeded = threading.Event()

    def monitor() -> None:
        nonlocal peak_rss
        while not stop_monitor.is_set() and process.poll() is None:
            rss = _process_rss_bytes(process.pid)
            if rss is not None:
                peak_rss = max(peak_rss, rss)
                if memory_limit_bytes > 0 and rss > memory_limit_bytes:
                    memory_exceeded.set()
                    _kill_process_group(process)
                    return
            stop_monitor.wait(0.05)

    monitor_thread = threading.Thread(target=monitor, daemon=True)
    monitor_thread.start()
    started = time.perf_counter_ns()
    try:
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(json.dumps({"sql": sql}))
        process.stdin.close()
        process.stdin = None

        ready, _, _ = select.select([process.stdout], [], [], 60)
        if not ready or process.stdout.readline().strip() != "__CPQ_DUCKPGQ_READY__":
            _kill_process_group(process)
            stdout, stderr = process.communicate()
            return QueryResult(
                round((time.perf_counter_ns() - started) / 1_000_000, 3), 0, "error",
                f"DuckPGQ worker failed to initialize: {stderr or stdout}",
                "isolated_query_process", "procfs", 0, 0, peak_rss or None,
            )

        query_started = time.perf_counter_ns()
        try:
            stdout, stderr = process.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            _kill_process_group(process)
            process.communicate()
            duration_ms = 0.0 if timeout_seconds is None else round(timeout_seconds * 1000, 3)
            return QueryResult(
                duration_ms, 0, "timeout", f"query exceeded timeout ({timeout_seconds}s)",
                "isolated_query_process", "procfs", 0, 0, peak_rss or None,
            )

        duration_ms = round((time.perf_counter_ns() - query_started) / 1_000_000, 3)
        if memory_exceeded.is_set():
            return QueryResult(
                duration_ms, 0, "error",
                f"memory_limit_exceeded: query exceeded DuckPGQ memory safety limit ({memory_limit_bytes} bytes)",
                "isolated_query_process", "procfs", 0, 0, peak_rss or None,
                timeout_source=None,
            )
        if process.returncode != 0:
            return QueryResult(
                duration_ms, 0, "error",
                f"DuckPGQ worker exited {process.returncode}: {stderr or stdout}",
                "isolated_query_process", "procfs", 0, 0, peak_rss or None,
            )
        lines = [line for line in stdout.splitlines() if line.strip()]
        payload = json.loads(lines[-1])
        return QueryResult(
            float(payload["duration_ms"]), int(payload["record_count"]), "ok", "",
            "isolated_query_process", "procfs", 0, 0, peak_rss or None,
        )
    except Exception as exc:
        _kill_process_group(process)
        try:
            process.communicate(timeout=5)
        except (subprocess.TimeoutExpired, ValueError):
            pass
        return QueryResult(
            round((time.perf_counter_ns() - started) / 1_000_000, 3), 0, "error", str(exc),
            "isolated_query_process", "procfs", 0, 0, peak_rss or None,
        )
    finally:
        stop_monitor.set()
        monitor_thread.join(timeout=1)


def _duckpgq_query_worker(database: str, extension_directory: str) -> None:
    import duckdb  # type: ignore

    request = json.loads(sys.stdin.read())
    connection = duckdb.connect(database, config=_duckdb_temp_config())
    connection.execute(
        "SET extension_directory='" + str(Path(extension_directory).resolve()).replace("'", "''") + "'"
    )
    connection.execute("LOAD duckpgq")
    print("__CPQ_DUCKPGQ_READY__", flush=True)
    started = time.perf_counter_ns()
    rows = connection.execute(request["sql"]).fetchall()
    duration_ms = round((time.perf_counter_ns() - started) / 1_000_000, 3)
    print(json.dumps({"duration_ms": duration_ms, "record_count": len(rows)}), flush=True)
    connection.close()


def _duckpgq_persistent_worker(
    database: str,
    extension_directory: str,
    property_graph_ddl: str | None = None,
) -> None:
    import duckdb  # type: ignore

    con = duckdb.connect(database, config=_duckdb_temp_config())
    if extension_directory and extension_directory != "__NONE__":
        con.execute(
            "SET extension_directory='" + str(Path(extension_directory).resolve()).replace("'", "''") + "'"
        )
        con.execute("LOAD duckpgq")
        if property_graph_ddl:
            try:
                con.execute("DESCRIBE PROPERTY GRAPH cpq_graph").fetchall()
            except Exception:
                try:
                    con.execute(property_graph_ddl)
                except Exception as exc:
                    if "already exists" not in str(exc).lower():
                        raise
    print("__CPQ_DUCKPGQ_READY__", flush=True)
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            req = json.loads(line)
            op = req.get("op")
            if op == "stop":
                break
            if op != "exec":
                print(
                    json.dumps({
                        "status": "error",
                        "timeout_source": "none",
                        "error": f"Unsupported worker op: {op}",
                        "record_count": 0,
                        "interrupted": False,
                    }),
                    flush=True,
                )
                continue
            status, rows, error, timeout_source, interrupted = _execute_duckdb_with_interrupt(
                con,
                duckdb,
                req["sql"],
                req.get("timeout_seconds"),
                fetch=bool(req.get("fetch", True)),
            )
            print(
                json.dumps({
                    "status": status,
                    "timeout_source": timeout_source,
                    "error": error,
                    "record_count": len(rows) if req.get("fetch", True) else 0,
                    "interrupted": interrupted,
                }),
                flush=True,
            )
    finally:
        con.close()


class _DuckPgqPersistentWorker:
    """Manage a persistent DuckDB/DuckPGQ worker process across queries."""

    def __init__(
        self,
        database: str,
        extension_directory: str | None,
        memory_limit_bytes: int,
        property_graph_ddl: str | None = None,
    ):
        self.database = database
        self.extension_directory = extension_directory
        self.memory_limit_bytes = memory_limit_bytes
        self.property_graph_ddl = property_graph_ddl
        self._process: subprocess.Popen[str] | None = None

    def _ensure_started(self) -> subprocess.Popen[str]:
        if self._process is not None and self._process.poll() is None:
            return self._process
        self._reset_worker()
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--duckpgq-persistent-worker",
            self.database,
            self.extension_directory if self.extension_directory else "__NONE__",
        ]
        if self.property_graph_ddl:
            cmd.append(self.property_graph_ddl)
        process = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            bufsize=1,
        )
        assert process.stdout is not None
        ready, _, _ = select.select([process.stdout], [], [], 60)
        if not ready:
            _kill_process_group(process)
            stdout, stderr = process.communicate()
            raise RuntimeError(
                f"DuckPGQ persistent worker timed out initializing: {stderr or stdout}"
            )
        ready_line = process.stdout.readline().strip()
        if ready_line != "__CPQ_DUCKPGQ_READY__":
            _kill_process_group(process)
            stdout, stderr = process.communicate()
            raise RuntimeError(
                f"DuckPGQ persistent worker failed to initialize: {stderr or stdout or ready_line}"
            )
        self._process = process
        return process

    def _reset_worker(self) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        _kill_process_group(process)
        try:
            process.communicate(timeout=5)
        except (subprocess.TimeoutExpired, ValueError):
            pass
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass

    def close(self) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        if process.poll() is None:
            try:
                if process.stdin is not None:
                    process.stdin.write(json.dumps({"op": "stop"}) + "\n")
                    process.stdin.flush()
                    process.stdin.close()
                    process.stdin = None
                process.wait(timeout=5)
            except Exception:
                _kill_process_group(process)
                try:
                    process.communicate(timeout=5)
                except (subprocess.TimeoutExpired, ValueError):
                    pass
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass

    def _memory_limit_response(self) -> dict[str, Any]:
        return {
            "status": "error",
            "timeout_source": None,
            "error": (
                f"memory_limit_exceeded: query exceeded DuckPGQ memory safety limit "
                f"({self.memory_limit_bytes} bytes)"
            ),
            "record_count": 0,
            "interrupted": False,
        }

    def _run_op(
        self,
        sql: str,
        timeout_seconds: float | None,
        *,
        fetch: bool,
    ) -> tuple[dict[str, Any], int | None]:
        process = self._process
        assert process is not None and process.stdin is not None and process.stdout is not None
        peak_rss = _process_rss_bytes(process.pid) or 0
        stop_monitor = threading.Event()
        memory_exceeded = threading.Event()

        def monitor() -> None:
            nonlocal peak_rss
            while not stop_monitor.is_set() and process.poll() is None:
                rss = _process_rss_bytes(process.pid)
                if rss is not None:
                    peak_rss = max(peak_rss, rss)
                    if self.memory_limit_bytes > 0 and rss > self.memory_limit_bytes:
                        memory_exceeded.set()
                        _kill_process_group(process)
                        return
                stop_monitor.wait(0.02)

        monitor_thread = threading.Thread(target=monitor, daemon=True)
        monitor_thread.start()
        try:
            payload = json.dumps({
                "op": "exec",
                "sql": sql,
                "timeout_seconds": timeout_seconds,
                "fetch": fetch,
            })
            process.stdin.write(payload + "\n")
            process.stdin.flush()

            grace_timeout = (
                max(0.0, float(timeout_seconds)) + 5.0
                if timeout_seconds is not None
                else None
            )
            ready, _, _ = select.select([process.stdout], [], [], grace_timeout)
            if not ready:
                stop_monitor.set()
                monitor_thread.join(timeout=1)
                if memory_exceeded.is_set():
                    return self._memory_limit_response(), peak_rss or None
                _kill_process_group(process)
                return {
                    "status": "timeout",
                    "timeout_source": "watchdog_kill_after_interrupt_grace",
                    "error": f"query exceeded DuckPGQ interrupt grace timeout ({grace_timeout}s)",
                    "record_count": 0,
                    "interrupted": True,
                }, peak_rss or None
            resp_line = process.stdout.readline()
            if not resp_line:
                stop_monitor.set()
                monitor_thread.join(timeout=1)
                if memory_exceeded.is_set():
                    return self._memory_limit_response(), peak_rss or None
                stdout, stderr = process.communicate()
                return {
                    "status": "error",
                    "timeout_source": "none",
                    "error": f"DuckPGQ worker exited {process.returncode}: {stderr or stdout}",
                    "record_count": 0,
                    "interrupted": False,
                }, peak_rss or None
            resp = json.loads(resp_line)
            if memory_exceeded.is_set():
                return self._memory_limit_response(), peak_rss or None
            return resp, peak_rss or None
        except Exception as exc:
            _kill_process_group(process)
            if memory_exceeded.is_set():
                return self._memory_limit_response(), peak_rss or None
            return {
                "status": "error",
                "timeout_source": "none",
                "error": str(exc),
                "record_count": 0,
                "interrupted": False,
            }, peak_rss or None
        finally:
            stop_monitor.set()
            monitor_thread.join(timeout=1)

    def execute_split(
        self,
        setup_sql: str | None,
        query_sql: str,
        timeout_seconds: float | None,
    ) -> QueryResult:
        try:
            process = self._ensure_started()
        except Exception as exc:
            return QueryResult(
                duration_ms=0.0,
                record_count=0,
                status="error",
                error=str(exc),
                memory_scope="persistent_query_worker",
                memory_source="procfs",
                timing_scope="client_end_to_end",
                adjacency_build_ms=0.0 if setup_sql is not None else None,
                query_execution_ms=0.0,
                cleanup_duration_ms=0.0 if setup_sql is not None else None,
                timeout_source="none",
            )

        rss_before = _process_rss_bytes(process.pid)
        peak_rss = rss_before or 0
        adjacency_build_ms: float | None = None
        setup_interrupted = False

        if setup_sql is not None:
            t0 = time.perf_counter_ns()
            resp1, op_peak1 = self._run_op(setup_sql, timeout_seconds, fetch=False)
            adjacency_build_ms = round((time.perf_counter_ns() - t0) / 1_000_000, 3)
            if op_peak1:
                peak_rss = max(peak_rss, op_peak1)
            setup_interrupted = bool(resp1.get("interrupted"))
            if resp1.get("status") != "ok":
                rss_after = _process_rss_bytes(process.pid)
                self._reset_worker()
                return QueryResult(
                    duration_ms=adjacency_build_ms,
                    record_count=0,
                    status=resp1.get("status", "error"),
                    error=resp1.get("error", ""),
                    memory_scope="persistent_query_worker",
                    memory_source="procfs",
                    memory_before_bytes=rss_before,
                    memory_after_bytes=rss_after,
                    memory_peak_bytes=peak_rss or None,
                    timing_scope="client_end_to_end",
                    adjacency_build_ms=adjacency_build_ms,
                    query_execution_ms=0.0,
                    cleanup_duration_ms=0.0,
                    timeout_source=resp1.get("timeout_source", "none"),
                )

        t1 = time.perf_counter_ns()
        resp2, op_peak2 = self._run_op(query_sql, timeout_seconds, fetch=True)
        query_execution_ms = round((time.perf_counter_ns() - t1) / 1_000_000, 3)
        if op_peak2:
            peak_rss = max(peak_rss, op_peak2)
        if resp2.get("status") != "ok":
            rss_after = _process_rss_bytes(process.pid)
            self._reset_worker()
            return QueryResult(
                duration_ms=round((adjacency_build_ms or 0.0) + query_execution_ms, 3),
                record_count=0,
                status=resp2.get("status", "error"),
                error=resp2.get("error", ""),
                memory_scope="persistent_query_worker",
                memory_source="procfs",
                memory_before_bytes=rss_before,
                memory_after_bytes=rss_after,
                memory_peak_bytes=peak_rss or None,
                timing_scope="client_end_to_end",
                adjacency_build_ms=adjacency_build_ms,
                query_execution_ms=query_execution_ms,
                cleanup_duration_ms=0.0,
                timeout_source=resp2.get("timeout_source", "none"),
            )

        cleanup_duration_ms: float | None = None
        if setup_sql is not None:
            t2 = time.perf_counter_ns()
            resp3, op_peak3 = self._run_op(
                "DROP TABLE IF EXISTS temp.main.cpq_millennium_adjacency",
                30.0,
                fetch=False,
            )
            cleanup_duration_ms = round((time.perf_counter_ns() - t2) / 1_000_000, 3)
            if op_peak3:
                peak_rss = max(peak_rss, op_peak3)
            rss_after = _process_rss_bytes(process.pid)
            if (
                resp3.get("status") != "ok"
                or resp3.get("interrupted")
                or resp2.get("interrupted")
                or setup_interrupted
            ):
                self._reset_worker()
        else:
            rss_after = _process_rss_bytes(process.pid)
            if resp2.get("interrupted"):
                self._reset_worker()

        return QueryResult(
            duration_ms=round((adjacency_build_ms or 0.0) + query_execution_ms, 3),
            record_count=int(resp2.get("record_count", 0)),
            status="ok",
            error="",
            memory_scope="persistent_query_worker",
            memory_source="procfs",
            memory_before_bytes=rss_before,
            memory_after_bytes=rss_after,
            memory_peak_bytes=peak_rss or None,
            timing_scope="client_end_to_end",
            adjacency_build_ms=adjacency_build_ms,
            query_execution_ms=query_execution_ms,
            cleanup_duration_ms=cleanup_duration_ms,
            timeout_source="none",
        )


def _execute_with_sqlite_timeout(conn, sql: str, params: list[object], timeout_seconds: float | None):
    if timeout_seconds is None:
        return conn.execute(sql, params).fetchall()

    deadline = time.perf_counter() + timeout_seconds

    def _progress() -> int:
        return 1 if time.perf_counter() >= deadline else 0

    # Check timeout periodically while SQLite VM executes bytecode.
    conn.set_progress_handler(_progress, 5000)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.set_progress_handler(None, 0)


_NEO4J_TIMEOUT_INDICATORS = (
    "TRANSACTIONTIMEDOUT",
    "LOCKACQUISITIONTIMEOUT",
    "TIMEOUT",
    "TIMED OUT",
    "TIMEDOUT",
    "TRANSACTION TIME LIMIT",
)


def _is_neo4j_server_timeout(exc: Exception) -> bool:
    code = getattr(exc, "code", "")
    if callable(code):
        try:
            code = code()
        except Exception:
            code = ""
    combined = f"{code or ''} {exc}".upper()
    return any(token in combined for token in _NEO4J_TIMEOUT_INDICATORS)


class Neo4jAdapter(EngineAdapter):
    engine_name = "neo4j"
    memory_scope = "client_process"

    def __init__(self, uri: str, user: str, password: str, database: str):
        global GraphDatabase, Query, Neo4jError, ServiceUnavailable
        driver_module, Neo4jError, ServiceUnavailable = _load_neo4j_driver()
        GraphDatabase = driver_module.GraphDatabase
        Query = driver_module.Query
        self._database = database
        self._driver = GraphDatabase.driver(uri, auth=(user, password))

    def close(self) -> None:
        self._driver.close()

    def sample_start_nodes(self, dataset: DatasetConfig, sample_size: int, seed: int | None = None) -> list[str]:
        query_text = f"MATCH (n:{dataset.start_label}) WHERE n.qm_id IS NOT NULL RETURN n.qm_id AS id ORDER BY n.qm_id"
        with self._driver.session(database=self._database) as session:
            pool = [str(record["id"]) for record in session.run(query_text)]
        if len(pool) < sample_size:
            raise ValueError(f"Need {sample_size} unique starting nodes, but only {len(pool)} are available")
        import random
        return random.Random(seed).sample(pool, sample_size)

    def configure_compiled_workload(self, dataset, **kwargs):
        self._compiled_dataset = dataset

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
        del dataset, template_name, pattern_name, lia
        started = time.perf_counter_ns()
        status = "ok"
        error_message = ""
        record_count = 0

        try:
            run_target: str | Query = query_text
            if timeout_seconds is not None:
                run_target = Query(query_text, timeout=timeout_seconds)
            with self._driver.session(database=self._database) as session:
                records = list(session.run(run_target, start_id=start_id))
            record_count = len(records)
        except Neo4jError as exc:
            error_message = str(exc)
            status = "timeout" if _is_neo4j_server_timeout(exc) else "error"
        except ServiceUnavailable:
            # Neo4j may have crashed; wait and retry once.
            time.sleep(5)
            try:
                run_target = query_text
                if timeout_seconds is not None:
                    run_target = Query(query_text, timeout=timeout_seconds)
                with self._driver.session(database=self._database) as session:
                    records = list(session.run(run_target, start_id=start_id))
                record_count = len(records)
            except (Neo4jError, ServiceUnavailable) as exc2:
                error_message = str(exc2)
                status = "timeout" if _is_neo4j_server_timeout(exc2) else "error"

        finished = time.perf_counter_ns()
        duration_ms = round((finished - started) / 1_000_000, 3)
        return QueryResult(
            duration_ms=duration_ms,
            record_count=record_count,
            status=status,
            error=error_message,
            timing_scope="client_end_to_end",
            adjacency_build_ms=None,
            query_execution_ms=duration_ms,
            cleanup_duration_ms=None,
            timeout_source="server_error" if status == "timeout" else "none",
        )

    def execute_compiled_query(
        self, query_text, start_id, timeout_seconds, dataset=None,
        template_name="", pattern_name="", **kwargs,
    ) -> QueryResult:
        """Run a prepared Cypher alternative using the existing driver."""
        del dataset, template_name, pattern_name, kwargs
        started = time.perf_counter_ns()
        try:
            target = Query(query_text, timeout=timeout_seconds) if timeout_seconds is not None else query_text
            with self._driver.session(database=self._database) as session:
                count = len(list(session.run(target, start_id=start_id)))
            duration_ms = round((time.perf_counter_ns() - started) / 1_000_000, 3)
            return QueryResult(
                duration_ms, count, "ok", "",
                timing_scope="client_end_to_end",
                adjacency_build_ms=None,
                query_execution_ms=duration_ms,
                cleanup_duration_ms=None,
                timeout_source="none",
            )
        except (Neo4jError, ServiceUnavailable) as exc:
            duration_ms = round((time.perf_counter_ns() - started) / 1_000_000, 3)
            status = "timeout" if _is_neo4j_server_timeout(exc) else "error"
            return QueryResult(
                duration_ms, 0, status, str(exc),
                timing_scope="client_end_to_end",
                adjacency_build_ms=None,
                query_execution_ms=duration_ms,
                cleanup_duration_ms=None,
                timeout_source="server_error" if status == "timeout" else "none",
            )


class GraphliteAdapter(EngineAdapter):
    engine_name = "graphlite"
    memory_scope = "client_process_backend_unavailable"

    def __init__(
        self,
        *_: str,
        user: str = "admin",
        password: str = "admin",
        allow_scaffold: bool = False,
        import_root: str | Path | None = None,
        graphlite_path: str = ":memory:",
        graphlite_image: str = "graphlite-ai-local",
        graphlite_batch_size: int = 5000,
        **__: str,
    ):
        self._allow_scaffold = allow_scaffold
        self._import_root = Path(import_root) if import_root else DEFAULT_IMPORT_ROOT
        self._graphlite_root = Path(graphlite_path) if graphlite_path != ":memory:" else ROOT_DIR / ".graphlite"
        self._graphlite_image = graphlite_image
        self._user = user
        self._password = password
        self._batch_size = min(25, max(1, int(graphlite_batch_size)))
        self._dataset_loaded: set[str] = set()
        self._dataset_db_dirs: dict[str, Path] = {}
        self._dataset_graph_paths: dict[str, str] = {}
        self._dataset_start_ids: dict[str, list[str]] = {}
        self._compiled_graph_paths: dict[str, str] = {}
        self._compiled_assets: dict[str, str] = {}
        self._validated_compiled_assets: dict[str, tuple] = {}

    def _scaffold_duration(self, query_text: str, start_id: str) -> float:
        digest = hashlib.sha256(f"graphlite|{start_id}|{query_text}".encode("utf-8")).digest()
        value = int.from_bytes(digest[:4], byteorder="big")
        # Keep scaffold durations in a stable but non-constant range.
        return round(1.0 + (value % 7000) / 1000.0, 3)

    def sample_start_nodes(self, dataset: DatasetConfig, sample_size: int) -> list[str]:
        if self._allow_scaffold:
            return [f"gl_{dataset.name}_{i}" for i in range(sample_size)]
        self._ensure_dataset_loaded(dataset)
        start_ids = self._dataset_start_ids[dataset.name]
        ranked_ids = sorted(
            start_ids,
            key=lambda value: hashlib.sha256(f"{dataset.name}|{value}".encode("utf-8")).hexdigest(),
        )
        return ranked_ids[:sample_size]

    @staticmethod
    def _canonical_asset_dataset(asset_name: str) -> str:
        base = asset_name.removesuffix("-integer")
        return {"soc-pokec": "pokec", "icij-paradise": "paradise"}.get(base, base)

    def _asset_provenance(self, asset_dir: Path, manifest_path: Path) -> dict[str, object]:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        files = []
        for group in ("nodes", "relationships"):
            for info in manifest.get(group, {}).values():
                filename = info.get("file")
                if filename:
                    path = asset_dir / filename
                    if not path.is_file():
                        raise FileNotFoundError(f"Missing GraphLite asset file: {path}")
                    files.append((filename, hashlib.sha256(path.read_bytes()).hexdigest()))
        file_hashes = dict(sorted(files))
        aggregate = hashlib.sha256(json.dumps(file_hashes, sort_keys=True).encode()).hexdigest()
        return {
            "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
            "csv_file_hashes": file_hashes,
            "csv_files_sha256": aggregate,
        }

    def _compiled_marker_fingerprint(self, dataset: DatasetConfig) -> tuple:
        asset_name = self._compiled_assets.get(dataset.name)
        if not asset_name:
            raise ValueError(f"GraphLite compiled asset is not configured for {dataset.name}")
        marker_path = self._graphlite_root / ".graphlite_loaded"
        data = marker_path.read_bytes()
        stat = marker_path.stat()
        manifest_path = self._import_root / asset_name / "manifest.json"
        manifest_hash = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
        marker = json.loads(data)
        return (asset_name, marker.get("marker_version"), marker.get("manifest_sha256"), marker.get("csv_files_sha256"), marker.get("graph_path"), stat.st_mtime_ns, hashlib.sha256(data).hexdigest(), manifest_hash)

    def _ensure_compiled_validated(self, dataset: DatasetConfig) -> None:
        fingerprint = self._compiled_marker_fingerprint(dataset)
        if self._validated_compiled_assets.get(dataset.name) != fingerprint:
            self._validate_compiled_asset(dataset)

    def _validate_compiled_asset(self, dataset: DatasetConfig) -> dict[str, object]:
        asset_name = self._compiled_assets.get(dataset.name)
        if not asset_name:
            raise ValueError(f"GraphLite compiled asset is not configured for {dataset.name}")
        asset_dir = self._import_root / asset_name
        manifest_path = asset_dir / "manifest.json"
        if not manifest_path.is_file():
            raise FileNotFoundError(f"Missing GraphLite asset manifest: {manifest_path}")
        provenance = self._asset_provenance(asset_dir, manifest_path)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        marker_path = self._graphlite_root / ".graphlite_loaded"
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            raise ValueError(f"Missing or corrupt GraphLite marker: {marker_path}") from exc
        legacy = dataset.name != "ldbc10" and set(marker) == {"dataset"}
        current = legacy and marker.get("dataset") == asset_name
        required = {"dataset", "marker_version", "asset_name", "manifest_sha256", "csv_files_sha256", "graph_path", "edge_policy", "source_node_rows", "duplicate_nodes_skipped", "source_edge_rows", "dangling_edges_skipped", "inserted_nodes", "inserted_edges", "node_label_counts", "edge_type_counts", "property_counts"}
        current = current or (
            set(marker) == required
            and marker.get("dataset") == asset_name
            and marker.get("asset_name") == asset_name
            and marker.get("manifest_sha256") == provenance["manifest_sha256"]
            and marker.get("csv_files_sha256") == provenance["csv_files_sha256"]
            and marker.get("graph_path") == self._dataset_graph_paths[dataset.name]
        )
        if legacy:
            self._validated_compiled_assets[dataset.name] = self._compiled_marker_fingerprint(dataset)
            return marker
        required_properties = {dataset.id_property}
        if dataset.second_property:
            required_properties.add(dataset.second_property)
        property_counts = marker.get("property_counts") if isinstance(marker, dict) else None
        if not isinstance(property_counts, dict) or set(property_counts) != required_properties:
            current = False
        else:
            inserted_nodes = marker.get("inserted_nodes")
            if not isinstance(inserted_nodes, int) or isinstance(inserted_nodes, bool) or inserted_nodes < 0:
                current = False
            else:
                for prop, count in property_counts.items():
                    if not isinstance(count, int) or isinstance(count, bool) or count < 0 or count > inserted_nodes:
                        current = False
                # Source properties may be sparse; counts are validated as
                # nonnegative bounded values and compared to native counts.
        if dataset.name == "ldbc10":
            current = current and marker.get("marker_version") == GRAPH_LOADER_MARKER_VERSION and marker.get("edge_policy") == "skip_missing_endpoint"
        else:
            current = current and marker.get("edge_policy") == "strict"
        if not current:
            raise ValueError(f"GraphLite marker does not match compiled asset {asset_name}")
        if set(marker) != {"dataset"}:
            self._validate_native_marker(dataset, marker)
            self._validated_compiled_assets[dataset.name] = self._compiled_marker_fingerprint(dataset)
        return marker

    def configure_compiled_workload(self, dataset, *, graph_path: str | None = None, **kwargs):
        if not self._graphlite_root.is_dir():
            raise ValueError(f"GraphLite root does not exist: {self._graphlite_root}")
        if not graph_path or not _re.fullmatch(r'/[A-Za-z0-9_/-]+', graph_path):
            raise ValueError("GraphLite graph_path must be an absolute path")
        asset_name = self._graphlite_root.name
        asset_dir = self._import_root / asset_name
        manifest_path = asset_dir / "manifest.json"
        if not manifest_path.is_file():
            raise ValueError(f"GraphLite compiled asset {asset_name!r} has no matching manifest")
        expected_dataset = self._canonical_asset_dataset(asset_name)
        if expected_dataset != dataset.name:
            raise ValueError(f"GraphLite asset {asset_name!r} does not match dataset {dataset.name!r}")
        self._compiled_assets[dataset.name] = asset_name
        self._dataset_db_dirs[dataset.name] = self._graphlite_root
        self._dataset_graph_paths[dataset.name] = graph_path
        self._compiled_graph_paths[dataset.name] = graph_path
        self._compiled_configured = True
        try:
            self._validate_compiled_asset(dataset)
        except ValueError:
            # LDBC10 old/incomplete markers are rebuilt in-place.  Other
            # datasets retain legacy marker compatibility and fail validation.
            marker_path = self._graphlite_root / ".graphlite_loaded"
            marker = None
            try:
                marker = json.loads(marker_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                pass
            if dataset.name != "ldbc10":
                if marker is not None and set(marker) == {"dataset"} and marker.get("dataset") == asset_name:
                    return
                raise ValueError(f"GraphLite marker is missing or mismatched for {asset_name}")
            self._ensure_dataset_loaded(dataset, asset_dir=asset_dir, db_dir=self._graphlite_root, graph_path=graph_path, asset_name=asset_name)

    def sample_compiled_start_nodes(self, dataset, sample_size, seed=None):
        raise ValueError("GraphLite requires explicit --start-ids or --start-ids-file for compiled workloads")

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
        if self._allow_scaffold:
            del timeout_seconds, dataset, template_name, pattern_name, lia
            return QueryResult(
                duration_ms=self._scaffold_duration(query_text, start_id),
                record_count=1,
                status="ok",
                error="",
            )
        del query_text

        try:
            self._ensure_dataset_loaded(dataset)
            db_dir = self._dataset_db_dirs[dataset.name]
            graph_path = self._dataset_graph_paths[dataset.name]
            sequences = _enumerate_pattern_sequences(pattern_name, dataset.a, dataset.b, dataset.c)
            started = time.perf_counter_ns()
            deadline = None if timeout_seconds is None else time.perf_counter() + timeout_seconds

            for sequence_batch in _chunked(sequences, 24):
                remaining = None if deadline is None else max(0.05, deadline - time.perf_counter())
                gql_query = self._build_union_query(dataset, start_id, template_name, sequence_batch, lia=lia)
                output = self._run_gql_script(
                    db_dir,
                    f"SESSION SET GRAPH {graph_path};\n{gql_query};\n",
                    remaining,
                )
                row_count = self._parse_row_count(output)
                if row_count > 0:
                    finished = time.perf_counter_ns()
                    return QueryResult(
                        duration_ms=round((finished - started) / 1_000_000, 3),
                        record_count=row_count,
                        status="ok",
                        error="",
                    )

            finished = time.perf_counter_ns()
            return QueryResult(
                duration_ms=round((finished - started) / 1_000_000, 3),
                record_count=0,
                status="ok",
                error="",
            )
        except subprocess.TimeoutExpired as exc:
            timeout_ms = 0.0 if timeout_seconds is None else round(timeout_seconds * 1000, 3)
            return QueryResult(duration_ms=timeout_ms, record_count=0, status="timeout", error=str(exc))
        except (FileNotFoundError, ValueError, RuntimeError, TypeError, OSError) as exc:
            return QueryResult(duration_ms=0.0, record_count=0, status="error", error=str(exc))

    def execute_compiled_case(
        self, alternatives, start_id, timeout_seconds, dataset=None,
        template_name="", pattern_name="",
    ) -> QueryResult:
        """Submit compiled alternatives as one GQL UNION ALL existence query."""
        del start_id, template_name, pattern_name
        if dataset is None:
            return QueryResult(0.0, 0, "error", "dataset is required for GraphLite")
        if self._allow_scaffold:
            return QueryResult(self._scaffold_duration("\n".join(alternatives), ""), 1, "ok", "")
        self._ensure_compiled_validated(dataset)
        started = time.perf_counter_ns()
        try:
            query_parts = []
            for alternative in alternatives:
                query = str(alternative).strip()
                while query.endswith(";"):
                    query = query[:-1].rstrip()
                if not query or ";" in query:
                    raise ValueError("compiled GQL alternative contains an unsafe semicolon")
                query_parts.append(f"({query})")
            if not query_parts:
                return QueryResult(0.0, 0, "unsupported", "No compiled GQL alternatives")
            union_query = "\nUNION ALL\n".join(query_parts) + "\nLIMIT 1"
            output = self._run_gql_script(
                self._dataset_db_dirs[dataset.name],
                f"SESSION SET GRAPH {self._dataset_graph_paths[dataset.name]};\n{union_query};\n",
                timeout_seconds,
            )
            count = self._parse_row_count(output)
            return QueryResult(round((time.perf_counter_ns() - started) / 1_000_000, 3), count, "ok", "")
        except subprocess.TimeoutExpired as exc:
            return QueryResult(round((time.perf_counter_ns() - started) / 1_000_000, 3), 0, "timeout", str(exc))
        except (FileNotFoundError, ValueError, RuntimeError, TypeError, OSError) as exc:
            return QueryResult(round((time.perf_counter_ns() - started) / 1_000_000, 3), 0, "error", str(exc))

    def execute_compiled_query(
        self, query_text, start_id, timeout_seconds, dataset=None,
        template_name="", pattern_name="", **kwargs,
    ) -> QueryResult:
        """Run one prepared GQL query; no finite expansion is done here."""
        del start_id, template_name, pattern_name, kwargs
        if dataset is None:
            return QueryResult(0.0, 0, "error", "dataset is required for GraphLite")
        if self._allow_scaffold:
            return QueryResult(self._scaffold_duration(query_text, ""), 1, "ok", "")
        self._ensure_compiled_validated(dataset)
        started = time.perf_counter_ns()
        try:
            output = self._run_gql_script(
                self._dataset_db_dirs[dataset.name],
                f"SESSION SET GRAPH {self._dataset_graph_paths[dataset.name]};\n{query_text};\n",
                timeout_seconds,
            )
            count = self._parse_row_count(output)
            return QueryResult(round((time.perf_counter_ns() - started) / 1_000_000, 3), count, "ok", "")
        except subprocess.TimeoutExpired as exc:
            return QueryResult(round((time.perf_counter_ns() - started) / 1_000_000, 3), 0, "timeout", str(exc))
        except (FileNotFoundError, ValueError, RuntimeError, TypeError, OSError) as exc:
            return QueryResult(round((time.perf_counter_ns() - started) / 1_000_000, 3), 0, "error", str(exc))

    def close(self) -> None:
        return None

    def _ensure_dataset_loaded(
        self, dataset: DatasetConfig, *, asset_dir: Path | None = None,
        db_dir: Path | None = None, graph_path: str | None = None,
        asset_name: str | None = None,
    ) -> None:
        # Compiled rebuilds are assembled beside the target and swapped only
        # after the complete loader (including its marker) succeeds.
        if asset_dir is not None and db_dir is not None and db_dir == self._graphlite_root:
            target = self._graphlite_root
            staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.staging-", dir=str(target.parent)))
            lock_path = target.parent / f".{target.name}.rebuild.lock"
            with lock_path.open("a+") as lock_handle:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
                backup = target.parent / f"{target.name}.backup-{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}-{uuid.uuid4().hex[:10]}"
                moved = False
                try:
                    self._load_dataset_into(dataset, asset_dir=asset_dir, db_dir=staging,
                                            graph_path=graph_path, asset_name=asset_name)
                    if target.exists():
                        os.replace(target, backup)
                        moved = True
                    try:
                        os.replace(staging, target)
                    except Exception:
                        if moved and not target.exists() and backup.exists():
                            os.replace(backup, target)
                        raise
                    self._dataset_db_dirs[dataset.name] = target
                finally:
                    fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            return
        self._load_dataset_into(dataset, asset_dir=asset_dir, db_dir=db_dir,
                                graph_path=graph_path, asset_name=asset_name)

    def _load_dataset_into(
        self, dataset: DatasetConfig, *, asset_dir: Path | None = None,
        db_dir: Path | None = None, graph_path: str | None = None,
        asset_name: str | None = None,
    ) -> None:
        if dataset.name in self._dataset_loaded and asset_dir is None:
            return
        dataset_dir = asset_dir or (self._import_root / dataset.name)
        manifest_path = dataset_dir / "manifest.json"
        if not manifest_path.exists():
            raise FileNotFoundError(f"Missing manifest file for dataset '{dataset.name}': {manifest_path}")

        db_dir = db_dir or (self._graphlite_root / dataset.name)
        graph_name = _graphlite_graph_name(dataset.name)
        graph_path = graph_path or f"/benchmark/{graph_name}"
        asset_name = asset_name or dataset.name
        marker_path = db_dir / ".graphlite_loaded"

        self._dataset_db_dirs[dataset.name] = db_dir
        self._dataset_graph_paths[dataset.name] = graph_path

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        asset_provenance = self._asset_provenance(dataset_dir, manifest_path)
        manifest_sha256 = asset_provenance["manifest_sha256"]
        marker = None
        if marker_path.exists():
            try:
                marker = json.loads(marker_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                marker = None
            # Existing markers for unrelated datasets remain compatible.  An
            # LDBC10 marker must carry the edge-policy/count provenance so an
            # old build cannot silently retain dangling edges.
            marker_current = marker is not None and (
                dataset.name != "ldbc10" and asset_dir is None
                or (
                    marker.get("marker_version") == GRAPH_LOADER_MARKER_VERSION
                    and marker.get("asset_name") == asset_name
                    and marker.get("manifest_sha256") == manifest_sha256
                    and marker.get("csv_files_sha256") == asset_provenance["csv_files_sha256"]
                    and marker.get("edge_policy") == ("skip_missing_endpoint" if dataset.name == "ldbc10" else "strict")
                    and marker.get("graph_path") == graph_path
                )
            )
            if marker_current:
                self._dataset_start_ids[dataset.name] = self._collect_start_ids(dataset, dataset_dir, manifest)
                self._dataset_loaded.add(dataset.name)
                return

        db_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(db_dir, 0o777)

        self._run_graphlite_command(
            db_dir,
            [
                "install",
                "--path",
                "/db",
                "--admin-user",
                self._user,
                "--admin-password",
                self._password,
                "--force",
            ],
            None,
        )
        self._run_gql_script(
            db_dir,
            "\n".join(
                [
                    "CREATE SCHEMA IF NOT EXISTS /benchmark;",
                    f"CREATE GRAPH IF NOT EXISTS {graph_path};",
                ]
            )
            + "\n",
            None,
        )

        start_ids: list[str] = []
        loaded_node_ids: set[str] | None = set() if dataset.name == "ldbc10" else None
        inserted_nodes = 0
        source_node_rows = 0
        duplicate_nodes_skipped = 0
        seen_node_ids: set[str] = set()
        node_label_counts: dict[str, int] = {}
        property_counts: dict[str, int] = {}
        submitted_records = 0
        last_heartbeat = time.monotonic()
        transaction_limit = max(1, int(os.environ.get("GRAPHLITE_TRANSACTION_BATCHES", "1000")))
        for node_info in manifest.get("nodes", {}).values():
            file_path = dataset_dir / node_info["file"]
            if not file_path.exists():
                continue
            label = node_info["label"]
            required_properties = {dataset.id_property}
            if dataset.second_property:
                required_properties.add(dataset.second_property)
            properties = [prop for prop in node_info.get("properties", []) if prop["name"] in required_properties]
            with file_path.open("r", encoding="utf-8", newline="") as handle:
                reader = csv.DictReader(handle)
                batch: list[str] = []
                with self._gql_stream(db_dir, f"{file_path.name}:nodes") as send:
                    send(f"SESSION SET GRAPH {graph_path};\n", f"{file_path.name}:nodes:session")
                    tx_batches = 0
                    send("BEGIN;\n", f"{file_path.name}:nodes:begin")
                    for row in reader:
                        qm_id = row.get("qm_id")
                        if not qm_id:
                            continue
                        source_node_rows += 1
                        qm_id = str(qm_id)
                        if qm_id in seen_node_ids:
                            if dataset.name != "ldbc10":
                                raise ValueError(f"duplicate GraphLite node ID: {qm_id}")
                            duplicate_nodes_skipped += 1
                            continue
                        seen_node_ids.add(qm_id)
                        if loaded_node_ids is not None:
                            loaded_node_ids.add(qm_id)
                        if label.lower() == dataset.start_label.lower():
                            start_ids.append(qm_id)
                        property_entries = [f"qm_id: {_gql_string_literal(qm_id)}"]
                        for prop in properties:
                            gql_value = _gql_value(row.get(prop["name"]), prop.get("type"))
                            if gql_value is not None:
                                property_entries.append(f"{_gql_property_name(prop['name'])}: {gql_value}")
                                property_counts[prop["name"]] = property_counts.get(prop["name"], 0) + 1
                        batch.append(f"(:{_gql_identifier(label)} {{{', '.join(property_entries)}}})")
                        node_label_counts[label] = node_label_counts.get(label, 0) + 1
                        if len(batch) >= self._batch_size:
                            batch_start = submitted_records
                            send(self._node_batch_script(graph_path, batch, include_session=False), f"{file_path.name}:nodes:{batch_start}-{batch_start + len(batch) - 1}")
                            inserted_nodes += len(batch); submitted_records += len(batch); tx_batches += 1
                            if tx_batches >= transaction_limit:
                                send("COMMIT;\n", f"{file_path.name}:nodes:commit"); tx_batches = 0
                                send("BEGIN;\n", f"{file_path.name}:nodes:begin")
                            if submitted_records % 50000 == 0 or time.monotonic() - last_heartbeat >= 60:
                                print(f"Graphlite load submitted [{dataset.name}] file={file_path.name} kind=nodes batch={batch_start} records={submitted_records}", flush=True); last_heartbeat = time.monotonic()
                            batch.clear()
                    if batch:
                        batch_start = submitted_records
                        send(self._node_batch_script(graph_path, batch, include_session=False), f"{file_path.name}:nodes:{batch_start}-{batch_start + len(batch) - 1}")
                        inserted_nodes += len(batch); submitted_records += len(batch); tx_batches += 1
                    if tx_batches:
                        send("COMMIT;\n", f"{file_path.name}:nodes:commit")

        inserted_edges = 0
        edge_type_counts: dict[str, int] = {}
        source_edge_rows = 0
        dangling_edges_skipped = 0
        for rel_info in manifest.get("relationships", {}).values():
            file_path = dataset_dir / rel_info["file"]
            if not file_path.exists():
                continue
            rel_type = rel_info["type"]
            with file_path.open("r", encoding="utf-8", newline="") as handle:
                reader = csv.DictReader(handle)
                batch_pairs: list[tuple[str, str]] = []
                with self._gql_stream(db_dir, f"{file_path.name}:edges") as send:
                    send(f"SESSION SET GRAPH {graph_path};\n", f"{file_path.name}:edges:session")
                    tx_batches = 0
                    send("BEGIN;\n", f"{file_path.name}:edges:begin")
                    for row in reader:
                        from_qm, to_qm = row.get("from_qm_id"), row.get("to_qm_id")
                        if not from_qm or not to_qm:
                            continue
                        source_edge_rows += 1
                        from_qm, to_qm = str(from_qm), str(to_qm)
                        if loaded_node_ids is not None and (from_qm not in loaded_node_ids or to_qm not in loaded_node_ids):
                            dangling_edges_skipped += 1
                            continue
                        batch_pairs.append((from_qm, to_qm))
                        edge_type_counts[rel_type] = edge_type_counts.get(rel_type, 0) + 1
                        if len(batch_pairs) >= self._batch_size:
                            batch_start = submitted_records
                            send(self._edge_batch_script(graph_path, rel_type, batch_pairs, include_session=False), f"{file_path.name}:edges:{batch_start}-{batch_start + len(batch_pairs) - 1}")
                            inserted_edges += len(batch_pairs); submitted_records += len(batch_pairs); tx_batches += 1
                            if tx_batches >= transaction_limit:
                                send("COMMIT;\n", f"{file_path.name}:edges:commit"); tx_batches = 0
                                send("BEGIN;\n", f"{file_path.name}:edges:begin")
                            if submitted_records % 50000 == 0 or time.monotonic() - last_heartbeat >= 60:
                                print(f"Graphlite load submitted [{dataset.name}] file={file_path.name} kind=edges batch={batch_start} records={submitted_records}", flush=True); last_heartbeat = time.monotonic()
                            batch_pairs.clear()
                    if batch_pairs:
                        batch_start = submitted_records
                        send(self._edge_batch_script(graph_path, rel_type, batch_pairs, include_session=False), f"{file_path.name}:edges:{batch_start}-{batch_start + len(batch_pairs) - 1}")
                        inserted_edges += len(batch_pairs); submitted_records += len(batch_pairs)

        expected_metrics = {"metric_total_nodes": inserted_nodes, "metric_total_edges": inserted_edges}
        expected_metrics.update({f"metric_label_{i}": count for i, count in enumerate(node_label_counts.values())})
        expected_metrics.update({f"metric_type_{i}": count for i, count in enumerate(edge_type_counts.values())})
        expected_metrics.update({f"metric_property_{i}": count for i, count in enumerate(property_counts.values())})
        metric_script = f"SESSION SET GRAPH {graph_path};\nMATCH (n) RETURN count(n) AS metric_total_nodes;\nMATCH ()-[r]->() RETURN count(r) AS metric_total_edges;\n"
        for i, label in enumerate(node_label_counts):
            metric_script += f"MATCH (n:{_gql_identifier(label)}) RETURN count(n) AS metric_label_{i};\n"
        for i, rel_type in enumerate(edge_type_counts):
            metric_script += f"MATCH ()-[r:{_gql_identifier(rel_type)}]->() RETURN count(r) AS metric_type_{i};\n"
        for i, prop in enumerate(property_counts):
            metric_script += f"MATCH (n) WHERE n.{_gql_property_name(prop)} IS NOT NULL RETURN count(n) AS metric_property_{i};\n"
        observed = self._parse_native_metrics(self._run_gql_script(db_dir, metric_script, None), set(expected_metrics))
        if observed != expected_metrics:
            raise ValueError(f"GraphLite native count mismatch: expected {expected_metrics}, got {observed}")

        marker_data = {
            "dataset": asset_name,
            "asset_name": asset_name,
            "marker_version": GRAPH_LOADER_MARKER_VERSION,
            "manifest_sha256": manifest_sha256,
            "csv_files_sha256": asset_provenance["csv_files_sha256"],
            "edge_policy": "skip_missing_endpoint" if dataset.name == "ldbc10" else "strict",
            "source_node_rows": source_node_rows,
            "duplicate_nodes_skipped": duplicate_nodes_skipped,
            "source_edge_rows": source_edge_rows,
            "dangling_edges_skipped": dangling_edges_skipped,
            "inserted_nodes": inserted_nodes,
            "inserted_edges": inserted_edges,
            "node_label_counts": node_label_counts,
            "edge_type_counts": edge_type_counts,
            "property_counts": property_counts,
            "graph_path": graph_path,
        }
        marker_tmp = marker_path.with_name(marker_path.name + f".tmp-{os.getpid()}-{time.time_ns()}")
        marker_tmp.write_text(json.dumps(marker_data, sort_keys=True), encoding="utf-8")
        os.replace(marker_tmp, marker_path)
        print(
            (
                f"Graphlite load completed [{dataset.name}]: "
                f"nodes={inserted_nodes}, edges={inserted_edges}"
            ),
            flush=True,
        )
        self._dataset_start_ids[dataset.name] = start_ids
        self._dataset_loaded.add(dataset.name)

    def _collect_start_ids(self, dataset: DatasetConfig, dataset_dir: Path, manifest: dict[str, object]) -> list[str]:
        start_ids: list[str] = []
        for node_info in manifest.get("nodes", {}).values():
            label = node_info["label"]
            if label.lower() != dataset.start_label.lower():
                continue
            file_path = dataset_dir / node_info["file"]
            if not file_path.exists():
                continue
            with file_path.open("r", encoding="utf-8", newline="") as handle:
                reader = csv.DictReader(handle)
                for row in reader:
                    qm_id = row.get("qm_id")
                    if qm_id:
                        start_ids.append(str(qm_id))
        return start_ids

    def _run_graphlite_command(
        self,
        db_dir: Path,
        args: list[str],
        timeout_seconds: float | None,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        command = [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{db_dir}:/db",
        ]
        if input_text is not None:
            command.append("-i")
        command.extend([self._graphlite_image, "graphlite", *args])
        try:
            return subprocess.run(
                command,
                input=input_text,
                text=True,
                capture_output=True,
                timeout=timeout_seconds,
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            stderr = exc.stderr.strip()
            stdout = exc.stdout.strip()
            detail = stderr or stdout or str(exc)
            raise RuntimeError(detail) from exc

    @contextmanager
    def _gql_stream(self, db_dir: Path, context: str = ""):
        """Run one GraphLite CLI process while batches are streamed to stdin."""
        command = ["docker", "run", "--rm", "-i", "-v", f"{db_dir.resolve()}:/db", self._graphlite_image,
                   "graphlite", "gql", "--path", "/db", "-u", self._user, "-p", self._password]
        stdout_file = tempfile.TemporaryFile(mode="w+")
        stderr_file = tempfile.TemporaryFile(mode="w+")
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=stdout_file,
                                   stderr=stderr_file, text=True)
        try:
            def send(script: str, diagnostic_context: str = context) -> None:
                if process.poll() is not None:
                    stdout_file.seek(0); stderr_file.seek(0)
                    detail = (stderr_file.read() + "\n" + stdout_file.read())[-4000:]
                    raise RuntimeError(f"GraphLite stream exited before send ({diagnostic_context}): {detail}")
                if process.stdin is None:
                    raise RuntimeError(f"GraphLite stream stdin unavailable ({diagnostic_context})")
                write_error = []
                def write_payload():
                    try:
                        process.stdin.write(script)
                        process.stdin.flush()
                    except (BrokenPipeError, OSError) as exc:
                        write_error.append(exc)
                writer = threading.Thread(target=write_payload, daemon=True)
                writer.start()
                writer.join(float(os.environ.get("GRAPH_LITE_IMPORT_WRITE_TIMEOUT_SECONDS", "600")))
                if writer.is_alive():
                    process.kill()
                    process.wait()
                    if process.stdin is not None:
                        try: process.stdin.close()
                        except OSError: pass
                    writer.join(1.0)
                    raise RuntimeError(f"GraphLite stream write timeout ({diagnostic_context})")
                if write_error:
                    stdout_file.seek(0); stderr_file.seek(0)
                    detail = (stderr_file.read() + "\n" + stdout_file.read())[-4000:]
                    raise RuntimeError(f"GraphLite stream broken pipe ({diagnostic_context}): {detail}") from write_error[0]
                if process.poll() is not None:
                    raise RuntimeError(f"GraphLite stream exited after send ({diagnostic_context})")
            yield send
            if process.stdin is not None:
                process.stdin.close()
            code = process.wait()
            stdout_file.seek(0); stderr_file.seek(0)
            stderr = stderr_file.read()
            stdout = stdout_file.read()
            diagnostics = (stderr + "\n" + stdout).strip()
            if code != 0 or _re.search(r"\b(error|panic|fatal)\b", diagnostics, _re.IGNORECASE):
                detail = diagnostics[-4000:] if diagnostics else f"GraphLite CLI exited with {code}"
                raise RuntimeError(detail)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            stdout_file.close(); stderr_file.close()

    def _validate_native_marker(self, dataset: DatasetConfig, marker: dict) -> None:
        expected = {"metric_total_nodes": marker["inserted_nodes"], "metric_total_edges": marker["inserted_edges"]}
        labels = marker["node_label_counts"]
        types = marker["edge_type_counts"]
        props = marker["property_counts"]
        script = f"SESSION SET GRAPH {self._dataset_graph_paths[dataset.name]};\nMATCH (n) RETURN count(n) AS metric_total_nodes;\nMATCH ()-[r]->() RETURN count(r) AS metric_total_edges;\n"
        for i, label in enumerate(labels):
            expected[f"metric_label_{i}"] = labels[label]
            script += f"MATCH (n:{_gql_identifier(label)}) RETURN count(n) AS metric_label_{i};\n"
        for i, rel_type in enumerate(types):
            expected[f"metric_type_{i}"] = types[rel_type]
            script += f"MATCH ()-[r:{_gql_identifier(rel_type)}]->() RETURN count(r) AS metric_type_{i};\n"
        for i, prop in enumerate(props):
            expected[f"metric_property_{i}"] = props[prop]
            script += f"MATCH (n) WHERE n.{_gql_property_name(prop)} IS NOT NULL RETURN count(n) AS metric_property_{i};\n"
        observed = self._parse_native_metrics(self._run_gql_script(self._dataset_db_dirs[dataset.name], script, None), set(expected))
        if observed != expected:
            raise ValueError(f"GraphLite native marker mismatch: expected {expected}, got {observed}")

    @staticmethod
    def _parse_native_metrics(output: str, expected: set[str]) -> dict[str, int]:
        headers = set(_re.findall(r"│\s*(metric_[A-Za-z0-9_]+)\s*│", output))
        unknown = headers - expected
        missing = expected - headers
        if unknown or missing:
            raise ValueError(f"GraphLite native metrics missing/unknown: missing={sorted(missing)}, unknown={sorted(unknown)}")
        observed = {}
        for metric in expected:
            match = _re.search(rf"│\s*{_re.escape(metric)}\s*│.*?\n[^\n]*\n│\s*(\d+)\s*│", output)
            if not match:
                raise ValueError(f"GraphLite native metric has no unique value: {metric}")
            value = int(match.group(1))
            if value < 0:
                raise ValueError(f"GraphLite native metric is negative: {metric}")
            observed[metric] = value
        return observed

    def _run_gql_script(self, db_dir: Path, script: str, timeout_seconds: float | None) -> str:
        result = self._run_graphlite_command(
            db_dir,
            ["gql", "--path", "/db", "-u", self._user, "-p", self._password],
            timeout_seconds,
            input_text=script,
        )
        output = result.stdout
        diagnostics = (result.stderr or "") + "\n" + output
        if _re.search(r"(?:parse error|lexererror|\bfatal\b|\berror\s*:)", diagnostics, _re.IGNORECASE):
            raise RuntimeError(diagnostics[-4000:].strip())
        return output

    def _node_batch_script(self, graph_path: str, batch: list[str], include_session: bool = True) -> str:
        prefix = f"SESSION SET GRAPH {graph_path};\n" if include_session else ""
        return prefix + "INSERT\n  " + ",\n  ".join(batch) + ";\n"

    def _edge_batch_script(self, graph_path: str, rel_type: str, batch_pairs: list[tuple[str, str]], include_session: bool = True) -> str:
        match_terms, insert_terms = [], []
        for index, (from_qm, to_qm) in enumerate(batch_pairs):
            src, dst = f"s{index}", f"t{index}"
            match_terms.extend([f"({src} {{qm_id: {_gql_string_literal(from_qm)}}})", f"({dst} {{qm_id: {_gql_string_literal(to_qm)}}})"])
            insert_terms.append(f"({src})-[:{_gql_identifier(rel_type)}]->({dst})")
        prefix = f"SESSION SET GRAPH {graph_path};\n" if include_session else ""
        return prefix + f"MATCH {', '.join(match_terms)}\nINSERT {', '.join(insert_terms)};\n"

    def _insert_node_batch(self, db_dir: Path, graph_path: str, batch: list[str]) -> None:
        script = self._node_batch_script(graph_path, batch)
        self._run_gql_script(db_dir, script, None)

    def _insert_edge_batch(
        self,
        db_dir: Path,
        graph_path: str,
        rel_type: str,
        batch_pairs: list[tuple[str, str]],
    ) -> None:
        # Callers filter LDBC10 missing endpoints before batching, so a single
        # combined MATCH is safe and keeps GQL scalable for large CSV files.
        match_terms: list[str] = []
        insert_terms: list[str] = []
        for index, (from_qm, to_qm) in enumerate(batch_pairs):
            src_var = f"s{index}"
            dst_var = f"t{index}"
            match_terms.append(f"({src_var} {{qm_id: {_gql_string_literal(from_qm)}}})")
            match_terms.append(f"({dst_var} {{qm_id: {_gql_string_literal(to_qm)}}})")
            insert_terms.append(f"({src_var})-[:{_gql_identifier(rel_type)}]->({dst_var})")
        script = (
            f"SESSION SET GRAPH {graph_path};\n"
            f"MATCH {', '.join(match_terms)}\n"
            f"INSERT {', '.join(insert_terms)};\n"
        )
        self._run_gql_script(db_dir, script, None)

    def _build_union_query(
        self,
        dataset: DatasetConfig,
        start_id: str,
        template_name: str,
        sequences: list[list[str]],
        lia: bool = False,
    ) -> str:
        parts = [
            self._build_exact_sequence_query(dataset, start_id, template_name, sequence, lia=lia)
            for sequence in sequences
        ]
        return "\nUNION ALL\n".join(f"({part})" for part in parts) + "\nLIMIT 1"

    def _build_exact_sequence_query(
        self,
        dataset: DatasetConfig,
        start_id: str,
        template_name: str,
        sequence: list[str],
        lia: bool = False,
    ) -> str:
        if not sequence:
            return self._build_zero_hop_query(dataset, start_id, template_name, lia=lia)

        node_vars = ["s"] + [f"n{index}" for index in range(1, len(sequence))] + ["e"]
        pattern = f"(s:{_gql_identifier(dataset.start_label)} {{qm_id: {_gql_string_literal(start_id)}}})"
        for index, rel_type in enumerate(sequence, start=1):
            next_var = node_vars[index]
            next_label = dataset.end_label if index == len(sequence) else None
            if next_label is None:
                target = f"({next_var})"
            else:
                target = f"({next_var}:{_gql_identifier(next_label)})"
            pattern += f"-[:{_gql_identifier(rel_type)}]->{target}"

        where_clauses = [
            f"{left} <> {right}"
            for left, right in itertools.combinations(node_vars, 2)
        ]
        where_clauses.extend(
            self._template_where_clauses(template_name, node_vars, dataset.id_property, dataset.threshold, lia=lia)
        )
        where_sql = "\nWHERE " + "\n  AND ".join(where_clauses) if where_clauses else ""
        return f"MATCH {pattern}{where_sql}\nRETURN 1 AS hit\nLIMIT 1"

    def _build_zero_hop_query(self, dataset: DatasetConfig, start_id: str, template_name: str, lia: bool = False) -> str:
        start_label = _gql_identifier(dataset.start_label)
        end_label = _gql_identifier(dataset.end_label)
        pattern = f"(s:{start_label} {{qm_id: {_gql_string_literal(start_id)}}})"
        if dataset.end_label != dataset.start_label:
            pattern = f"(s:{start_label}:{end_label} {{qm_id: {_gql_string_literal(start_id)}}})"

        where_clauses = self._template_where_clauses(
            template_name,
            ["s"],
            dataset.id_property,
            dataset.threshold,
            lia=lia,
        )
        where_sql = "\nWHERE " + "\n  AND ".join(where_clauses) if where_clauses else ""
        return f"MATCH {pattern}{where_sql}\nRETURN 1 AS hit\nLIMIT 1"

    def _template_where_clauses(
        self,
        template_name: str,
        node_vars: list[str],
        property_name: str,
        threshold: float,
        lia: bool = False,
    ) -> list[str]:
        LIA_SCALE = 10
        refs = [f"{var}.{_gql_property_name(property_name)}" for var in node_vars]
        non_null = [f"{ref} IS NOT NULL" for ref in refs]
        start_ref = refs[0]


        if template_name == "regular1":
            return ["(" + " OR ".join(non_null) + ")"]
        if template_name == "regular2":
            conditions = list(non_null)
            t = threshold * LIA_SCALE if lia else threshold
            conditions.extend(
                f"abs({left} - {right}) <= {t}"
                for left, right in itertools.combinations(refs, 2)
            )
            return conditions
        if template_name == "regular3":
            if lia:
                lia_threshold = threshold * LIA_SCALE
                return list(non_null) + [
                    f"{LIA_SCALE} * {ref} >= 5 * {start_ref}" for ref in refs[1:]
                ] + [
                    f"{LIA_SCALE} * abs({start_ref} - {ref}) <= {lia_threshold}" for ref in refs[1:]
                ]
            return list(non_null) + [
                f"{ref} >= 0.5 * {start_ref}" for ref in refs[1:]
            ] + [
                f"abs({start_ref} - {ref}) <= {threshold}" for ref in refs[1:]
            ]
        if template_name == "regular4":
            avg_expr = "(" + " + ".join(refs) + f") / {len(refs)}"
            t = threshold * LIA_SCALE if lia else threshold
            return list(non_null) + [
                f"abs({ref} - ({avg_expr})) <= {t}" for ref in refs
            ]
        if template_name == "regular5":
            t = threshold * LIA_SCALE if lia else threshold
            return list(non_null) + [
                f"abs({start_ref} - {ref}) + abs({start_ref} - {ref}) <= {t}"
                for ref in refs[1:]
            ]
        if template_name == "condition_diff_from_first":
            if len(refs) <= 1:
                return ["FALSE"]
            return list(non_null) + [f"{ref} <> {start_ref}" for ref in refs[1:]]
        if template_name == "condition_increasing":
            if len(refs) <= 1:
                return ["FALSE"]
            return list(non_null) + [f"{refs[i]} > {refs[i - 1]}" for i in range(1, len(refs))]
        if template_name == "condition_sum_below_threshold":
            t = threshold * LIA_SCALE if lia else threshold
            return list(non_null) + [f"({' + '.join(refs)}) <= {t}"]
        if template_name == "condition_parity_constant":
            targets = refs[1:]
            if len(targets) < 2:
                return ["FALSE"]
            odd_targets = targets[0::2]
            even_targets = targets[1::2]
            conditions = [f"{ref} IS NOT NULL" for ref in targets]
            conditions.extend(f"{ref} = {odd_targets[0]}" for ref in odd_targets[1:])
            conditions.extend(f"{ref} = {even_targets[0]}" for ref in even_targets[1:])
            conditions.append(f"{odd_targets[0]} <> {even_targets[0]}")
            return conditions
        if template_name == "condition_cycle_preserve_amount":
            if len(refs) <= 1:
                return ["FALSE"]
            return [
                f"{node_vars[-1]} = {node_vars[0]}",
                f"{refs[0]} IS NOT NULL",
                f"{refs[-1]} IS NOT NULL",
                f"{refs[-1]} = {refs[0]}",
            ]
        return []

    def _parse_row_count(self, output: str) -> int:
        matches = _re.findall(r"Rows returned:\s*(\d+)", output)
        if not matches:
            if "No results found" in output or "Session graph set to:" in output:
                return 0
            raise RuntimeError(f"Unable to parse GraphLite output:\n{output.strip()}")
        return int(matches[-1])


class DuckPgqAdapter(EngineAdapter):
    engine_name = "duckpgq"
    memory_scope = "embedded_engine_process"

    def __init__(
        self,
        *_: str,
        allow_scaffold: bool = False,
        import_root: str | Path | None = None,
        duckdb_path: str = ":memory:",
        **__: str,
    ):
        self._allow_scaffold = allow_scaffold
        self._import_root = Path(import_root) if import_root else DEFAULT_IMPORT_ROOT
        self._dataset_tables: dict[str, tuple[str, str]] = {}
        self._dataset_numeric_cols: dict[str, set[str]] = {}
        self._active_dataset: str | None = None
        self._compiled_metadata = None
        self._compiled_mode = False
        self._duckdb_path = str(duckdb_path)
        self._extension_directory: str | None = None
        self._property_graph_ddl: str | None = None
        self._worker: _DuckPgqPersistentWorker | None = None
        self._query_memory_limit_bytes = int(
            os.environ.get("DUCKPGQ_QUERY_MEMORY_LIMIT_BYTES", str(12 * 1024**3))
        )

        try:
            import duckdb  # type: ignore
        except ModuleNotFoundError as exc:
            if not self._allow_scaffold:
                raise NotImplementedError(
                    "DuckPGQ requires the duckdb Python package. Install with: pip install duckdb"
                ) from exc
            self._duckdb = None
            self._conn = None
            return

        self._duckdb = duckdb
        self._conn = duckdb.connect(duckdb_path, config=_duckdb_temp_config())

    def configure_compiled_workload(self, dataset, *, metadata=None, extension_directory=None, property_graph_ddl=None, **kwargs):
        self._compiled_mode = True
        if metadata is None and self._conn is not None:
            try:
                metadata = dict(self._conn.execute('SELECT key, value FROM cpq_metadata').fetchall())
            except Exception:
                metadata = None
        self._compiled_metadata = metadata or {}
        if self._conn is None:
            raise ValueError("DuckDB connection is not initialized")
        tables = {row[0] for row in self._conn.execute("SHOW TABLES").fetchall()}
        if not {"cpq_nodes", "cpq_edges"} <= tables:
            raise ValueError("Missing normalized cpq_nodes/cpq_edges tables")
        if extension_directory:
            self._extension_directory = str(Path(extension_directory).resolve())
            self._conn.execute("SET extension_directory='" + self._extension_directory.replace("'", "''") + "'")
        if property_graph_ddl:
            self._property_graph_ddl = property_graph_ddl
            version = tuple(int(part) for part in self._duckdb.__version__.split('.')[:2])
            if version >= (1, 5):
                raise ValueError('This DuckPGQ workload requires DuckDB 1.4.4; DuckDB 1.5.x may crash while loading duckpgq')
            self._conn.execute('LOAD duckpgq')
            try:
                self._conn.execute(property_graph_ddl)
            except Exception as exc:
                if "already exists" not in str(exc).lower():
                    raise
                description = self._conn.execute('DESCRIBE PROPERTY GRAPH cpq_graph').fetchall()
                expected = {
                    'cpq_nodes': ('cpq_graph', 'cpq_nodes', 'cpq_nodes', True,
                                  None, None, None, None, None, None),
                    'cpq_edges': ('cpq_graph', 'cpq_edges', 'cpq_edges', False,
                                  'cpq_nodes', ['id'], ['src'], 'cpq_nodes', ['id'], ['dst']),
                }
                valid = len(description) == 2 and all(
                    row[1] in expected and tuple(row[:10]) == expected[row[1]]
                    and row[10] is None and row[11] is None
                    and row[12] in (None, '') and row[13] in (None, '', 'main')
                    for row in description
                )
                if not valid:
                    raise ValueError('Existing cpq_graph has an incompatible schema; refusing to replace it') from exc

    def _scaffold_duration(self, query_text: str, start_id: str) -> float:
        digest = hashlib.sha256(f"duckpgq|{start_id}|{query_text}".encode("utf-8")).digest()
        value = int.from_bytes(digest[:4], byteorder="big")
        return round(1.5 + (value % 10000) / 900.0, 3)

    def sample_start_nodes(self, dataset: DatasetConfig, sample_size: int, seed: int | None = None) -> list[str]:
        if self._allow_scaffold:
            return [f"dp_{dataset.name}_{i}" for i in range(sample_size)]
        if self._conn is None:
            raise NotImplementedError("DuckPGQ connection is not initialized")

        if self._compiled_mode:
            rows = self._conn.execute(
                "SELECT qm_id FROM cpq_nodes WHERE strpos(labels, ?) > 0 ORDER BY qm_id",
                ["|" + dataset.start_label + "|"]
            ).fetchall()
            pool = [str(row[0]) for row in rows]
            if len(pool) < sample_size:
                raise ValueError(f"Need {sample_size} unique starting nodes, but only {len(pool)} are available")
            import random
            return random.Random(seed).sample(pool, sample_size)
        self._ensure_dataset_loaded(dataset)
        self._active_dataset = dataset.name
        nodes_table, _ = self._dataset_tables[dataset.name]
        query = (
            f"SELECT qm_id FROM {nodes_table} "
            "WHERE lower(label) = lower(?) ORDER BY random() LIMIT ?"
        )
        rows = self._conn.execute(query, [dataset.start_label, sample_size]).fetchall()
        return [str(row[0]) for row in rows]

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
        del query_text
        if self._allow_scaffold:
            return QueryResult(
                duration_ms=self._scaffold_duration(template_name + ":" + pattern_name, start_id),
                record_count=1,
                status="ok",
                error="",
            )

        if self._conn is None:
            return QueryResult(duration_ms=0.0, record_count=0, status="error", error="DuckDB connection is not initialized")

        try:
            self._ensure_dataset_loaded(dataset)
            self._active_dataset = dataset.name
            nodes_table, edges_table = self._dataset_tables[dataset.name]
            prop1_col = _quote_ident(dataset.id_property)
            prop2_col = _quote_ident(dataset.id_property)
            max_depth = _max_depth_for_pattern(pattern_name)
            path_regex = _rpq_to_path_types_regex(pattern_name, dataset.a, dataset.b, dataset.c)
            LIA_S = 10
            lia_threshold = dataset.threshold * LIA_S if lia else dataset.threshold
            end_prop_expr = f"n_end.{prop1_col}"
            template_filter_sql, template_extra_params = _template_sql_where(
                template_name, lia_threshold, "duckdb", end_prop_expr
            )

            start_row = self._conn.execute(
                f"SELECT {prop1_col} AS p1, {prop2_col} AS p2 FROM {nodes_table} WHERE qm_id = ? LIMIT 1",
                [start_id],
            ).fetchone()
            if start_row is None:
                return QueryResult(duration_ms=0.0, record_count=0, status="error", error=f"start_id not found: {start_id}")

            start_p1 = start_row[0]
            start_p2 = start_row[1]
            start_count = 1 if start_p1 is not None else 0
            start_sum = float(start_p1) if start_p1 is not None else 0.0
            start_min = float(start_p1) if start_p1 is not None else None
            start_max = float(start_p1) if start_p1 is not None else None

            if lia:
                half_col_expr = f"{LIA_S} * n.{prop1_col} >= 5 * ?::DOUBLE"
                threshold_col_expr = f"{LIA_S} * abs(?::DOUBLE - n.{prop2_col}) <= ?::DOUBLE"
            else:
                half_col_expr = f"n.{prop1_col} >= 0.5 * ?::DOUBLE"
                threshold_col_expr = f"abs(?::DOUBLE - n.{prop2_col}) <= ?::DOUBLE"

            sql = f"""
WITH RECURSIVE walk AS (
    SELECT
        ?::VARCHAR AS node_id,
        0::INTEGER AS depth,
        ''::VARCHAR AS path_types,
        ?::DOUBLE AS start_v,
        ?::DOUBLE AS prev_v,
        ?::DOUBLE AS max_v,
        ?::DOUBLE AS min_v,
        ?::DOUBLE AS sum_v,
        ?::INTEGER AS count_v,
        TRUE AS all_diff_start,
        TRUE AS strict_inc,
        NULL::DOUBLE AS odd_value,
        FALSE AS odd_set,
        NULL::DOUBLE AS even_value,
        FALSE AS even_set,
        TRUE AS parity_ok,
        TRUE AS ok3,
        TRUE AS ok5
    UNION ALL
    SELECT
        e.to_id,
        w.depth + 1,
        CASE WHEN w.path_types = '' THEN e.rel_type ELSE w.path_types || ',' || e.rel_type END,
        w.start_v,
        CASE WHEN n.{prop1_col} IS NULL THEN w.prev_v ELSE n.{prop1_col} END,
        CASE
            WHEN n.{prop1_col} IS NULL THEN w.max_v
            WHEN w.max_v IS NULL THEN n.{prop1_col}
            ELSE GREATEST(w.max_v, n.{prop1_col})
        END,
        CASE
            WHEN n.{prop1_col} IS NULL THEN w.min_v
            WHEN w.min_v IS NULL THEN n.{prop1_col}
            ELSE LEAST(w.min_v, n.{prop1_col})
        END,
        w.sum_v + COALESCE(n.{prop1_col}, 0.0),
        w.count_v + CASE WHEN n.{prop1_col} IS NULL THEN 0 ELSE 1 END,
        w.all_diff_start
            AND n.{prop1_col} IS NOT NULL
            AND w.start_v IS NOT NULL
            AND n.{prop1_col} <> w.start_v,
        w.strict_inc
            AND n.{prop1_col} IS NOT NULL
            AND w.prev_v IS NOT NULL
            AND n.{prop1_col} > w.prev_v,
        CASE
            WHEN ((w.depth + 1) % 2) = 1 AND n.{prop1_col} IS NOT NULL AND NOT w.odd_set THEN n.{prop1_col}
            ELSE w.odd_value
        END,
        CASE
            WHEN ((w.depth + 1) % 2) = 1 THEN (w.odd_set OR n.{prop1_col} IS NOT NULL)
            ELSE w.odd_set
        END,
        CASE
            WHEN ((w.depth + 1) % 2) = 0 AND n.{prop1_col} IS NOT NULL AND NOT w.even_set THEN n.{prop1_col}
            ELSE w.even_value
        END,
        CASE
            WHEN ((w.depth + 1) % 2) = 0 THEN (w.even_set OR n.{prop1_col} IS NOT NULL)
            ELSE w.even_set
        END,
        w.parity_ok
            AND n.{prop1_col} IS NOT NULL
            AND CASE
                WHEN ((w.depth + 1) % 2) = 1 THEN
                    (NOT w.odd_set OR n.{prop1_col} = w.odd_value)
                    AND (NOT w.even_set OR n.{prop1_col} <> w.even_value)
                ELSE
                    (NOT w.even_set OR n.{prop1_col} = w.even_value)
                    AND (NOT w.odd_set OR n.{prop1_col} <> w.odd_value)
            END,
        w.ok3 AND (
            n.{prop1_col} IS NOT NULL
            AND n.{prop2_col} IS NOT NULL
            AND (?::DOUBLE IS NOT NULL)
            AND (?::DOUBLE IS NOT NULL)
            AND {half_col_expr}
            AND {threshold_col_expr}
        ),
        w.ok5 AND (
            n.{prop1_col} IS NOT NULL
            AND n.{prop2_col} IS NOT NULL
            AND (?::DOUBLE IS NOT NULL)
            AND (?::DOUBLE IS NOT NULL)
            AND abs(?::DOUBLE - n.{prop1_col}) + abs(?::DOUBLE - n.{prop2_col}) <= ?::DOUBLE
        )
    FROM walk w
    JOIN {edges_table} e ON e.from_id = w.node_id
    JOIN {nodes_table} n ON n.qm_id = e.to_id
    WHERE w.depth < ?::INTEGER
      AND e.rel_type IN (?, ?, ?)
)
SELECT 1
FROM walk w
JOIN {nodes_table} n_end ON n_end.qm_id = w.node_id
WHERE w.depth > 0 AND lower(n_end.label) = lower(?)
  AND regexp_matches(w.path_types, ?)
  AND {template_filter_sql}
LIMIT 1
"""

            params = [
                start_id,
                start_p1,
                start_p1,
                start_max,
                start_min,
                start_sum,
                start_count,
                start_p1,
                start_p2,
                start_p1,
                start_p2,
                lia_threshold,
                start_p1,
                start_p2,
                start_p1,
                start_p2,
                lia_threshold,
                max_depth,
                dataset.a,
                dataset.b,
                dataset.c,
                dataset.end_label,
                path_regex,
                *([start_id] if template_name == "condition_cycle_preserve_amount" else []),
                *template_extra_params,
            ]

            started = time.perf_counter_ns()
            rows = _execute_with_duckdb_timeout(self._conn, sql, params, timeout_seconds)
            match_count = len(rows)
            finished = time.perf_counter_ns()
            return QueryResult(
                duration_ms=round((finished - started) / 1_000_000, 3),
                record_count=match_count,
                status="ok",
                error="",
            )
        except TimeoutError as exc:
            timeout_ms = 0.0 if timeout_seconds is None else round(timeout_seconds * 1000, 3)
            return QueryResult(duration_ms=timeout_ms, record_count=0, status="timeout", error=str(exc))
        except (
            FileNotFoundError,
            ValueError,
            RuntimeError,
            TypeError,
            getattr(self._duckdb, "Error", RuntimeError),
        ) as exc:
            return QueryResult(duration_ms=0.0, record_count=0, status="error", error=str(exc))

    def execute_compiled_query(
        self, query_text, start_id, timeout_seconds, dataset=None,
        template_name="", pattern_name="", **kwargs,
    ) -> QueryResult:
        """Execute a prepared SQL/SQL-PGQ alternative on the live connection."""
        del start_id, dataset, template_name, pattern_name, kwargs
        if self._allow_scaffold:
            dur = self._scaffold_duration(query_text, "")
            return QueryResult(
                dur, 1, "ok", "",
                timing_scope="client_end_to_end",
                adjacency_build_ms=None,
                query_execution_ms=dur,
                cleanup_duration_ms=None,
                timeout_source="none",
            )
        if (
            self._compiled_mode
            and self._duckdb_path != ":memory:"
            and self._extension_directory is not None
        ):
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            worker = getattr(self, "_worker", None)
            if worker is None:
                worker = _DuckPgqPersistentWorker(
                    self._duckdb_path,
                    self._extension_directory,
                    self._query_memory_limit_bytes,
                    property_graph_ddl=getattr(self, "_property_graph_ddl", None),
                )
                self._worker = worker
            setup_sql, query_sql = split_sqlpgq_adjacency_statement(query_text)
            return worker.execute_split(setup_sql, query_sql, timeout_seconds)
        if self._conn is None:
            return QueryResult(
                0.0, 0, "error", "DuckDB connection is not initialized",
                timing_scope="client_end_to_end",
                adjacency_build_ms=None,
                query_execution_ms=0.0,
                cleanup_duration_ms=None,
                timeout_source="none",
            )

        setup_sql, query_sql = split_sqlpgq_adjacency_statement(query_text)
        duckdb_mod = getattr(self, "_duckdb", None)
        adjacency_build_ms: float | None = None
        if setup_sql is not None:
            t0 = time.perf_counter_ns()
            status1, _rows1, error1, timeout_source1, _interrupted1 = _execute_duckdb_with_interrupt(
                self._conn, duckdb_mod, setup_sql, timeout_seconds, fetch=False,
            )
            adjacency_build_ms = round((time.perf_counter_ns() - t0) / 1_000_000, 3)
            if status1 != "ok":
                return QueryResult(
                    adjacency_build_ms,
                    0,
                    status1,
                    error1,
                    timing_scope="client_end_to_end",
                    adjacency_build_ms=adjacency_build_ms,
                    query_execution_ms=0.0,
                    cleanup_duration_ms=0.0,
                    timeout_source=timeout_source1,
                )

        t1 = time.perf_counter_ns()
        status2, rows2, error2, timeout_source2, _interrupted2 = _execute_duckdb_with_interrupt(
            self._conn, duckdb_mod, query_sql, timeout_seconds, fetch=True,
        )
        query_execution_ms = round((time.perf_counter_ns() - t1) / 1_000_000, 3)

        cleanup_duration_ms: float | None = None
        if setup_sql is not None:
            t2 = time.perf_counter_ns()
            try:
                self._conn.execute("DROP TABLE IF EXISTS temp.main.cpq_millennium_adjacency")
            except Exception:
                pass
            cleanup_duration_ms = round((time.perf_counter_ns() - t2) / 1_000_000, 3)

        if status2 != "ok":
            return QueryResult(
                round((adjacency_build_ms or 0.0) + query_execution_ms, 3),
                0,
                status2,
                error2,
                timing_scope="client_end_to_end",
                adjacency_build_ms=adjacency_build_ms,
                query_execution_ms=query_execution_ms,
                cleanup_duration_ms=cleanup_duration_ms,
                timeout_source=timeout_source2,
            )

        return QueryResult(
            round((adjacency_build_ms or 0.0) + query_execution_ms, 3),
            len(rows2),
            "ok",
            "",
            timing_scope="client_end_to_end",
            adjacency_build_ms=adjacency_build_ms,
            query_execution_ms=query_execution_ms,
            cleanup_duration_ms=cleanup_duration_ms,
            timeout_source="none",
        )

    def close(self) -> None:
        worker = getattr(self, "_worker", None)
        if worker is not None:
            worker.close()
            self._worker = None
        if getattr(self, "_conn", None) is not None:
            self._conn.close()
            self._conn = None

    def _ensure_dataset_loaded(self, dataset: DatasetConfig) -> None:
        if dataset.name in self._dataset_tables:
            return
        if self._conn is None:
            raise NotImplementedError("DuckDB connection is not initialized")

        dataset_dir = self._import_root / dataset.name
        manifest_path = dataset_dir / "manifest.json"
        if not manifest_path.exists():
            raise FileNotFoundError(f"Missing manifest file for dataset '{dataset.name}': {manifest_path}")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        nodes_table = _safe_table_name("dp_nodes", dataset.name)
        edges_table = _safe_table_name("dp_edges", dataset.name)

        numeric_cols: set[str] = set()
        for node_info in manifest.get("nodes", {}).values():
            for prop in node_info.get("properties", []):
                if prop.get("type") in {"integer", "float"}:
                    numeric_cols.add(prop["name"])
        numeric_cols.add(dataset.id_property)
        numeric_cols = {col for col in numeric_cols if col}
        self._dataset_numeric_cols[dataset.name] = numeric_cols

        cols_sql = ", ".join(f"{_quote_ident(col)} DOUBLE" for col in sorted(numeric_cols))
        if cols_sql:
            self._conn.execute(f"CREATE TABLE {nodes_table}(qm_id VARCHAR, label VARCHAR, {cols_sql})")
        else:
            self._conn.execute(f"CREATE TABLE {nodes_table}(qm_id VARCHAR, label VARCHAR)")
        self._conn.execute(f"CREATE TABLE {edges_table}(from_id VARCHAR, to_id VARCHAR, rel_type VARCHAR)")

        for node_info in manifest.get("nodes", {}).values():
            file_path = dataset_dir / node_info["file"]
            label = node_info["label"]
            if not file_path.exists():
                continue

            insert_cols = ["qm_id", "label", *sorted(numeric_cols)]
            select_cols = ["qm_id", f"'{label}'"]
            available_props = {prop["name"] for prop in node_info.get("properties", [])}
            for col in sorted(numeric_cols):
                quoted = _quote_ident(col)
                if col in available_props:
                    select_cols.append(f"TRY_CAST({quoted} AS DOUBLE)")
                else:
                    select_cols.append("NULL")

            insert_sql = ", ".join(_quote_ident(col) for col in insert_cols)
            select_sql = ", ".join(select_cols)
            csv_path = str(file_path).replace("'", "''")
            sql = (
                f"INSERT INTO {nodes_table} ({insert_sql}) "
                f"SELECT {select_sql} FROM read_csv_auto('{csv_path}', header=true, all_varchar=true, parallel=false, ignore_errors=true)"
            )
            self._conn.execute(sql)

        for rel_info in manifest.get("relationships", {}).values():
            file_path = dataset_dir / rel_info["file"]
            rel_type = rel_info["type"]
            if not file_path.exists():
                continue
            csv_path = str(file_path).replace("'", "''")
            sql = (
                f"INSERT INTO {edges_table} (from_id, to_id, rel_type) "
                f"SELECT from_qm_id, to_qm_id, '{rel_type}' "
                f"FROM read_csv_auto('{csv_path}', header=true, all_varchar=true, parallel=false, ignore_errors=true)"
            )
            self._conn.execute(sql)

        self._conn.execute(f"CREATE INDEX idx_{nodes_table}_id ON {nodes_table}(qm_id)")
        self._conn.execute(f"CREATE INDEX idx_{nodes_table}_label ON {nodes_table}(label)")
        self._conn.execute(f"CREATE INDEX idx_{edges_table}_from ON {edges_table}(from_id)")
        self._conn.execute(f"CREATE INDEX idx_{edges_table}_rel ON {edges_table}(rel_type)")

        self._dataset_tables[dataset.name] = (nodes_table, edges_table)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--duckpgq-query-worker":
        _duckpgq_query_worker(sys.argv[2], sys.argv[3])
    elif len(sys.argv) in (4, 5) and sys.argv[1] == "--duckpgq-persistent-worker":
        _duckpgq_persistent_worker(
            sys.argv[2],
            sys.argv[3],
            sys.argv[4] if len(sys.argv) == 5 else None,
        )
    else:
        raise SystemExit("engine_adapters.py is an internal module")
