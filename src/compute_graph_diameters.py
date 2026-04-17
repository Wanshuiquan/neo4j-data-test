import argparse
import csv
import json
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import networkit as nk


DEFAULT_IMPORT_DIR = Path(__file__).resolve().parents[1] / "neo4j" / "import"
DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parents[1] / "dataset-stat"
EXACT_EDGE_THRESHOLD = 10_000_000


@dataclass
class DatasetResult:
    dataset: str
    node_count: int
    relationship_count: int
    non_isolated_node_count: int
    isolated_node_count: int
    component_count: int
    largest_component_node_count: int
    largest_component_edge_count: int
    diameter_mode: str
    diameter_exact: bool
    diameter: int | None
    diameter_lower_bound: int | None
    diameter_upper_bound: int | None
    duration_seconds: float

    def to_dict(self) -> dict[str, object]:
        return {
            "dataset": self.dataset,
            "node_count": self.node_count,
            "relationship_count": self.relationship_count,
            "non_isolated_node_count": self.non_isolated_node_count,
            "isolated_node_count": self.isolated_node_count,
            "component_count": self.component_count,
            "largest_component_node_count": self.largest_component_node_count,
            "largest_component_edge_count": self.largest_component_edge_count,
            "diameter_mode": self.diameter_mode,
            "diameter_exact": self.diameter_exact,
            "diameter": self.diameter,
            "diameter_lower_bound": self.diameter_lower_bound,
            "diameter_upper_bound": self.diameter_upper_bound,
            "duration_seconds": self.duration_seconds,
        }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Compute connected-component-aware diameter statistics for Neo4j import bundles."
    )
    parser.add_argument(
        "--import-dir",
        type=Path,
        default=DEFAULT_IMPORT_DIR,
        help="Directory containing dataset bundles under neo4j/import.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Directory where dataset-stat outputs will be written.",
    )
    parser.add_argument(
        "--datasets",
        nargs="*",
        help="Optional dataset names to process. Defaults to every bundle in the import directory.",
    )
    parser.add_argument(
        "--mode",
        choices=["hybrid", "exact", "estimated-range"],
        default="hybrid",
        help="Diameter computation mode. Hybrid uses exact up to a configurable edge threshold.",
    )
    parser.add_argument(
        "--exact-edge-threshold",
        type=int,
        default=EXACT_EDGE_THRESHOLD,
        help="Largest-component edge threshold used by hybrid mode before switching to estimated range.",
    )
    parser.add_argument(
        "--estimated-range-error",
        type=float,
        default=0.0,
        help="Error parameter for networkit estimated-range diameter computation.",
    )
    return parser.parse_args()


def dataset_dirs(import_dir: Path, selected: Iterable[str] | None) -> list[Path]:
    candidates = [path for path in sorted(import_dir.iterdir()) if path.is_dir()]
    if not selected:
        return candidates

    wanted = set(selected)
    matched = [path for path in candidates if path.name in wanted]
    missing = wanted - {path.name for path in matched}
    if missing:
        missing_display = ", ".join(sorted(missing))
        raise FileNotFoundError(f"Unknown dataset bundle(s): {missing_display}")
    return matched


def node_csv_paths(dataset_dir: Path) -> list[Path]:
    return sorted(
        path
        for path in dataset_dir.glob("nodes_*.csv")
        if ".admin." not in path.name
    )


def relationship_csv_paths(dataset_dir: Path) -> list[Path]:
    return sorted(
        path
        for path in dataset_dir.glob("relationships_*.csv")
        if ".admin." not in path.name
    )


def count_data_rows(csv_path: Path) -> int:
    with csv_path.open("rb") as handle:
        header = handle.readline()
        if not header:
            return 0

        row_count = 0
        while chunk := handle.read(1024 * 1024):
            row_count += chunk.count(b"\n")
        return row_count


def count_nodes(paths: list[Path]) -> int:
    return sum(count_data_rows(path) for path in paths)


def normalize_qm_id(raw_qm_id: str, source_path: Path, sample_line: str) -> str:
    qm_id = raw_qm_id.strip().strip('"')
    if qm_id.startswith("N"):
        numeric_part = qm_id[1:]
    else:
        numeric_part = qm_id

    if not numeric_part.isdigit():
        raise ValueError(f"Unsupported qm_id format in {source_path}: {sample_line[:120]}")
    return numeric_part



def write_edge_list(dataset_dir: Path, edge_list_path: Path) -> int:
    relationship_count = 0

    with edge_list_path.open("w", encoding="utf-8", newline="") as sink:
        for relationship_path in relationship_csv_paths(dataset_dir):
            with relationship_path.open("r", encoding="utf-8", newline="") as source:
                reader = csv.reader(source)
                next(reader, None)
                for row in reader:
                    if not row:
                        continue
                    if len(row) < 2:
                        raise ValueError(f"Relationship row is missing endpoints in {relationship_path}: {row}")
                    from_id = normalize_qm_id(row[0], relationship_path, ",".join(row[:4]))
                    to_id = normalize_qm_id(row[1], relationship_path, ",".join(row[:4]))
                    sink.write(f"{from_id} {to_id}\n")
                    relationship_count += 1

    return relationship_count


def load_graph(edge_list_path: Path) -> nk.Graph:
    reader = nk.graphio.EdgeListReader(" ", 0, continuous=False, directed=False)
    return reader.read(str(edge_list_path))


