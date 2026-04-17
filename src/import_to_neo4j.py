import argparse
import subprocess
import time
from pathlib import Path


DEFAULT_IMPORT_ROOT = Path(__file__).resolve().parents[1] / "neo4j" / "import"
DEFAULT_COMPOSE_FILE = Path(__file__).resolve().parents[1] / "docker-compose.yml"


def run_command(command: list[str], cwd: Path | None = None, capture_output: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=cwd,
        check=True,
        text=True,
        capture_output=capture_output,
    )


def ensure_bundle(dataset: str, import_root: Path) -> Path:
    dataset_dir = import_root / dataset
    load_file = dataset_dir / "load.cypher"
    if not load_file.exists():
        raise FileNotFoundError(
            f"Missing import bundle for dataset '{dataset}'. Expected {load_file}. Run src/convert_qm_to_csv.py first."
        )
    return dataset_dir


def start_neo4j(compose_file: Path) -> None:
    run_command(["docker", "compose", "-f", str(compose_file), "up", "-d", "neo4j"])


def wait_for_neo4j(compose_file: Path, user: str, password: str, timeout_seconds: int) -> None:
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
        "RETURN 1;",
    ]

    while time.time() < deadline:
        result = subprocess.run(command, text=True, capture_output=True, check=False)
        if result.returncode == 0:
            return
        time.sleep(2)

    raise TimeoutError(f"Neo4j did not become ready within {timeout_seconds} seconds")


def clear_database(compose_file: Path, user: str, password: str, database: str) -> None:
    run_command(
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
            "CALL { MATCH (n) DETACH DELETE n } IN TRANSACTIONS OF 10000 ROWS;",
        ]
    )


def load_dataset(compose_file: Path, user: str, password: str, database: str, dataset: str) -> None:
    run_command(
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
            "-f",
            f"/import/{dataset}/load.cypher",
        ]
    )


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
    parser = argparse.ArgumentParser(description="Load a converted dataset bundle into Neo4j running in Docker.")
    parser.add_argument("dataset", help="Dataset name, for example ldbc01.")
    parser.add_argument("--import-root", type=Path, default=DEFAULT_IMPORT_ROOT, help="Directory containing generated dataset bundles.")
    parser.add_argument("--compose-file", type=Path, default=DEFAULT_COMPOSE_FILE, help="Path to docker-compose.yml.")
    parser.add_argument("--user", default="neo4j", help="Neo4j username.")
    parser.add_argument("--password", default="password", help="Neo4j password.")
    parser.add_argument("--database", default="neo4j", help="Neo4j database name.")
    parser.add_argument("--wait-timeout", type=int, default=120, help="Seconds to wait for Neo4j readiness.")
    parser.add_argument("--clear", action="store_true", help="Delete existing graph data before loading the dataset.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    dataset_dir = ensure_bundle(args.dataset, args.import_root)
    print(f"Using import bundle: {dataset_dir}")

    start_neo4j(args.compose_file)
    wait_for_neo4j(args.compose_file, args.user, args.password, args.wait_timeout)

    if args.clear:
        print("Clearing existing graph data")
        clear_database(args.compose_file, args.user, args.password, args.database)

    print(f"Loading dataset '{args.dataset}' into database '{args.database}'")
    load_dataset(args.compose_file, args.user, args.password, args.database, args.dataset)
    print(get_counts(args.compose_file, args.user, args.password, args.database))


if __name__ == "__main__":
    main()