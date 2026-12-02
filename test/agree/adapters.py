"""argv-only boundary for externally generated and executed translations."""
from __future__ import annotations

import json
import os
import signal
from dataclasses import dataclass
from pathlib import Path
import subprocess
from typing import Any, Sequence


class AdapterError(RuntimeError):
    pass


@dataclass(frozen=True)
class AdapterCommand:
    argv: tuple[str, ...]
    timeout: float = 30.0

    @classmethod
    def from_json(cls, value: Any) -> "AdapterCommand":
        if isinstance(value, dict):
            argv, timeout = value.get("argv"), value.get("timeout", 30.0)
        else:
            argv, timeout = value, 30.0
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x for x in argv):
            raise AdapterError("command must contain a non-empty argv string list")
        timeout = float(timeout)
        if not (timeout > 0 and timeout < float("inf")):
            raise AdapterError("timeout must be finite and greater than zero")
        return cls(tuple(argv), timeout)


def _reject_oracle_fields(obj: dict[str, Any]) -> None:
    bad = sorted({"expected", "expected_csv", "mdb_result", "millennium_result", "oracle"}.intersection(obj))
    if bad:
        raise AdapterError("forbidden oracle fields: " + ", ".join(bad))


TARGETS = {"gql", "cypher", "sqlpgq", "sql"}


def request(case_id: str, source_query: str, query_path: Path, graph_path: Path,
            source_sha256: str, target: str, graph_sha256: str) -> dict[str, Any]:
    if target not in TARGETS:
        raise AdapterError(f"unknown target {target!r}")
    if not all(isinstance(x, str) and x for x in (case_id, source_query, source_sha256, target, graph_sha256)):
        raise AdapterError("request fields must be non-empty strings")
    return {"case_id": case_id, "source_query": source_query,
            "query_path": str(Path(query_path).resolve()),
            "graph_path": str(Path(graph_path).resolve()),
            "source_sha256": source_sha256, "graph_sha256": graph_sha256, "target": target}


def _run(command: AdapterCommand, payload: dict[str, Any], artifact_dir: Path, stem: str) -> dict[str, Any]:
    _reject_oracle_fields(payload)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    (artifact_dir / f"{stem}.request.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        proc = subprocess.Popen(list(command.argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True, shell=False)
    except OSError as exc:
        raise AdapterError(f"{stem} process failed: {exc}") from exc
    try:
        stdout, stderr = proc.communicate(json.dumps(payload, ensure_ascii=False).encode(), timeout=command.timeout)
    except subprocess.TimeoutExpired as exc:
        os.killpg(proc.pid, signal.SIGKILL)
        stdout, stderr = proc.communicate()
        (artifact_dir / f"{stem}.stdout").write_bytes(stdout or exc.stdout or b"")
        (artifact_dir / f"{stem}.stderr").write_bytes(stderr or exc.stderr or b"")
        raise AdapterError(f"{stem} timed out after {command.timeout}s") from exc
    except OSError as exc:
        raise AdapterError(f"{stem} process failed: {exc}") from exc
    (artifact_dir / f"{stem}.stdout").write_bytes(stdout)
    (artifact_dir / f"{stem}.stderr").write_bytes(stderr)
    if proc.returncode:
        raise AdapterError(f"{stem} exited with status {proc.returncode}; see artifacts")
    try:
        out = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AdapterError(f"{stem} stdout is not one JSON object") from exc
    if not isinstance(out, dict):
        raise AdapterError(f"{stem} output must be a JSON object")
    return out


def validate_generated(out: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(out, dict):
        raise AdapterError("generated output must be an object")
    _reject_oracle_fields(out)
    has_query, has_file = isinstance(out.get("query"), str), isinstance(out.get("query_file"), str)
    if has_query == has_file:
        raise AdapterError("generator must return exactly one of query or query_file")
    if has_file:
        path = Path(out["query_file"])
        if not path.is_absolute() or not path.is_file():
            raise AdapterError("query_file must be an existing absolute file")
        out = dict(out)
        out["query"] = path.read_text(encoding="utf-8")
        out["input_query_file"] = out.pop("query_file")
    if not out["query"].strip():
        raise AdapterError("generator returned an empty query")
    if "columns" in out and not isinstance(out["columns"], dict):
        raise AdapterError("optional columns must be an object")
    if "setup_sql" in out and "setup_file" in out:
        raise AdapterError("setup_sql and setup_file are mutually exclusive")
    if "setup_sql" in out and not isinstance(out["setup_sql"], str):
        raise AdapterError("setup_sql must be a string")
    if "setup_file" in out and (not isinstance(out["setup_file"], str) or not Path(out["setup_file"]).is_absolute()):
        raise AdapterError("setup_file must be an absolute path")
    if "setup_files" in out and (not isinstance(out["setup_files"], list) or
                                  not all(isinstance(x, str) and Path(x).is_absolute() for x in out["setup_files"])):
        raise AdapterError("setup_files must be a list of absolute paths")
    if "params" in out and not isinstance(out["params"], dict):
        raise AdapterError("params must be an object")
    return out


def load_generated(path: Path) -> dict[str, Any]:
    try:
        out = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AdapterError(f"cannot load generated JSON: {path}") from exc
    return validate_generated(out)


def generate(command: AdapterCommand | dict[str, Any] | Sequence[str], payload: dict[str, Any], artifact_dir: Path) -> dict[str, Any]:
    cmd = command if isinstance(command, AdapterCommand) else AdapterCommand.from_json(command)
    out = _run(cmd, payload, artifact_dir, "generate")
    return validate_generated(out)


def execute(command: AdapterCommand | dict[str, Any] | Sequence[str], payload: dict[str, Any], generated: dict[str, Any], artifact_dir: Path) -> dict[str, Any]:
    if payload.get("target") not in TARGETS:
        raise AdapterError("unknown target")
    generated = validate_generated(generated)
    run_payload = dict(payload); run_payload["query"] = generated["query"]
    for key in ("params", "setup_sql", "setup_file", "setup_files", "columns"):
        if key in generated: run_payload[key] = generated[key]
    cmd = command if isinstance(command, AdapterCommand) else AdapterCommand.from_json(command)
    out = _run(cmd, run_payload, artifact_dir, "execute")
    if "target" in out and out["target"] != payload["target"]:
        raise AdapterError("executor reports a different target language")
    if "dialect" in out and out["dialect"] != payload["target"]:
        raise AdapterError("executor reports a different target dialect")
    columns, rows = out.get("columns"), out.get("rows")
    if not isinstance(columns, list) or not all(isinstance(x, str) for x in columns):
        raise AdapterError("executor columns must be a list of strings")
    if not isinstance(rows, list) or any(not isinstance(r, list) or len(r) != len(columns) for r in rows):
        raise AdapterError("executor rows must have the same width as columns")
    result = {"columns": columns, "rows": rows, "target": payload["target"]}
    if "engine" in out: result["engine"] = out["engine"]
    if "columns" in generated: result["column_types"] = generated["columns"]
    return result
