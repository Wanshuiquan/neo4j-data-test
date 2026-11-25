import argparse
import csv
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MILLENNIUM_ROOT = Path(os.environ.get("MILLENNIUM_ROOT", str(PROJECT_ROOT.parent / "MillenniumDB")))
DEFAULT_INPUT_DIR = Path(
    os.environ.get(
        "MILLENNIUM_DATA_ROOT",
        str(MILLENNIUM_ROOT / "evaluation" / "data"),
    )
)
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "neo4j" / "import"
DEFAULT_TX_BATCH_SIZE = 200

NODE_PATTERN = re.compile(r"^(N\d+):([^\s]+)(?:\s+(.*))?$")
EDGE_PATTERN = re.compile(r"^(N\d+)\s*->\s*(N\d+)\s*:\s*([^\s]+)(?:\s+(.*))?$")
SAFE_IDENTIFIER_PATTERN = re.compile(r"[^0-9A-Za-z_]")
INTEGER_PATTERN = re.compile(r"^-?\d+$")
FLOAT_PATTERN = re.compile(r"^-?(?:\d+\.\d+|\d+\.\d*|\.\d+)$")
NEXT_KEY_PATTERN = re.compile(r"\s+[^\s:]+:")
RECORD_PREFIX_PATTERN = re.compile(r"^(?:N\d+:[^\s]+|N\d+\s*->\s*N\d+\s*:)")


@dataclass
class EntityTable:
    name: str
    original_name: str
    row_count: int = 0
    property_order: list[str] = field(default_factory=list)
    property_types: dict[str, str] = field(default_factory=dict)
    property_names: dict[str, str] = field(default_factory=dict)

    def register_row(self, type_updates: dict[str, str], original_names: dict[str, str]) -> None:
        self.row_count += 1
        for key, value_type in type_updates.items():
            if key not in self.property_order:
                self.property_order.append(key)
            self.property_types[key] = merge_types(self.property_types.get(key), value_type)
        self.property_names.update(original_names)


@dataclass
class MemoryMonitor:
    max_allowed_mb: float | None = None
    peak_seen_mb: float = 0.0

    def sample(self, context: str) -> None:
        current_mb = current_rss_mb()
        if current_mb > self.peak_seen_mb:
            self.peak_seen_mb = current_mb
        if self.max_allowed_mb is not None and current_mb > self.max_allowed_mb:
            raise MemoryError(
                f"RAM usage exceeded limit in {context}: {current_mb:.2f} MB > {self.max_allowed_mb:.2f} MB"
            )


def current_rss_mb() -> float:
    """Return resident memory for the current process in MB (Linux /proc based)."""
    with open("/proc/self/status", "r", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("VmRSS:"):
                kb = int(line.split()[1])
                return kb / 1024.0
    return 0.0


def sanitize_identifier(name: str) -> str:
    sanitized = SAFE_IDENTIFIER_PATTERN.sub("_", name.strip())
    if not sanitized:
        sanitized = "field"
    if sanitized[0].isdigit():
        sanitized = f"field_{sanitized}"
    return sanitized


def infer_type(value: str) -> str:
    lowered = value.lower()
    if lowered in {"true", "false"}:
        return "boolean"
    if INTEGER_PATTERN.fullmatch(value):
        return "integer"
    if FLOAT_PATTERN.fullmatch(value):
        return "float"
    return "string"


def merge_types(current: str | None, candidate: str) -> str:
    if current is None or current == candidate:
        return candidate
    if {current, candidate} <= {"integer", "float"}:
        return "float"
    return "string"


def parse_properties(raw_properties: str | None) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    if not raw_properties:
        return {}, {}, {}

    parsed: dict[str, str] = {}
    property_types: dict[str, str] = {}
    original_names: dict[str, str] = {}

    cursor = 0
    length = len(raw_properties)

    while cursor < length:
        while cursor < length and raw_properties[cursor].isspace():
            cursor += 1
        if cursor >= length:
            break

        key_start = cursor
        while cursor < length and raw_properties[cursor] != ":":
            if raw_properties[cursor].isspace():
                raise ValueError(f"Malformed property segment: {raw_properties[key_start:key_start + 120]}")
            cursor += 1

        if cursor >= length:
            raise ValueError(f"Malformed property segment: {raw_properties[key_start:key_start + 120]}")

        original_key = raw_properties[key_start:cursor]
        cursor += 1  # Skip ':'

        if cursor < length and raw_properties[cursor] == '"':
            cursor += 1
            value_start = cursor
            while cursor < length:
                char = raw_properties[cursor]
                if char == '"' and raw_properties[cursor - 1] != "\\":
                    break
                cursor += 1
            if cursor >= length:
                raise ValueError(f"Unterminated quoted value for key '{original_key}'")
            raw_value = raw_properties[value_start:cursor]
            cursor += 1
        else:
            next_key = NEXT_KEY_PATTERN.search(raw_properties, cursor)
            value_end = next_key.start() if next_key else length
            raw_value = raw_properties[cursor:value_end].strip()
            cursor = value_end

        sanitized_key = sanitize_identifier(original_key)
        parsed[sanitized_key] = raw_value
        property_types[sanitized_key] = infer_type(raw_value)
        original_names[sanitized_key] = original_key

    return parsed, property_types, original_names


def write_csv(file_path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    file_path.parent.mkdir(parents=True, exist_ok=True)
    with file_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in fieldnames})


