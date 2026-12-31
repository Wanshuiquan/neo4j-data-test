"""Read-only MillenniumDB bounded-WALK MQL generator and HTTP server client."""
from __future__ import annotations

import hashlib
import http.client
import os
import re
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import (
    DEFAULT_MILLENNIUM_ROOT,
    ensure_scratch_env,
    load_query_suite,
    normalize_shape,
    start_id_number,
)

_MDB_TIMEOUT_RE = re.compile(
    r"Worker\s+\d+\s+timed out after\s+([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*ms"
)
_MDB_RESULTS_RE = re.compile(r"Worker\s+\d+\s+results:\s*(\d+)")
_MDB_PARSER_RE = re.compile(
    r"^\s*Parser\s*:\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*ms",
    re.MULTILINE,
)
_MDB_OPTIMIZER_RE = re.compile(
    r"^\s*Optimizer\s*:\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*ms",
    re.MULTILINE,
)
_MDB_EXECUTION_RE = re.compile(
    r"^\s*Execution\s*:\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*ms",
    re.MULTILINE,
)
_MDB_NEXT_RE = re.compile(r"\bnext\s*[:：]\s*(\d+)")
_MDB_IDX_RE = re.compile(r"\bidx_searches\s*[:：]\s*(\d+)")
_MDB_DEPTH_RE = re.compile(r"\bexploration_depth\s*[:：]\s*(\d+)")
_MDB_SERVER_ERROR_RE = re.compile(
    r"(Worker\s+\d+:\s*[^\r\n]+|Parsing Exception[^\r\n]*|Unexpected\([^\r\n]*)"
)
_MDB_UNKNOWN_RE = re.compile(r"\bunknown\b", re.IGNORECASE)


def find_free_port(preferred: int = 18088) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if s.connect_ex(("127.0.0.1", preferred)) != 0:
            try:
                s.bind(("127.0.0.1", preferred))
                return preferred
            except OSError:
                pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def build_bounded_mdb_mql(
    spec: Any,
    *,
    shape: str,
    hop_bound: int,
    start_id: str,
    constraint: str = "D1",
    profile: str = "simple",
    mode: str = "MID",
) -> str:
    """Build bounded-WALK MQL preserving exact REMP guards and RETURN 1 LIMIT 1."""
    qs = load_query_suite()
    norm_shape = normalize_shape(shape)
    formulas = qs._constraint_formulas(
        spec,
        constraint,
        scale=1,
        query_profile=profile,
    )
    prefix = f"DATA_TEST REAL {mode.upper()} ?e"
    n0, n1, n2, n3 = spec.node_labels
    e1, e2, e3 = spec.edge_labels

    if norm_shape == "Q3":
        if hop_bound < 3:
            raise ValueError(f"Q3 requires hop_bound >= 3 (fixed 3-hop path), got {hop_bound}")
        body = (
            f"{prefix} "
            f"{qs._node(n0, formulas.at(0))}/"
            f"{qs._step(e1, n1, formulas.at(1))}/"
            f"{qs._step(e2, n2, formulas.at(2))}/"
            f"{qs._step(e3, n3, formulas.at(3))}"
        )
    elif norm_shape == "Q4":
        if hop_bound < 1:
            raise ValueError(f"Q4 requires hop_bound >= 1 for mandatory a2 step, got {hop_bound}")
        if hop_bound == 1:
            body = (
                f"{prefix} "
                f"{qs._node(n0, formulas.at(0))}/"
                f"{qs._step(e2, n2, formulas.at(2))}"
            )
        else:
            body = (
                f"{prefix} "
                f"{qs._node(n0, formulas.at(0))}/"
                f"{qs._step(e1, n1, formulas.at(1))}{{0,{hop_bound - 1}}}/"
                f"{qs._step(e2, n2, formulas.at(2))}"
            )
    else:
        raise ValueError(f"Unsupported shape: {shape!r}")

    node_num = start_id_number(start_id)
    return f"Match (N{node_num}) =[{body}]=> (?to)\nReturn 1\nLimit 1"


