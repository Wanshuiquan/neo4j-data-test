import argparse
import json
import subprocess
import time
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


def strip_header(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with source.open("r", encoding="utf-8") as src, destination.open("w", encoding="utf-8") as dst:
        next(src, None)
        for line in src:
            dst.write(line)


def build_admin_inputs(dataset_dir: Path, manifest: dict) -> tuple[list[str], list[str], Path]:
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
        for prop in node_info.get("properties", []):
            prop_parts.append(f"{prop['name']}:{to_admin_type(prop['type'])}")
        header_line = ",".join([f"qm_id:ID({id_space})", *prop_parts])
        header_file.write_text(header_line + "\n", encoding="utf-8")

        strip_header(source_file, data_file)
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

        strip_header(source_file, data_file)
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


def get_counts(compose_file: Path, user: str, password: str, database: str) -> str:
    result = run_command(
        [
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
            "MATCH (n) RETURN count(n) AS nodes; MATCH ()-[r]->() RETURN count(r) AS relationships;",
        ],
        capture_output=True,
    )
    return result.stdout.strip()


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
    node_args, rel_args, work_dir = build_admin_inputs(dataset_dir, manifest)

    run_command(["docker", "compose", "-f", str(args.compose_file), "down", "-v"])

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
    print(get_counts(args.compose_file, args.user, args.password, args.database))

    if not args.keep_admin_files and work_dir.exists():
        for file_path in work_dir.glob("*"):
            file_path.unlink()
        work_dir.rmdir()


if __name__ == "__main__":
    main()