def _quotes_unclosed(text: str) -> bool:
    """Return whether text ends inside a quote, honoring backslash parity."""
    in_quote = False
    backslashes = 0
    for char in text:
        if char == "\\":
            backslashes += 1
            continue
        if char == '"' and backslashes % 2 == 0:
            in_quote = not in_quote
        backslashes = 0
    return in_quote


def iter_qm_records(qm_file: Path):
    """Yield ``(logical_record, start_line, end_line)`` from physical QM lines.

    A record may span physical lines only while a quoted property is open.  A
    continuation is never classified by its first character (it may begin
    with ``N123``), and physical fragments are normalized with one space.
    """
    parts: list[str] = []
    start_line: int | None = None
    end_line = 0
    with qm_file.open(encoding="utf-8") as handle:
        for physical_line, raw_line in enumerate(handle, 1):
            end_line = physical_line
            fragment = raw_line.rstrip("\r\n")
            if not fragment.strip():
                if not parts:
                    continue
                # Blank physical lines inside a quoted record are separators,
                # not records; keep the logical value normalized.
                continue
            if start_line is None:
                start_line = physical_line
            parts.append(fragment.strip())
            logical = " ".join(parts)
            if _quotes_unclosed(logical):
                continue
            if not RECORD_PREFIX_PATTERN.match(logical):
                raise ValueError(
                    f"Unsupported QM syntax in {qm_file} at physical lines "
                    f"{start_line}-{physical_line}: {logical}"
                )
            yield logical, start_line, physical_line
            parts = []
            start_line = None
    if parts and start_line is not None:
        raise ValueError(
            f"Unterminated quoted QM record in {qm_file} at physical lines "
            f"{start_line}-{end_line}"
        )


def parse_qm_line(line: str, qm_file: Path, line_number: int | str) -> tuple[str, str, dict[str, str], dict[str, str], dict[str, str], str | None, str | None]:
    """Parse one QM record and return a normalized tuple for nodes/relationships."""
    node_match = NODE_PATTERN.match(line)
    if node_match:
        qm_id, label, raw_properties = node_match.groups()
        properties, property_types, property_names = parse_properties(raw_properties)
        return "node", label, properties, property_types, property_names, qm_id, None

    edge_match = EDGE_PATTERN.match(line)
    if edge_match:
        from_qm_id, to_qm_id, relationship_type, raw_properties = edge_match.groups()
        properties, property_types, property_names = parse_properties(raw_properties)
        relationship_props = {"from_qm_id": from_qm_id, "to_qm_id": to_qm_id, **properties}
        return "edge", relationship_type, relationship_props, property_types, property_names, from_qm_id, to_qm_id

    raise ValueError(f"Unsupported QM syntax in {qm_file} at line {line_number}: {line}")


def collect_schema(qm_file: Path, memory_monitor: MemoryMonitor) -> tuple[dict[str, EntityTable], dict[str, EntityTable]]:
    node_tables: dict[str, EntityTable] = {}
    edge_tables: dict[str, EntityTable] = {}

    for line, start_line, end_line in iter_qm_records(qm_file):
        if end_line % 100_000 == 0:
            memory_monitor.sample(f"schema pass line {end_line} of {qm_file.name}")

        line_number = start_line if start_line == end_line else f"{start_line}-{end_line}"
        kind, type_name, _, property_types, property_names, _, _ = parse_qm_line(
            line, qm_file, line_number
        )

        if kind == "node":
            label_key = sanitize_identifier(type_name)
            table = node_tables.setdefault(label_key, EntityTable(name=label_key, original_name=type_name))
            table.register_row(property_types, property_names)
        else:
            rel_key = sanitize_identifier(type_name)
            table = edge_tables.setdefault(rel_key, EntityTable(name=rel_key, original_name=type_name))
            table.register_row(property_types, property_names)

    memory_monitor.sample(f"schema pass end for {qm_file.name}")
    return node_tables, edge_tables


