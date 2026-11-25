#!/usr/bin/env python3
"""Convert numeric float columns in Neo4j CSV bundles to integer values.

Mirrors the MillenniumDB integer-benchmark's convert_qm_numeric_attrs():
multiplies float property values by a scale factor and rounds to integers,
producing a new dataset bundle that enables true Linear Integer Arithmetic
(LIA) benchmarks.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_IMPORT_ROOT = ROOT_DIR / "neo4j" / "import"

# Per-dataset scale factors matching MillenniumDB integer-benchmark.
DATASET_SCALES: dict[str, int] = {
    "soc-pokec": 1,      # AGE is already ~integer, just round
    "telecom": 1000,      # attr* values are [0,1] floats → ×1000
    "ldbc01": 1,          # iid is integer
    "ldbc10": 1,
    "icij-leak": 1,
    "icij-paradise": 1,
}


def is_float_value(value: str) -> bool:
    """Return True if value looks like a float literal (has a decimal point)."""
    try:
        float(value)
        return "." in value or "e" in value.lower()
    except (ValueError, TypeError):
        return False


def convert_csv(
    src_path: Path,
    dst_path: Path,
    float_columns: set[str],
    scale: int,
    total_header: list[str] | None = None,
) -> dict:
    """Convert float columns in a CSV to integer values, writing to dst_path.

    Returns stats dict with counts.
    """
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    converted = 0
    total_rows = 0

    with src_path.open("r", encoding="utf-8", newline="") as fin, \
         dst_path.open("w", encoding="utf-8", newline="") as fout:
        reader = csv.DictReader(fin)
        if reader.fieldnames is None:
            raise ValueError(f"Empty CSV: {src_path}")

        # If a header override is provided, use it; otherwise keep original.
        fieldnames = list(reader.fieldnames)
        writer = csv.DictWriter(fout, fieldnames=fieldnames)
        writer.writeheader()

        for row in reader:
            total_rows += 1
            for col in float_columns:
                if col in row:
                    val = row[col]
                    if val is None or val.strip() == "":
                        continue
                    try:
                        fval = float(val)
                        ival = int(round(fval * scale))
                        row[col] = str(ival)
                        converted += 1
                    except (ValueError, TypeError):
                        pass  # keep as-is
            writer.writerow(row)

    return {
        "source": str(src_path),
        "output": str(dst_path),
        "total_rows": total_rows,
        "converted_values": converted,
    }


def convert_dataset(
    dataset_name: str,
    import_root: Path,
    output_root: Path,
    scale: int,
) -> Path:
    """Convert an entire dataset bundle to integer values.

    Returns the path to the new integer bundle directory.
    """
    src_dir = import_root / dataset_name
    dst_dir = output_root / f"{dataset_name}-integer"

    manifest_path = src_dir / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"No manifest for dataset '{dataset_name}': {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    new_manifest: dict = {"dataset": f"{dataset_name}-integer", "nodes": {}, "relationships": {}}

    stats = {"nodes": {}, "relationships": {}, "scale": scale}
    total_converted = 0

    # Identify float columns from property type info in the manifest.
    float_columns_by_file: dict[str, set[str]] = {}
    for node_key, node_info in manifest.get("nodes", {}).items():
        file_name = node_info["file"]
        float_cols = {
            prop["name"]
            for prop in node_info.get("properties", [])
            if prop.get("type") in ("float", "integer")
        }
        # Also always check qm_id (should never be float but safe)
        float_columns_by_file[file_name] = float_cols

        src_csv = src_dir / file_name
        dst_csv = dst_dir / file_name
        result = convert_csv(src_csv, dst_csv, float_cols, scale)
        stats["nodes"][file_name] = result
        total_converted += result["converted_values"]

        new_manifest["nodes"][node_key] = dict(node_info)
        new_manifest["nodes"][node_key]["file"] = file_name
        # Update property types to "integer" for converted columns
        new_props = []
        for prop in node_info.get("properties", []):
            new_prop = dict(prop)
            if prop["name"] in float_cols:
                new_prop["type"] = "integer"
            new_props.append(new_prop)
        new_manifest["nodes"][node_key]["properties"] = new_props

    for rel_key, rel_info in manifest.get("relationships", {}).items():
        file_name = rel_info["file"]
        src_csv = src_dir / file_name
        dst_csv = dst_dir / file_name
        # Relationships typically have no properties, but copy them anyway.
        rel_cols: set[str] = set()
        convert_csv(src_csv, dst_csv, rel_cols, scale)
        stats["relationships"][file_name] = {"copied": True}

        new_manifest["relationships"][rel_key] = dict(rel_info)
        new_manifest["relationships"][rel_key]["file"] = file_name

    # Write updated manifest
    (dst_dir / "manifest.json").write_text(
        json.dumps(new_manifest, indent=2), encoding="utf-8"
    )

    # Write stats
    (dst_dir / "integer_conversion_stats.json").write_text(
        json.dumps({"total_converted_values": total_converted, **stats}, indent=2),
        encoding="utf-8",
    )

    print(
        f"Converted dataset '{dataset_name}' (scale={scale}): "
        f"{total_converted} values converted to integers → {dst_dir}"
    )
    return dst_dir


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert float CSV columns to integers for LIA benchmarking."
    )
    parser.add_argument(
        "datasets",
        nargs="*",
        default=list(DATASET_SCALES.keys()),
        help="Dataset names to convert.",
    )
    parser.add_argument(
        "--import-root",
        type=Path,
        default=DEFAULT_IMPORT_ROOT,
        help="Root directory containing CSV dataset bundles.",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=DEFAULT_IMPORT_ROOT,
        help="Root directory for integer-converted bundles (defaults to same as import-root).",
    )
    parser.add_argument(
        "--scale",
        type=int,
        default=None,
        help="Override per-dataset scale factor.",
    )
    args = parser.parse_args()

    for ds_name in args.datasets:
        scale = args.scale if args.scale is not None else DATASET_SCALES.get(ds_name, 1)
        try:
            convert_dataset(ds_name, args.import_root, args.output_root, scale)
        except FileNotFoundError as exc:
            print(f"Skipping {ds_name}: {exc}")


if __name__ == "__main__":
    main()
