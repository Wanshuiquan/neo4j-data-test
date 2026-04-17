import argparse
import csv
import json
import re
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_IMPORT_ROOT = ROOT_DIR / "neo4j" / "import"
RESERVED_COLUMNS = {"_id", "_labels", "_start", "_end", "_type"}


@dataclass
class TypeTracker:
    seen_non_empty: bool = False
    is_int: bool = True
    is_float: bool = True
    is_bool: bool = True

    def update(self, value: str) -> None:
        text = value.strip()
        if not text:
            return
        self.seen_non_empty = True

        if text.lower() not in {"true", "false"}:
            self.is_bool = False

        if not re.fullmatch(r"[+-]?\d+", text):
            self.is_int = False

        try:
            float(text)
        except ValueError:
            self.is_float = False

    def resolved(self) -> str:
        if not self.seen_non_empty:
            return "string"
        if self.is_bool:
            return "boolean"
        if self.is_int:
            return "integer"
        if self.is_float:
            return "float"
        return "string"


def sanitize_name(name: str) -> str:
    sanitized = re.sub(r"[^0-9A-Za-z_]+", "_", name.strip())
    sanitized = re.sub(r"_+", "_", sanitized).strip("_")
    if not sanitized:
        sanitized = "field"
    if sanitized[0].isdigit():
        sanitized = f"field_{sanitized}"
    return sanitized


def unique_headers(header: list[str]) -> list[str]:
    counts: dict[str, int] = {}
    unique: list[str] = []
    for name in header:
        count = counts.get(name, 0) + 1
        counts[name] = count
        if count == 1:
            unique.append(name)
        else:
            unique.append(f"{name}_{count}")
    return unique


def normalize_label(raw_label: str) -> str:
    labels = [part for part in raw_label.split(":") if part]
    return ":".join(labels)


def bundle_key_from_label(label: str) -> str:
    return sanitize_name(label.replace(":", "_"))


def bundle_key_from_type(rel_type: str) -> str:
    return sanitize_name(rel_type)


def iter_rows(source_csv: Path):
    with source_csv.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        header = unique_headers(next(reader))
        for row in reader:
            if len(row) < len(header):
                row = row + [""] * (len(header) - len(row))
            elif len(row) > len(header):
                row = row[: len(header)]
            yield dict(zip(header, row))


def analyze_export(source_csv: Path) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]], dict[str, str], dict[str, str]]:
    node_groups: dict[str, OrderedDict[str, TypeTracker]] = {}
    rel_groups: dict[str, OrderedDict[str, TypeTracker]] = {}
    node_labels: dict[str, str] = {}
    rel_types: dict[str, str] = {}

    for row in iter_rows(source_csv):
        rel_type = (row.get("_type") or "").strip()
        raw_labels = (row.get("_labels") or "").strip()

        if rel_type:
            group_key = bundle_key_from_type(rel_type)
            rel_types[group_key] = rel_type
            tracker_map = rel_groups.setdefault(group_key, OrderedDict())
        elif raw_labels:
            label = normalize_label(raw_labels)
            group_key = bundle_key_from_label(label)
            node_labels[group_key] = label
            tracker_map = node_groups.setdefault(group_key, OrderedDict())
        else:
            continue

        for key, value in row.items():
            if key in RESERVED_COLUMNS or not value.strip():
                continue
            if key not in tracker_map:
                tracker_map[key] = TypeTracker()
            tracker_map[key].update(value)

    node_schema = {
        group_key: {prop: tracker.resolved() for prop, tracker in trackers.items()}
        for group_key, trackers in node_groups.items()
    }
    rel_schema = {
        group_key: {prop: tracker.resolved() for prop, tracker in trackers.items()}
        for group_key, trackers in rel_groups.items()
    }
    return node_schema, rel_schema, node_labels, rel_types


