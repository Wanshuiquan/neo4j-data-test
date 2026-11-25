"""Create a native Spanner Omni CSV import bundle from normalized DuckDB data."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import duckdb


def _sql_string(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def _file_uri(path: Path, prefix: str | None = None) -> str:
    """Return the URI form required by the Omni native CSV importer."""
    if prefix:
        return prefix.rstrip("/") + "/" + path.name
    return path.resolve().as_uri()


def prepare(database: Path, output: Path, numeric_mode: str, file_prefix: str | None = None, dataset: str | None = None, target_database: str | None = None, shard_rows: int | None = None) -> dict[str, object]:
    output.mkdir(parents=True, exist_ok=False)
    nodes_csv = output / "cpq_nodes.csv"
    edges_csv = output / "cpq_edges.csv"
    number_type = "INT64" if numeric_mode == "INT" else "FLOAT64"
    with duckdb.connect(str(database), read_only=True) as con:
        node_count = int(con.execute("SELECT count(*) FROM cpq_nodes").fetchone()[0])
        edge_count = int(con.execute("SELECT count(*) FROM cpq_edges").fetchone()[0])
        label_counts = {str(k): int(v) for k, v in con.execute("SELECT lower(trim(labels, '|')), count(*) FROM cpq_nodes GROUP BY 1 ORDER BY 1").fetchall()}
        kind_counts = {str(k).lower(): int(v) for k, v in con.execute("SELECT lower(kind), count(*) FROM cpq_edges GROUP BY 1 ORDER BY 1").fetchall()}
        source_provenance = {str(k): str(v) for k, v in con.execute("SELECT key, value FROM cpq_metadata").fetchall()} if "cpq_metadata" in [r[0] for r in con.execute("SHOW TABLES").fetchall()] else {}
        if shard_rows is not None and shard_rows <= 0:
            raise ValueError("shard_rows must be positive")
        if not node_count or not edge_count:
            raise ValueError(f"Cannot prepare empty graph: nodes={node_count}, edges={edge_count}")
        if shard_rows:
            nodes_dir = output / "nodes"
            edges_dir = output / "edges"
            nodes_dir.mkdir()
            edges_dir.mkdir()
            nodes_csv = nodes_dir / "cpq_nodes-000000.csv"
            edges_csv = edges_dir / "cpq_edges-000000.csv"
            def shard_copy(table: str, columns: str, order_col: str, directory: Path, prefix: str, total: int) -> list[Path]:
                paths: list[Path] = []
                for offset in range(0, total, shard_rows):
                    path = directory / f"{prefix}-{offset // shard_rows:06d}.csv"
                    con.execute(f"COPY (SELECT {columns} FROM {table} ORDER BY {order_col} LIMIT {shard_rows} OFFSET {offset}) TO {_sql_string(path)} (FORMAT CSV, HEADER FALSE, NULL '\\N')")
                    paths.append(path)
                return paths
            node_paths = shard_copy("cpq_nodes", "id, qm_id, lower(trim(labels, '|')), x, y", "id", nodes_dir, "cpq_nodes", node_count)
            edge_paths = shard_copy("cpq_edges", "src, dst, id, lower(kind)", "id", edges_dir, "cpq_edges", edge_count)
            nodes_csv, edges_csv = node_paths[0], edge_paths[0]
        else:
            con.execute(
                f"COPY (SELECT id, qm_id, lower(trim(labels, '|')), x, y FROM cpq_nodes ORDER BY id) "
                f"TO {_sql_string(nodes_csv)} (FORMAT CSV, HEADER FALSE, NULL '\\N')"
            )
            con.execute(
                f"COPY (SELECT src, dst, id, lower(kind) FROM cpq_edges ORDER BY id) "
                f"TO {_sql_string(edges_csv)} (FORMAT CSV, HEADER FALSE, NULL '\\N')"
            )
            node_paths, edge_paths = [nodes_csv], [edges_csv]

    schema = f"""CREATE TABLE cpq_nodes (
  id INT64 NOT NULL,
  qm_id STRING(MAX) NOT NULL,
  label STRING(MAX) NOT NULL,
  x {number_type},
  y {number_type}
) PRIMARY KEY (id);

CREATE UNIQUE INDEX cpq_nodes_by_qm_id ON cpq_nodes(qm_id);