@dataclass
class MdbQueryOutcome:
    status: str
    hit: bool | None
    client_ms: float
    setup_ms: float
    record_count: int
    error: str
    server_parser_ms: float | None = None
    server_optimizer_ms: float | None = None
    server_execution_ms: float | None = None
    mdb_idx_searches: int | None = None
    mdb_next_calls: int | None = None
    mdb_exploration_depth: int | None = None


def _read_log_delta(log_path: Path, offset: int) -> str:
    if not log_path.exists():
        return ""
    with log_path.open("rb") as fh:
        fh.seek(max(0, offset))
        return fh.read().decode("utf-8", errors="replace")


def _has_terminal_outcome(delta: str) -> bool:
    return bool(
        _MDB_EXECUTION_RE.search(delta)
        or _MDB_TIMEOUT_RE.search(delta)
        or _MDB_SERVER_ERROR_RE.search(delta)
    )


def _int_match(pattern: re.Pattern[str], text: str) -> int | None:
    m = pattern.search(text)
    return int(m.group(1)) if m else None


def _float_match(pattern: re.Pattern[str], text: str) -> float | None:
    m = pattern.search(text)
    return float(m.group(1)) if m else None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class MdbServerClient:
    """Manages an isolated read-only MillenniumDB HTTP server process."""

    def __init__(
        self,
        *,
        db_dir: Path | str,
        mdb_bin: Path | str | None = None,
        millennium_root: Path | str | None = None,
        timeout_seconds: float = 10.0,
        port: int | None = None,
        log_path: Path | str | None = None,
        scratch_dir: Path | None = None,
    ) -> None:
        self.millennium_root = Path(millennium_root) if millennium_root else DEFAULT_MILLENNIUM_ROOT
        self.mdb_bin = Path(mdb_bin) if mdb_bin else (self.millennium_root / "build" / "Release" / "bin" / "mdb")
        self.db_dir = Path(db_dir).resolve()
        self.timeout_seconds = float(timeout_seconds)
        self.port = find_free_port(port if port is not None else 18088)
        self.scratch_dir = ensure_scratch_env(scratch_dir)
        self.log_path = (
            Path(log_path).resolve()
            if log_path is not None
            else (self.scratch_dir / f"mdb-{self.db_dir.name}-{self.port}.log")
        )
        self._proc: subprocess.Popen[bytes] | None = None
        self.last_setup_ms: float = 0.0

    def start(self) -> float:
        if self._proc is not None and self._proc.poll() is None:
            return self.last_setup_ms
        if not self.mdb_bin.is_file():
            raise FileNotFoundError(f"MillenniumDB binary not found: {self.mdb_bin}")
        if not self.db_dir.is_dir():
            raise FileNotFoundError(f"MillenniumDB database dir not found: {self.db_dir}")

        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        scratch_str = str(self.scratch_dir)
        for var in ("TMPDIR", "TMP", "TEMP", "GOTMPDIR", "SQLITE_TMPDIR"):
            env[var] = scratch_str

        # Note: MDB --timeout takes an integer number of seconds.
        mdb_timeout = max(1, int(round(self.timeout_seconds)))
        cmd = [
            str(self.mdb_bin),
            "server",
            str(self.db_dir),
            "--timeout",
            str(mdb_timeout),
            "--port",
            str(self.port),
        ]

        t0 = time.perf_counter_ns()
        log_fh = self.log_path.open("ab")
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(self.millennium_root),
                stdout=log_fh,
                stderr=log_fh,
                env=env,
            )
        finally:
            log_fh.close()

        deadline = time.monotonic() + 120.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                tail = self.log_path.read_text(encoding="utf-8", errors="replace")[-1000:]
                raise RuntimeError(f"MDB server exited early ({proc.returncode}): {tail}")
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                if s.connect_ex(("127.0.0.1", self.port)) == 0:
                    self._proc = proc
                    self.last_setup_ms = round((time.perf_counter_ns() - t0) / 1_000_000, 3)
                    return self.last_setup_ms
            time.sleep(0.01)

        proc.kill()
        proc.wait()
        raise RuntimeError(f"MDB server did not bind port {self.port} within 120s")

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def execute(self, mql_query: str) -> MdbQueryOutcome:
        if self._proc is None or self._proc.poll() is not None:
            self.start()
        log_offset = self.log_path.stat().st_size if self.log_path.exists() else 0

        http_status: int | None = None
        body = ""
        transport_error = ""
        socket_timeout = max(5.0, self.timeout_seconds + 15.0)
        t0 = time.perf_counter_ns()
        conn: http.client.HTTPConnection | None = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=socket_timeout)
            conn.request("POST", "/", headers={"Accept": "text/csv"}, body=mql_query)
            resp = conn.getresponse()
            http_status = resp.getcode()
            body = resp.read().decode("utf-8", errors="replace")
        except (http.client.HTTPException, TimeoutError, OSError) as exc:
            transport_error = f"{type(exc).__name__}: {exc}"
        finally:
            end_ns = time.perf_counter_ns()
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
        client_ms = round((end_ns - t0) / 1_000_000, 3)

        delta = _read_log_delta(self.log_path, log_offset)
        if (transport_error or http_status in (None, 200)) and not _has_terminal_outcome(delta):
            deadline = time.monotonic() + 0.25
            while time.monotonic() < deadline:
                time.sleep(0.005)
                delta = _read_log_delta(self.log_path, log_offset)
                if _has_terminal_outcome(delta):
                    break

        timeout_match = _MDB_TIMEOUT_RE.search(delta)
        exec_match = _MDB_EXECUTION_RE.search(delta)
        results_match = _MDB_RESULTS_RE.search(delta)
        parser_ms = _float_match(_MDB_PARSER_RE, delta)
        optimizer_ms = _float_match(_MDB_OPTIMIZER_RE, delta)
        execution_ms = _float_match(_MDB_EXECUTION_RE, delta)
        idx_searches = _int_match(_MDB_IDX_RE, delta)
        next_calls = _int_match(_MDB_NEXT_RE, delta)
        depth = _int_match(_MDB_DEPTH_RE, delta)

        if http_status == 408 or (timeout_match is not None and exec_match is None):
            return MdbQueryOutcome(
                status="timeout",
                hit=None,
                client_ms=client_ms,
                setup_ms=self.last_setup_ms,
                record_count=0,
                error=timeout_match.group(0).strip() if timeout_match else "HTTP 408",
                server_parser_ms=parser_ms,
                server_optimizer_ms=optimizer_ms,
                server_execution_ms=execution_ms,
                mdb_idx_searches=idx_searches,
                mdb_next_calls=next_calls,
                mdb_exploration_depth=depth,
            )

        if http_status == 200 and not transport_error and exec_match is not None:
            record_count = (
                int(results_match.group(1))
                if results_match is not None
                else max(0, len([ln for ln in body.splitlines() if ln.strip()]) - 1)
            )
            return MdbQueryOutcome(
                status="ok",
                hit=record_count > 0,
                client_ms=client_ms,
                setup_ms=self.last_setup_ms,
                record_count=record_count,
                error="",
                server_parser_ms=parser_ms,
                server_optimizer_ms=optimizer_ms,
                server_execution_ms=execution_ms,
                mdb_idx_searches=idx_searches,
                mdb_next_calls=next_calls,
                mdb_exploration_depth=depth,
            )

        err_match = _MDB_SERVER_ERROR_RE.search(delta)
        err_msg = (
            err_match.group(1).strip()
            if err_match
            else (transport_error or f"HTTP {http_status}: {body[:200]}")
        )
        status = "unknown" if _MDB_UNKNOWN_RE.search(err_msg) else "error"
        return MdbQueryOutcome(
            status=status,
            hit=None,
            client_ms=client_ms,
            setup_ms=self.last_setup_ms,
            record_count=0,
            error=err_msg,
            server_parser_ms=parser_ms,
            server_optimizer_ms=optimizer_ms,
            server_execution_ms=execution_ms,
            mdb_idx_searches=idx_searches,
            mdb_next_calls=next_calls,
            mdb_exploration_depth=depth,
        )