def write_bundle(source_csv: Path, dataset_dir: Path) -> None:
    node_schema, rel_schema, node_labels, rel_types = analyze_export(source_csv)
    dataset_dir.mkdir(parents=True, exist_ok=True)

    node_writers: dict[str, tuple[csv.DictWriter, object]] = {}
    rel_writers: dict[str, tuple[csv.DictWriter, object]] = {}

    try:
        for group_key, props in node_schema.items():
            path = dataset_dir / f"nodes_{group_key}.csv"
            handle = path.open("w", encoding="utf-8", newline="")
            fieldnames = ["qm_id", *props.keys()]
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            node_writers[group_key] = (writer, handle)

        for group_key, props in rel_schema.items():
            path = dataset_dir / f"relationships_{group_key}.csv"
            handle = path.open("w", encoding="utf-8", newline="")
            fieldnames = ["from_qm_id", "to_qm_id", *props.keys()]
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            rel_writers[group_key] = (writer, handle)

        for row in iter_rows(source_csv):
            rel_type = (row.get("_type") or "").strip()
            raw_labels = (row.get("_labels") or "").strip()

            if rel_type:
                group_key = bundle_key_from_type(rel_type)
                props = rel_schema[group_key]
                writer, _handle = rel_writers[group_key]
                out_row = {
                    "from_qm_id": (row.get("_start") or "").strip(),
                    "to_qm_id": (row.get("_end") or "").strip(),
                }
                for prop in props:
                    out_row[prop] = row.get(prop, "")
                writer.writerow(out_row)
            elif raw_labels:
                label = normalize_label(raw_labels)
                group_key = bundle_key_from_label(label)
                props = node_schema[group_key]
                writer, _handle = node_writers[group_key]
                out_row = {"qm_id": (row.get("_id") or "").strip()}
                for prop in props:
                    out_row[prop] = row.get(prop, "")
                writer.writerow(out_row)
    finally:
        for _writer, handle in [*node_writers.values(), *rel_writers.values()]:
            handle.close()

    manifest = {
        "dataset": dataset_dir.name,
        "nodes": {},
        "relationships": {},
    }

    for group_key, props in node_schema.items():
        manifest["nodes"][group_key] = {
            "label": node_labels[group_key],
            "file": f"nodes_{group_key}.csv",
            "properties": [
                {"name": sanitize_name(prop), "original_name": prop, "type": prop_type}
                if sanitize_name(prop) != prop
                else {"name": prop, "original_name": prop, "type": prop_type}
                for prop, prop_type in props.items()
            ],
        }

    for group_key, props in rel_schema.items():
        manifest["relationships"][group_key] = {
            "type": rel_types[group_key],
            "file": f"relationships_{group_key}.csv",
            "properties": [
                {"name": sanitize_name(prop), "original_name": prop, "type": prop_type}
                if sanitize_name(prop) != prop
                else {"name": prop, "original_name": prop, "type": prop_type}
                for prop, prop_type in props.items()
            ],
        }

    (dataset_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    load_lines = []
    for node_info in manifest["nodes"].values():
        prop_names = [prop["name"] for prop in node_info["properties"]]
        assignments = ", ".join([f"n.{name} = row.{name}" for name in prop_names])
        load_lines.extend(
            [
                f"LOAD CSV WITH HEADERS FROM 'file:///import/{dataset_dir.name}/{node_info['file']}' AS row",
                f"CREATE (n:{node_info['label']} {{qm_id: row.qm_id}})",
                f"SET {assignments};" if assignments else ";",
                "",
            ]
        )
    for rel_info in manifest["relationships"].values():
        prop_names = [prop["name"] for prop in rel_info["properties"]]
        assignments = ", ".join([f"r.{name} = row.{name}" for name in prop_names])
        load_lines.extend(
            [
                f"LOAD CSV WITH HEADERS FROM 'file:///import/{dataset_dir.name}/{rel_info['file']}' AS row",
                "MATCH (a {qm_id: row.from_qm_id}), (b {qm_id: row.to_qm_id})",
                f"CREATE (a)-[r:{rel_info['type']}]->(b)",
                f"SET {assignments};" if assignments else ";",
                "",
            ]
        )
    (dataset_dir / "load.cypher").write_text("\n".join(load_lines), encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Convert a mixed Neo4j export CSV into a neo4j/import dataset bundle.")
    parser.add_argument("dataset", help="Dataset name for the generated bundle.")
    parser.add_argument("source_csv", type=Path, help="Path to the mixed Neo4j export CSV.")
    parser.add_argument("--import-root", type=Path, default=DEFAULT_IMPORT_ROOT, help="Root directory for generated import bundles.")
    parser.add_argument("--force", action="store_true", help="Overwrite an existing dataset bundle.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    dataset_dir = args.import_root / args.dataset
    if dataset_dir.exists() and not args.force:
        raise FileExistsError(f"Dataset bundle already exists: {dataset_dir}")
    if dataset_dir.exists() and args.force:
        for path in sorted(dataset_dir.glob("**/*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        dataset_dir.rmdir()

    write_bundle(args.source_csv, dataset_dir)
    print(f"Generated import bundle at {dataset_dir}")


if __name__ == "__main__":
    main()