CREATE TABLE cpq_edges (
  edge_id INT64 NOT NULL,
  src INT64 NOT NULL,
  dst INT64 NOT NULL,
  kind STRING(MAX) NOT NULL,
  CONSTRAINT cpq_edges_src_fk FOREIGN KEY (src) REFERENCES cpq_nodes (id),
  CONSTRAINT cpq_edges_dst_fk FOREIGN KEY (dst) REFERENCES cpq_nodes (id)
) PRIMARY KEY (src, dst, edge_id);

CREATE INDEX cpq_edges_by_src ON cpq_edges(src);
CREATE INDEX cpq_edges_by_dst ON cpq_edges(dst);

CREATE PROPERTY GRAPH cpq_graph
  NODE TABLES (cpq_nodes PROPERTIES ALL COLUMNS DYNAMIC LABEL (label))
  EDGE TABLES (
    cpq_edges
      SOURCE KEY (src) REFERENCES cpq_nodes (id)
      DESTINATION KEY (dst) REFERENCES cpq_nodes (id)
      PROPERTIES ALL COLUMNS DYNAMIC LABEL (kind)
  );
"""
    (output / "schema.sql").write_text(schema, encoding="utf-8")
    node_patterns = [_file_uri(path, file_prefix) for path in node_paths]
    edge_patterns = [_file_uri(path, file_prefix) for path in edge_paths]
    manifest = {
        "tables": [
            {
                "table_name": "cpq_nodes",
                "file_patterns": node_patterns,
                "columns": [
                    {"column_name": "id", "type_name": "INT64"},
                    {"column_name": "qm_id", "type_name": "STRING(MAX)"},
                    {"column_name": "label", "type_name": "STRING(MAX)"},
                    {"column_name": "x", "type_name": number_type},
                    {"column_name": "y", "type_name": number_type},
                ],
            },
            {
                "table_name": "cpq_edges",
                "file_patterns": edge_patterns,
                "columns": [
                    {"column_name": "src", "type_name": "INT64"},
                    {"column_name": "dst", "type_name": "INT64"},
                    {"column_name": "edge_id", "type_name": "INT64"},
                    {"column_name": "kind", "type_name": "STRING(MAX)"},
                ],
            },
        ],
        "dialect": "GOOGLE_STANDARD_SQL",
    }
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (output / "csv-export.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    if shard_rows:
        def write_manifest(directory: Path, paths: list[Path], table_manifest: dict[str, object]) -> None:
            shard_manifest = dict(table_manifest)
            shard_manifest["file_patterns"] = [path.name for path in paths]
            payload = {"tables": [shard_manifest], "dialect": "GOOGLE_STANDARD_SQL"}
            (directory / "csv-export.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        write_manifest(output / "nodes", node_paths, manifest["tables"][0])
        write_manifest(output / "edges", edge_paths, manifest["tables"][1])
    metadata = {
        "source_database": str(database.resolve()),
        "numeric_mode": numeric_mode,
        "dataset": dataset,
        "target_database": target_database,
        "nodes": node_count,
        "edges": edge_count,
        "label_counts": label_counts,
        "kind_counts": kind_counts,
        "source_provenance": source_provenance,
        "schema": "schema.sql",
        "manifest": "manifest.json",
        "database": "cpq",
        "native_import": {"mode": "csv", "manifest_uri": _file_uri(output / "manifest.json", file_prefix), "node_manifest_uri": _file_uri(output / "nodes" / "csv-export.json", file_prefix) if shard_rows else _file_uri(output / "manifest.json", file_prefix), "edge_manifest_uri": _file_uri(output / "edges" / "csv-export.json", file_prefix) if shard_rows else _file_uri(output / "manifest.json", file_prefix), "schema": "schema.sql", "shard_rows": shard_rows, "node_shards": len(node_paths), "edge_shards": len(edge_paths)},
    }
    (output / "metadata.json").write_text(
        json.dumps(metadata, indent=2) + "\n", encoding="utf-8"
    )
    return metadata


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--numeric-mode", choices=("REAL", "INT"), required=True)
    parser.add_argument("--file-prefix", help="URI directory visible to the native importer")
    parser.add_argument("--dataset")
    parser.add_argument("--target-database")
    parser.add_argument("--shard-rows", type=int, help="Deterministically split node/edge CSV files into this many rows per shard")
    args = parser.parse_args()
    print(json.dumps(prepare(args.database, args.output, args.numeric_mode, args.file_prefix, args.dataset, args.target_database, args.shard_rows), indent=2))


if __name__ == "__main__":
    main()
