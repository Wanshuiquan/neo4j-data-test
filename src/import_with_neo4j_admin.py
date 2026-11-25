import argparse
import csv
import json
import re
import subprocess
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path


DEFAULT_IMPORT_ROOT = Path(__file__).resolve().parents[1] / "neo4j" / "import"
DEFAULT_COMPOSE_FILE = Path(__file__).resolve().parents[1] / "docker-compose.yml"
DEFAULT_ADMIN_WORKDIR = ".admin_import"


def run_command(command: list[str], cwd: Path | None = None, capture_output: bool = False, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=cwd,
        check=check,
        text=True,
        capture_output=capture_output,
    )


def to_admin_type(prop_type: str) -> str:
    mapping = {
        "integer": "long",
        "float": "double",
        "boolean": "boolean",
        "string": "string",
    }
    return mapping.get(prop_type, "string")


def ensure_dataset(dataset_dir: Path) -> dict:
    manifest_path = dataset_dir / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"Missing manifest file: {manifest_path}")
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def normalize_qm_id(value: str) -> str:
    """Return the canonical MillenniumDB identifier used by benchmark starts.

    Older ICIJ CSV bundles store the numeric part only, while the source QM
    files and the shared start sets use ``N<digits>``. Neo4j's import ID and
    relationship endpoint values must be normalized together or the graph is
    imported successfully but none of the shared starts can be matched.
    """
    stripped = value.strip()
    if stripped.isdigit():
        return f"N{stripped}"
    return value


def normalize_numeric(value: str, admin_type: str) -> str:
    """Convert source values to neo4j-admin numeric fields.

    ICIJ ``valid_until`` is descriptive text ending in a year, while the
    Millennium query data uses that year as the numeric attribute.
    """
    stripped = value.strip()
    if not stripped:
        return ""
    try:
        number = Decimal(stripped)
    except InvalidOperation:
        matches = re.findall(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)", stripped)
        if not matches:
            raise ValueError(f"Cannot coerce numeric benchmark property: {value!r}")
        number = Decimal(matches[-1])
    if admin_type == "long":
        if number != number.to_integral_value():
            raise ValueError(f"Expected integral benchmark property, got {value!r}")
        return str(int(number))
    return str(float(number))