def stream_rows_to_csv(
    qm_file: Path,
    dataset_dir: Path,
    node_tables: dict[str, EntityTable],
    edge_tables: dict[str, EntityTable],
    memory_monitor: MemoryMonitor,
) -> None:
    node_handles: dict[str, object] = {}
    edge_handles: dict[str, object] = {}
    node_writers: dict[str, csv.DictWriter] = {}
    edge_writers: dict[str, csv.DictWriter] = {}

    try:
        for key, table in node_tables.items():
            path = dataset_dir / f"nodes_{table.name}.csv"
            handle = path.open("w", newline="", encoding="utf-8")
            node_handles[key] = handle
            fieldnames = ["qm_id", *table.property_order]
            writer = csv.DictWriter(handle, fieldnames=fieldnames, restval="")
            writer.writeheader()
            node_writers[key] = writer

        for key, table in edge_tables.items():
            path = dataset_dir / f"relationships_{table.name}.csv"
            handle = path.open("w", newline="", encoding="utf-8")
            edge_handles[key] = handle
            fieldnames = ["from_qm_id", "to_qm_id", *table.property_order]
            writer = csv.DictWriter(handle, fieldnames=fieldnames, restval="")
            writer.writeheader()
            edge_writers[key] = writer

        for line, start_line, end_line in iter_qm_records(qm_file):
            if end_line % 100_000 == 0:
                memory_monitor.sample(f"csv pass line {end_line} of {qm_file.name}")

            line_number = start_line if start_line == end_line else f"{start_line}-{end_line}"
            kind, type_name, properties, _, _, qm_id, _ = parse_qm_line(line, qm_file, line_number)

            if kind == "node":
                key = sanitize_identifier(type_name)
                row = {"qm_id": qm_id, **properties}
                node_writers[key].writerow(row)
            else:
                key = sanitize_identifier(type_name)
                edge_writers[key].writerow(properties)

        memory_monitor.sample(f"csv pass end for {qm_file.name}")
    finally:
        for handle in [*node_handles.values(), *edge_handles.values()]:
            handle.close()


def cypher_value_expression(column_name: str, value_type: str) -> str:
    access = f"row.{column_name}"
    if value_type == "integer":
        return f"CASE WHEN {access} = '' THEN NULL ELSE toInteger({access}) END"
    if value_type == "float":
        return f"CASE WHEN {access} = '' THEN NULL ELSE toFloat({access}) END"
    if value_type == "boolean":
        return (
            f"CASE {access} WHEN 'true' THEN true WHEN 'false' THEN false "
            f"WHEN 'True' THEN true WHEN 'False' THEN false ELSE NULL END"
        )
    return f"CASE WHEN {access} = '' THEN NULL ELSE {access} END"


def build_property_map(property_order: list[str], property_types: dict[str, str], include_qm_id: bool) -> str:
    lines: list[str] = []
    if include_qm_id:
        lines.append("qm_id: row.qm_id")
    for property_name in property_order:
        value_type = property_types[property_name]
        lines.append(f"`{property_name}`: {cypher_value_expression(property_name, value_type)}")
    return ",\n        ".join(lines)


def write_loader(
    dataset_dir: Path,
    dataset_name: str,
    node_tables: dict[str, EntityTable],
    edge_tables: dict[str, EntityTable],
    tx_batch_size: int,
) -> None:
    statements = [
        "CREATE CONSTRAINT entity_qm_id IF NOT EXISTS",
        "FOR (n:Entity) REQUIRE n.qm_id IS UNIQUE;",
        "",
    ]

    for label_key in sorted(node_tables):
        table = node_tables[label_key]
        property_map = build_property_map(table.property_order, table.property_types, include_qm_id=True)
        statements.extend(
            [
                "CALL {",
                f"    LOAD CSV WITH HEADERS FROM 'file:///{dataset_name}/nodes_{table.name}.csv' AS row",
                "    WITH row",
                "    WHERE row.qm_id IS NOT NULL AND row.qm_id <> ''",
                f"    CREATE (n:Entity:`{table.original_name}` {{",
                f"            {property_map}",
                "    })",
                f"}} IN TRANSACTIONS OF {tx_batch_size} ROWS;",
                "",
            ]
        )

    for rel_key in sorted(edge_tables):
        table = edge_tables[rel_key]
        relationship_properties = build_property_map(table.property_order, table.property_types, include_qm_id=False)
        statements.extend(
            [
                "CALL {",
                f"    LOAD CSV WITH HEADERS FROM 'file:///{dataset_name}/relationships_{table.name}.csv' AS row",
                "    WITH row",
                "    WHERE row.from_qm_id IS NOT NULL AND row.to_qm_id IS NOT NULL",
                "    MATCH (from:Entity {qm_id: row.from_qm_id})",
                "    MATCH (to:Entity {qm_id: row.to_qm_id})",
            ]
        )
        if relationship_properties:
            statements.extend(
                [
                    f"    CREATE (from)-[:`{table.original_name}` {{",
                    f"            {relationship_properties}",
                    "    }]->(to)",
                    f"}} IN TRANSACTIONS OF {tx_batch_size} ROWS;",
                    "",
                ]
            )
        else:
            statements.extend(
                [
                    f"    CREATE (from)-[:`{table.original_name}`]->(to)",
                    f"}} IN TRANSACTIONS OF {tx_batch_size} ROWS;",
                    "",
                ]
            )

    (dataset_dir / "load.cypher").write_text("\n".join(statements), encoding="utf-8")