def diameter_for_graph(
    graph: nk.Graph,
    mode: str,
    exact_edge_threshold: int,
    estimated_range_error: float,
) -> tuple[str, bool, int | None, int | None, int | None]:
    if graph.numberOfNodes() == 0:
        return "trivial", True, None, None, None
    if graph.numberOfNodes() == 1:
        return "trivial", True, 0, 0, 0

    selected_mode = mode
    if mode == "hybrid":
        selected_mode = "exact" if graph.numberOfEdges() <= exact_edge_threshold else "estimated-range"

    if selected_mode == "exact":
        algorithm = nk.distance.Diameter(graph, algo=nk.distance.DiameterAlgo.EXACT)
        algorithm.run()
        exact_diameter, _ = algorithm.getDiameter()
        return "exact", True, int(exact_diameter), int(exact_diameter), int(exact_diameter)

    algorithm = nk.distance.Diameter(
        graph,
        algo=nk.distance.DiameterAlgo.ESTIMATED_RANGE,
        error=estimated_range_error,
    )
    algorithm.run()
    lower_bound, upper_bound = algorithm.getDiameter()
    is_exact = lower_bound == upper_bound
    diameter = int(lower_bound) if is_exact else None
    return "estimated-range", is_exact, diameter, int(lower_bound), int(upper_bound)


def analyze_dataset(
    dataset_dir: Path,
    output_dir: Path,
    mode: str,
    exact_edge_threshold: int,
    estimated_range_error: float,
) -> DatasetResult:
    started = time.perf_counter()
    print(f"[{dataset_dir.name}] counting nodes", flush=True)
    node_count = count_nodes(node_csv_paths(dataset_dir))
    edge_list_path = output_dir / f".{dataset_dir.name}.edges.txt"
    print(f"[{dataset_dir.name}] writing edge list", flush=True)
    relationship_count = write_edge_list(dataset_dir, edge_list_path)

    try:
        if relationship_count == 0:
            isolated_node_count = node_count
            result = DatasetResult(
                dataset=dataset_dir.name,
                node_count=node_count,
                relationship_count=0,
                non_isolated_node_count=0,
                isolated_node_count=isolated_node_count,
                component_count=node_count,
                largest_component_node_count=1 if node_count else 0,
                largest_component_edge_count=0,
                diameter_mode="trivial",
                diameter_exact=True,
                diameter=0 if node_count else None,
                diameter_lower_bound=0 if node_count else None,
                diameter_upper_bound=0 if node_count else None,
                duration_seconds=round(time.perf_counter() - started, 3),
            )
            print(f"[{dataset_dir.name}] finished in {result.duration_seconds:.3f}s", flush=True)
            return result

        print(f"[{dataset_dir.name}] loading graph", flush=True)
        graph = load_graph(edge_list_path)
        print(f"[{dataset_dir.name}] finding connected components", flush=True)
        connected_components = nk.components.ConnectedComponents(graph)
        connected_components.run()
        components = connected_components.getComponents()
        largest_component_nodes = max(components, key=len)
        largest_component_graph = nk.graphtools.subgraphFromNodes(graph, largest_component_nodes, compact=True)

        non_isolated_node_count = graph.numberOfNodes()
        isolated_node_count = max(node_count - non_isolated_node_count, 0)
        component_count = connected_components.numberOfComponents() + isolated_node_count
        print(
            f"[{dataset_dir.name}] computing diameter on largest component with "
            f"{largest_component_graph.numberOfNodes()} nodes and {largest_component_graph.numberOfEdges()} edges",
            flush=True,
        )
        diameter_mode, diameter_exact, diameter, diameter_lower_bound, diameter_upper_bound = diameter_for_graph(
            largest_component_graph,
            mode=mode,
            exact_edge_threshold=exact_edge_threshold,
            estimated_range_error=estimated_range_error,
        )

        result = DatasetResult(
            dataset=dataset_dir.name,
            node_count=node_count,
            relationship_count=relationship_count,
            non_isolated_node_count=non_isolated_node_count,
            isolated_node_count=isolated_node_count,
            component_count=component_count,
            largest_component_node_count=largest_component_graph.numberOfNodes(),
            largest_component_edge_count=largest_component_graph.numberOfEdges(),
            diameter_mode=diameter_mode,
            diameter_exact=diameter_exact,
            diameter=diameter,
            diameter_lower_bound=diameter_lower_bound,
            diameter_upper_bound=diameter_upper_bound,
            duration_seconds=round(time.perf_counter() - started, 3),
        )
        print(f"[{dataset_dir.name}] finished in {result.duration_seconds:.3f}s", flush=True)
        return result
    finally:
        edge_list_path.unlink(missing_ok=True)


def write_outputs(output_dir: Path, results: list[DatasetResult]) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)

    summary_rows = [result.to_dict() for result in results]
    summary_json_path = output_dir / "diameter_summary.json"
    summary_csv_path = output_dir / "diameter_summary.csv"
    summary_json_path.write_text(json.dumps(summary_rows, indent=2), encoding="utf-8")

    with summary_csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(summary_rows[0].keys()))
        writer.writeheader()
        writer.writerows(summary_rows)

    for result in results:
        dataset_path = output_dir / f"{result.dataset}.json"
        dataset_path.write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")


def write_incremental_output(output_dir: Path, result: DatasetResult) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    dataset_path = output_dir / f"{result.dataset}.json"
    dataset_path.write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")


def main() -> None:
    args = parse_args()
    bundles = dataset_dirs(args.import_dir, args.datasets)
    if not bundles:
        raise FileNotFoundError(f"No dataset bundles found in {args.import_dir}")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    results: list[DatasetResult] = []
    for bundle in bundles:
        result = analyze_dataset(
            dataset_dir=bundle,
            output_dir=args.output_dir,
            mode=args.mode,
            exact_edge_threshold=args.exact_edge_threshold,
            estimated_range_error=args.estimated_range_error,
        )
        results.append(result)
        write_incremental_output(args.output_dir, result)
        write_outputs(args.output_dir, results)


if __name__ == "__main__":
    main()