def strip_header(
    source: Path,
    destination: Path,
    *,
    id_columns: int,
    numeric_columns: dict[int, str] | None = None,
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with source.open("r", encoding="utf-8", newline="") as src, destination.open(
        "w", encoding="utf-8", newline=""
    ) as dst:
        reader = csv.reader(src)
        writer = csv.writer(dst, lineterminator="\n")
        next(reader, None)
        for row in reader:
            for index in range(min(id_columns, len(row))):
                row[index] = normalize_qm_id(row[index])
            for index, admin_type in (numeric_columns or {}).items():
                if index < len(row):
                    row[index] = normalize_numeric(row[index], admin_type)
            writer.writerow(row)


def build_admin_inputs(
    dataset_dir: Path,
    manifest: dict,
    numeric_properties: dict[str, str] | None = None,
) -> tuple[list[str], list[str], Path]:
    work_dir = dataset_dir / DEFAULT_ADMIN_WORKDIR
    work_dir.mkdir(parents=True, exist_ok=True)

    node_args: list[str] = []
    rel_args: list[str] = []

    id_space = "QM-ID"

    for node_key, node_info in manifest.get("nodes", {}).items():
        source_file = dataset_dir / node_info["file"]
        if not source_file.exists():
            raise FileNotFoundError(f"Missing node CSV: {source_file}")

        header_file = work_dir / f"nodes_{node_key}.header.csv"
        data_file = work_dir / f"nodes_{node_key}.data.csv"

        prop_parts = []
        numeric_columns = {}
        for index, prop in enumerate(node_info.get("properties", []), start=1):
            admin_type = (numeric_properties or {}).get(prop["name"], to_admin_type(prop["type"]))
            prop_parts.append(f"{prop['name']}:{admin_type}")
            if prop["name"] in (numeric_properties or {}):
                numeric_columns[index] = admin_type
        header_line = ",".join([f"qm_id:ID({id_space})", *prop_parts])
        header_file.write_text(header_line + "\n", encoding="utf-8")

        strip_header(source_file, data_file, id_columns=1, numeric_columns=numeric_columns)
        node_args.append(
            f"--nodes={node_info['label']}=/import/{dataset_dir.name}/{DEFAULT_ADMIN_WORKDIR}/{header_file.name},"
            f"/import/{dataset_dir.name}/{DEFAULT_ADMIN_WORKDIR}/{data_file.name}"
        )

    for rel_key, rel_info in manifest.get("relationships", {}).items():
        source_file = dataset_dir / rel_info["file"]
        if not source_file.exists():
            raise FileNotFoundError(f"Missing relationship CSV: {source_file}")

        header_file = work_dir / f"relationships_{rel_key}.header.csv"
        data_file = work_dir / f"relationships_{rel_key}.data.csv"

        prop_parts = []
        for prop in rel_info.get("properties", []):
            prop_parts.append(f"{prop['name']}:{to_admin_type(prop['type'])}")
        header_line = ",".join([f"from_qm_id:START_ID({id_space})", f"to_qm_id:END_ID({id_space})", *prop_parts])
        header_file.write_text(header_line + "\n", encoding="utf-8")

        strip_header(source_file, data_file, id_columns=2)
        rel_args.append(
            f"--relationships={rel_info['type']}=/import/{dataset_dir.name}/{DEFAULT_ADMIN_WORKDIR}/{header_file.name},"
            f"/import/{dataset_dir.name}/{DEFAULT_ADMIN_WORKDIR}/{data_file.name}"
        )

    return node_args, rel_args, work_dir


def wait_for_neo4j(compose_file: Path, user: str, password: str, database: str, timeout_seconds: int) -> None:
    deadline = time.time() + timeout_seconds
    command = [
        "docker",
        "compose",
        "-f",
        str(compose_file),
        "exec",
        "-T",
        "neo4j",
        "cypher-shell",
        "-u",
        user,
        "-p",
        password,
        "-d",
        database,
        "RETURN 1;",
    ]
    while time.time() < deadline:
        result = run_command(command, check=False)
        if result.returncode == 0:
            return
        time.sleep(2)
    raise TimeoutError(f"Neo4j did not become ready within {timeout_seconds} seconds")


def run_scalar_query(compose_file: Path, user: str, password: str, database: str, query: str) -> int:
    result = run_command(
        [
            "docker", "compose", "-f", str(compose_file), "exec", "-T",
            "neo4j", "cypher-shell", "--format", "plain", "-u", user,
            "-p", password, "-d", database, query,
        ],
        capture_output=True,
    )
    values = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not values or not values[-1].lstrip("-").isdigit():
        raise RuntimeError(f"Unexpected scalar Cypher result: {result.stdout!r}")
    return int(values[-1])


def imported_counts(compose_file: Path, user: str, password: str, database: str) -> dict[str, int]:
    return {
        "nodes": run_scalar_query(compose_file, user, password, database, "MATCH (n) RETURN count(n);"),
        "relationships": run_scalar_query(compose_file, user, password, database, "MATCH ()-[r]->() RETURN count(r);"),
    }


def source_counts(dataset_dir: Path, manifest: dict) -> dict[str, int]:
    counts = {"nodes": 0, "relationships": 0}
    for section, key in (("nodes", "nodes"), ("relationships", "relationships")):
        for entry in manifest.get(section, {}).values():
            path = dataset_dir / entry["file"]
            with path.open("r", encoding="utf-8", newline="") as handle:
                counts[key] += max(0, sum(1 for _ in csv.reader(handle)) - 1)
    return counts


def validate_import_counts(
    actual: dict[str, int],
    source: dict[str, int],
    *,
    allow_duplicate_nodes: bool,
    allow_bad_relationships: bool,
) -> None:
    for key, allow_reduction in (("nodes", allow_duplicate_nodes), ("relationships", allow_bad_relationships)):
        value = actual[key]
        maximum = source[key]
        if value <= 0 or value > maximum:
            raise RuntimeError(f"Neo4j import {key} count {value} is outside source range 1..{maximum}")
        if not allow_reduction and value != maximum:
            raise RuntimeError(f"Neo4j import {key} count mismatch: expected {maximum}, got {value}")


def reset_neo4j_service(compose_file: Path) -> None:
    """Remove only an existing Neo4j service container before offline import."""
    listed = run_command(
        ["docker", "compose", "-f", str(compose_file), "ps", "-aq", "neo4j"],
        capture_output=True,
        check=False,
    )
    if listed.returncode != 0:
        raise RuntimeError(f"Unable to inspect Neo4j service: {listed.stderr.strip()}")
    if not listed.stdout.strip():
        return
    run_command(["docker", "compose", "-f", str(compose_file), "stop", "neo4j"])
    run_command(["docker", "compose", "-f", str(compose_file), "rm", "-f", "-s", "neo4j"])


def validate_shared_starts(
    compose_file: Path, user: str, password: str, database: str, starts_file: Path | None
) -> None:
    if starts_file is None:
        return
    starts = json.loads(starts_file.read_text(encoding="utf-8"))
    if not isinstance(starts, list) or not starts or not all(isinstance(item, str) for item in starts):
        raise ValueError(f"Invalid shared starts file: {starts_file}")
    literals = ", ".join("'" + item.replace("'", "\\'") + "'" for item in starts)
    query = f"MATCH (n) WHERE n.qm_id IN [{literals}] RETURN count(n);"
    actual = run_scalar_query(compose_file, user, password, database, query)
    if actual != len(set(starts)):
        raise RuntimeError(f"Neo4j shared start count mismatch: expected {len(set(starts))}, got {actual}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Import a converted dataset into Neo4j using offline neo4j-admin import.")
    parser.add_argument("dataset", help="Dataset name under neo4j/import, for example soc-pokec.")
    parser.add_argument("--import-root", type=Path, default=DEFAULT_IMPORT_ROOT, help="Directory containing converted dataset bundles.")
    parser.add_argument("--compose-file", type=Path, default=DEFAULT_COMPOSE_FILE, help="Path to docker-compose.yml.")
    parser.add_argument("--database", default="neo4j", help="Target database name for neo4j-admin import.")
    parser.add_argument("--user", default="neo4j", help="Neo4j username for post-import verification.")
    parser.add_argument("--password", default="password", help="Neo4j password for post-import verification.")
    parser.add_argument("--wait-timeout", type=int, default=180, help="Seconds to wait for Neo4j readiness after startup.")
    parser.add_argument("--keep-admin-files", action="store_true", help="Keep generated temporary admin header/data files.")
    parser.add_argument("--start-ids-file", type=Path, help="JSON list of shared benchmark start qm_id values to verify after import.")
    parser.add_argument("--expected-metadata", type=Path, help="Prepared DuckDB metadata containing post-normalization node/edge counts.")
    parser.add_argument("--heap-size", default=None, help="Heap size for neo4j-admin, for example 4G.")
    parser.add_argument("--threads", type=int, default=None, help="Worker threads for neo4j-admin import.")
    parser.add_argument("--max-off-heap-memory", default=None, help="Off-heap budget for neo4j-admin, for example 8G or 70%.")
    parser.add_argument(
        "--high-parallel-io",
        choices=["on", "off", "auto"],
        default=None,
        help="Override neo4j-admin storage IO heuristic.",
    )
    parser.add_argument("--verbose-admin", action="store_true", help="Run neo4j-admin import with --verbose.")
    parser.add_argument(
        "--skip-duplicate-nodes",
        action="store_true",
        help="Pass --skip-duplicate-nodes=true to neo4j-admin.",
    )
    parser.add_argument(
        "--skip-bad-relationships",
        action="store_true",
        help="Pass --skip-bad-relationships=true to neo4j-admin.",
    )
    parser.add_argument(
        "--bad-tolerance",
        type=int,
        default=None,
        help="Bad-entry tolerance for neo4j-admin import.",
    )
    parser.add_argument(
        "--multiline-fields",
        action="store_true",
        help="Pass --multiline-fields=true to neo4j-admin for CSVs with embedded newlines.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    dataset_dir = args.import_root / args.dataset
    if not dataset_dir.exists():
        raise FileNotFoundError(f"Dataset bundle not found: {dataset_dir}")

    manifest = ensure_dataset(dataset_dir)
    metadata = None
    numeric_properties = None
    if args.expected_metadata is not None:
        metadata = json.loads(args.expected_metadata.read_text(encoding="utf-8"))
        admin_type = "long" if metadata.get("numeric_mode") == "INT" else "double"
        numeric_properties = {metadata["attr1"]: admin_type, metadata["attr2"]: admin_type}
    node_args, rel_args, work_dir = build_admin_inputs(dataset_dir, manifest, numeric_properties)

    # Stop/remove only the Neo4j service container. Project-wide `down -v`
    # would also remove the Spanner Omni volume used by the benchmark.
    reset_neo4j_service(args.compose_file)

    import_command = [
        "docker",
        "compose",
        "-f",
        str(args.compose_file),
        "run",
        "--rm",
        "--no-deps",
    ]

    if args.heap_size:
        import_command.extend(["-e", f"HEAP_SIZE={args.heap_size}"])

    import_command.extend(
        [
        "neo4j",
        "neo4j-admin",
        "database",
        "import",
        "full",
        args.database,
        "--overwrite-destination=true",
        ]
    )

    if args.verbose_admin:
        import_command.append("--verbose")
    if args.skip_duplicate_nodes:
        import_command.append("--skip-duplicate-nodes=true")
    if args.skip_bad_relationships:
        import_command.append("--skip-bad-relationships=true")
    if args.bad_tolerance is not None:
        import_command.append(f"--bad-tolerance={args.bad_tolerance}")
    if args.multiline_fields:
        import_command.append("--multiline-fields=true")
    if args.threads is not None:
        import_command.append(f"--threads={args.threads}")
    if args.max_off_heap_memory is not None:
        import_command.append(f"--max-off-heap-memory={args.max_off_heap_memory}")
    if args.high_parallel_io is not None:
        import_command.append(f"--high-parallel-io={args.high_parallel_io}")

    import_command.extend([*node_args, *rel_args])
    run_command(import_command)

    run_command(["docker", "compose", "-f", str(args.compose_file), "up", "-d", "neo4j"])
    wait_for_neo4j(args.compose_file, args.user, args.password, args.database, args.wait_timeout)
    actual_counts = imported_counts(args.compose_file, args.user, args.password, args.database)
    if args.expected_metadata is not None:
        expected = {"nodes": int(metadata["nodes"]), "relationships": int(metadata["edges"])}
        # Prepared metadata is post-normalization and therefore authoritative,
        # including LDBC10 duplicate-node and dangling-edge skips.
        validate_import_counts(actual_counts, expected, allow_duplicate_nodes=False, allow_bad_relationships=False)
        source = None
    else:
        source = source_counts(dataset_dir, manifest)
        expected = source
        validate_import_counts(
            actual_counts, source,
            allow_duplicate_nodes=args.skip_duplicate_nodes,
            allow_bad_relationships=args.skip_bad_relationships,
        )
    validate_shared_starts(args.compose_file, args.user, args.password, args.database, args.start_ids_file)
    print(json.dumps({"actual": actual_counts, "expected": expected, "source": source}, sort_keys=True))

    if not args.keep_admin_files and work_dir.exists():
        for file_path in work_dir.glob("*"):
            file_path.unlink()
        work_dir.rmdir()


if __name__ == "__main__":
    main()