from __future__ import annotations

import csv
import concurrent.futures
import hashlib
import itertools
import json
import os
import re as _re
import subprocess
import time
from pathlib import Path

from neo4j import GraphDatabase, Query
from neo4j.exceptions import Neo4jError

from benchmark_core import DatasetConfig, EngineAdapter, QueryResult


ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_IMPORT_ROOT = ROOT_DIR / "neo4j" / "import"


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


def _template_sql_where(template_name: str, threshold: float, engine: str) -> tuple[str, list]:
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
    return "1=1", []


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


class Neo4jAdapter(EngineAdapter):
    engine_name = "neo4j"

    def __init__(self, uri: str, user: str, password: str, database: str):
        self._database = database
        self._driver = GraphDatabase.driver(uri, auth=(user, password))

    def close(self) -> None:
        self._driver.close()

    def sample_start_nodes(self, dataset: DatasetConfig, sample_size: int) -> list[str]:
        query_text = f"MATCH (n:{dataset.start_label}) RETURN elementId(n) AS id ORDER BY rand() LIMIT $size"
        with self._driver.session(database=self._database) as session:
            rows = session.run(query_text, size=sample_size)
            return [record["id"] for record in rows]

    def execute_query(
        self,
        query_text: str,
        start_id: str,
        timeout_seconds: float | None,
        dataset: DatasetConfig,
        template_name: str,
        pattern_name: str,
    ) -> QueryResult:
        del dataset, template_name, pattern_name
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
            error_upper = error_message.upper()
            if "TIMEOUT" in error_upper or "TERMINATED" in error_upper:
                status = "timeout"
            else:
                status = "error"

        finished = time.perf_counter_ns()
        return QueryResult(
            duration_ms=round((finished - started) / 1_000_000, 3),
            record_count=record_count,
            status=status,
            error=error_message,
        )