def write_manifest(dataset_dir: Path, dataset_name: str, node_tables: dict[str, EntityTable], edge_tables: dict[str, EntityTable]) -> None:
    manifest = {
        "dataset": dataset_name,
        "nodes": {},
        "relationships": {},
    }

    for key, table in sorted(node_tables.items()):
        manifest["nodes"][key] = {
            "label": table.original_name,
            "file": f"nodes_{table.name}.csv",
            "properties": [
                {
                    "name": property_name,
                    "original_name": table.property_names.get(property_name, property_name),
                    "type": table.property_types[property_name],
                }
                for property_name in table.property_order
            ],
        }

    for key, table in sorted(edge_tables.items()):
        manifest["relationships"][key] = {
            "type": table.original_name,
            "file": f"relationships_{table.name}.csv",
            "properties": [
                {
                    "name": property_name,
                    "original_name": table.property_names.get(property_name, property_name),
                    "type": table.property_types[property_name],
                }
                for property_name in table.property_order
            ],
        }

    (dataset_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def convert_qm_file(
    qm_file: Path,
    output_dir: Path,
    memory_monitor: MemoryMonitor,
    tx_batch_size: int,
) -> Path:
    dataset_name = qm_file.stem
    dataset_dir = output_dir / dataset_name
    dataset_dir.mkdir(parents=True, exist_ok=True)

    node_tables, edge_tables = collect_schema(qm_file, memory_monitor)
    stream_rows_to_csv(qm_file, dataset_dir, node_tables, edge_tables, memory_monitor)

    write_loader(dataset_dir, dataset_name, node_tables, edge_tables, tx_batch_size)
    write_manifest(dataset_dir, dataset_name, node_tables, edge_tables)
    return dataset_dir


def convert_all(
    input_dir: Path,
    output_dir: Path,
    datasets: set[str] | None,
    max_ram_mb: float | None,
    tx_batch_size: int,
) -> tuple[list[Path], float]:
    qm_files = sorted(path for path in input_dir.glob("*.qm") if not datasets or path.stem in datasets)
    if not qm_files:
        raise FileNotFoundError(f"No .qm files found in {input_dir}")

    output_dir.mkdir(parents=True, exist_ok=True)
    memory_monitor = MemoryMonitor(max_allowed_mb=max_ram_mb)
    converted = [convert_qm_file(qm_file, output_dir, memory_monitor, tx_batch_size) for qm_file in qm_files]
    memory_monitor.sample("conversion complete")
    return converted, memory_monitor.peak_seen_mb


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Convert MillenniumDB .qm files into Neo4j CSV bundles.")
    parser.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT_DIR, help="Directory containing .qm files.")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR, help="Directory where Neo4j CSV bundles will be written.")
    parser.add_argument(
        "--datasets",
        nargs="*",
        help="Optional dataset names to convert, for example: ldbc01 ldbc10.",
    )
    parser.add_argument(
        "--max-ram-mb",
        type=float,
        default=None,
        help="Optional hard RAM limit for this process in MB. Conversion fails if current RSS exceeds this value.",
    )
    parser.add_argument(
        "--tx-batch-size",
        type=int,
        default=DEFAULT_TX_BATCH_SIZE,
        help="Rows per transaction in generated load.cypher statements.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    dataset_filter = set(args.datasets) if args.datasets else None
    converted, peak_ram_mb = convert_all(
        args.input_dir,
        args.output_dir,
        dataset_filter,
        args.max_ram_mb,
        args.tx_batch_size,
    )
    print(f"Converted {len(converted)} dataset(s) into {args.output_dir}")
    for dataset_dir in converted:
        print(dataset_dir)
    print(f"Peak RSS observed: {peak_ram_mb:.2f} MB")


if __name__ == "__main__":
    main()