class GraphliteAdapter(EngineAdapter):
    engine_name = "graphlite"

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
        self._batch_size = max(1, int(graphlite_batch_size))
        self._dataset_loaded: set[str] = set()
        self._dataset_db_dirs: dict[str, Path] = {}
        self._dataset_graph_paths: dict[str, str] = {}
        self._dataset_start_ids: dict[str, list[str]] = {}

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

    def execute_query(
        self,
        query_text: str,
        start_id: str,
        timeout_seconds: float | None,
        dataset: DatasetConfig,
        template_name: str,
        pattern_name: str,
    ) -> QueryResult:
        if self._allow_scaffold:
            del timeout_seconds, dataset, template_name, pattern_name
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
                gql_query = self._build_union_query(dataset, start_id, template_name, sequence_batch)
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

    def close(self) -> None:
        return None

    def _ensure_dataset_loaded(self, dataset: DatasetConfig) -> None:
        if dataset.name in self._dataset_loaded:
            return
        dataset_dir = self._import_root / dataset.name
        manifest_path = dataset_dir / "manifest.json"
        if not manifest_path.exists():
            raise FileNotFoundError(f"Missing manifest file for dataset '{dataset.name}': {manifest_path}")

        db_dir = self._graphlite_root / dataset.name
        graph_name = _graphlite_graph_name(dataset.name)
        graph_path = f"/benchmark/{graph_name}"
        marker_path = db_dir / ".graphlite_loaded"

        self._dataset_db_dirs[dataset.name] = db_dir
        self._dataset_graph_paths[dataset.name] = graph_path

        if marker_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self._dataset_start_ids[dataset.name] = self._collect_start_ids(dataset, dataset_dir, manifest)
            self._dataset_loaded.add(dataset.name)
            return

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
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
        inserted_nodes = 0
        for node_info in manifest.get("nodes", {}).values():
            file_path = dataset_dir / node_info["file"]
            if not file_path.exists():
                continue
            label = node_info["label"]
            properties = [
                prop for prop in node_info.get("properties", []) if prop["name"] == dataset.id_property
            ]
            with file_path.open("r", encoding="utf-8", newline="") as handle:
                reader = csv.DictReader(handle)
                batch: list[str] = []
                for row in reader:
                    qm_id = row.get("qm_id")
                    if not qm_id:
                        continue
                    if label.lower() == dataset.start_label.lower():
                        start_ids.append(str(qm_id))
                    property_entries = [f"qm_id: {_gql_string_literal(str(qm_id))}"]
                    for prop in properties:
                        gql_value = _gql_value(row.get(prop["name"]), prop.get("type"))
                        if gql_value is None:
                            continue
                        property_entries.append(f"{_gql_property_name(prop['name'])}: {gql_value}")
                    batch.append(
                        f"(:{_gql_identifier(label)} {{{', '.join(property_entries)}}})"
                    )
                    if len(batch) >= self._batch_size:
                        self._insert_node_batch(db_dir, graph_path, batch)
                        inserted_nodes += len(batch)
                        if inserted_nodes % 50000 == 0:
                            print(
                                f"Graphlite load progress [{dataset.name}]: inserted {inserted_nodes} nodes",
                                flush=True,
                            )
                        batch.clear()
                if batch:
                    self._insert_node_batch(db_dir, graph_path, batch)
                    inserted_nodes += len(batch)
                    if inserted_nodes % 50000 == 0:
                        print(
                            f"Graphlite load progress [{dataset.name}]: inserted {inserted_nodes} nodes",
                            flush=True,
                        )

        inserted_edges = 0
        for rel_info in manifest.get("relationships", {}).values():
            file_path = dataset_dir / rel_info["file"]
            if not file_path.exists():
                continue
            rel_type = rel_info["type"]
            with file_path.open("r", encoding="utf-8", newline="") as handle:
                reader = csv.DictReader(handle)
                batch_pairs: list[tuple[str, str]] = []
                for row in reader:
                    from_qm = row.get("from_qm_id")
                    to_qm = row.get("to_qm_id")
                    if not from_qm or not to_qm:
                        continue
                    batch_pairs.append((str(from_qm), str(to_qm)))
                    if len(batch_pairs) >= self._batch_size:
                        self._insert_edge_batch(db_dir, graph_path, rel_type, batch_pairs)
                        inserted_edges += len(batch_pairs)
                        if inserted_edges % 50000 == 0:
                            print(
                                f"Graphlite load progress [{dataset.name}]: inserted {inserted_edges} edges",
                                flush=True,
                            )
                        batch_pairs.clear()
                if batch_pairs:
                    self._insert_edge_batch(db_dir, graph_path, rel_type, batch_pairs)
                    inserted_edges += len(batch_pairs)
                    if inserted_edges % 50000 == 0:
                        print(
                            f"Graphlite load progress [{dataset.name}]: inserted {inserted_edges} edges",
                            flush=True,
                        )

        marker_path.write_text(json.dumps({"dataset": dataset.name}), encoding="utf-8")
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

    def _run_gql_script(self, db_dir: Path, script: str, timeout_seconds: float | None) -> str:
        result = self._run_graphlite_command(
            db_dir,
            ["gql", "--path", "/db", "-u", self._user, "-p", self._password],
            timeout_seconds,
            input_text=script,
        )
        return result.stdout

    def _insert_node_batch(self, db_dir: Path, graph_path: str, batch: list[str]) -> None:
        script = f"SESSION SET GRAPH {graph_path};\nINSERT\n  " + ",\n  ".join(batch) + ";\n"
        self._run_gql_script(db_dir, script, None)

    def _insert_edge_batch(
        self,
        db_dir: Path,
        graph_path: str,
        rel_type: str,
        batch_pairs: list[tuple[str, str]],
    ) -> None:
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
    ) -> str:
        parts = [
            self._build_exact_sequence_query(dataset, start_id, template_name, sequence)
            for sequence in sequences
        ]
        return "\nUNION ALL\n".join(f"({part})" for part in parts) + "\nLIMIT 1"

    def _build_exact_sequence_query(
        self,
        dataset: DatasetConfig,
        start_id: str,
        template_name: str,
        sequence: list[str],
    ) -> str:
        if not sequence:
            return self._build_zero_hop_query(dataset, start_id, template_name)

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
            self._template_where_clauses(template_name, node_vars, dataset.id_property, dataset.threshold)
        )
        where_sql = "\nWHERE " + "\n  AND ".join(where_clauses) if where_clauses else ""
        return f"MATCH {pattern}{where_sql}\nRETURN 1 AS hit\nLIMIT 1"

    def _build_zero_hop_query(self, dataset: DatasetConfig, start_id: str, template_name: str) -> str:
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
        )
        where_sql = "\nWHERE " + "\n  AND ".join(where_clauses) if where_clauses else ""
        return f"MATCH {pattern}{where_sql}\nRETURN 1 AS hit\nLIMIT 1"

    def _template_where_clauses(
        self,
        template_name: str,
        node_vars: list[str],
        property_name: str,
        threshold: float,
    ) -> list[str]:
        refs = [f"{var}.{_gql_property_name(property_name)}" for var in node_vars]
        non_null = [f"{ref} IS NOT NULL" for ref in refs]
        start_ref = refs[0]

        if template_name == "regular1":
            return ["(" + " OR ".join(non_null) + ")"]
        if template_name == "regular2":
            conditions = list(non_null)
            conditions.extend(
                f"abs({left} - {right}) <= {threshold}"
                for left, right in itertools.combinations(refs, 2)
            )
            return conditions
        if template_name == "regular3":
            return list(non_null) + [
                f"{ref} >= 0.5 * {start_ref}" for ref in refs[1:]
            ] + [
                f"abs({start_ref} - {ref}) <= {threshold}" for ref in refs[1:]
            ]
        if template_name == "regular4":
            avg_expr = "(" + " + ".join(refs) + f") / {len(refs)}"
            return list(non_null) + [
                f"abs({ref} - ({avg_expr})) <= {threshold}" for ref in refs
            ]
        if template_name == "regular5":
            return list(non_null) + [
                f"abs({start_ref} - {ref}) + abs({start_ref} - {ref}) <= {threshold}"
                for ref in refs[1:]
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
        self._conn = duckdb.connect(duckdb_path)

    def _scaffold_duration(self, query_text: str, start_id: str) -> float:
        digest = hashlib.sha256(f"duckpgq|{start_id}|{query_text}".encode("utf-8")).digest()
        value = int.from_bytes(digest[:4], byteorder="big")
        return round(1.5 + (value % 10000) / 900.0, 3)

    def sample_start_nodes(self, dataset: DatasetConfig, sample_size: int) -> list[str]:
        if self._allow_scaffold:
            return [f"dp_{dataset.name}_{i}" for i in range(sample_size)]
        if self._conn is None:
            raise NotImplementedError("DuckPGQ connection is not initialized")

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
            template_filter_sql, template_extra_params = _template_sql_where(
                template_name, dataset.threshold, "duckdb"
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

            sql = f"""
WITH RECURSIVE walk AS (
    SELECT
        ?::VARCHAR AS node_id,
        0::INTEGER AS depth,
        ''::VARCHAR AS path_types,
        ?::DOUBLE AS max_v,
        ?::DOUBLE AS min_v,
        ?::DOUBLE AS sum_v,
        ?::INTEGER AS count_v,
        TRUE AS ok3,
        TRUE AS ok5
    UNION ALL
    SELECT
        e.to_id,
        w.depth + 1,
        CASE WHEN w.path_types = '' THEN e.rel_type ELSE w.path_types || ',' || e.rel_type END,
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
        w.ok3 AND (
            n.{prop1_col} IS NOT NULL
            AND n.{prop2_col} IS NOT NULL
            AND (?::DOUBLE IS NOT NULL)
            AND (?::DOUBLE IS NOT NULL)
            AND n.{prop1_col} >= 0.5 * ?::DOUBLE
            AND abs(?::DOUBLE - n.{prop2_col}) <= ?::DOUBLE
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
                start_max,
                start_min,
                start_sum,
                start_count,
                start_p1,
                start_p2,
                start_p1,
                start_p2,
                dataset.threshold,
                start_p1,
                start_p2,
                start_p1,
                start_p2,
                dataset.threshold,
                max_depth,
                dataset.a,
                dataset.b,
                dataset.c,
                dataset.end_label,
                path_regex,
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

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()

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
                f"SELECT {select_sql} FROM read_csv_auto('{csv_path}', header=true, all_varchar=true)"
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
                f"FROM read_csv_auto('{csv_path}', header=true, all_varchar=true)"
            )
            self._conn.execute(sql)

        self._conn.execute(f"CREATE INDEX idx_{nodes_table}_id ON {nodes_table}(qm_id)")
        self._conn.execute(f"CREATE INDEX idx_{nodes_table}_label ON {nodes_table}(label)")
        self._conn.execute(f"CREATE INDEX idx_{edges_table}_from ON {edges_table}(from_id)")
        self._conn.execute(f"CREATE INDEX idx_{edges_table}_rel ON {edges_table}(rel_type)")

        self._dataset_tables[dataset.name] = (nodes_table, edges_table)
