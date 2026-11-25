"""Apply a Spanner Omni schema using the official Python Admin API."""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any


def split_ddl(text: str) -> list[str]:
    """Split this generated schema into non-empty semicolon-terminated DDLs."""
    return [statement.strip() for statement in text.split(";") if statement.strip()]


def apply_schema(schema: Path, database: str, *, endpoint: str = "127.0.0.1:15000", project: str = "default", instance: str = "default", timeout: float = 600, client: Any | None = None) -> list[str]:
    statements = split_ddl(schema.read_text(encoding="utf-8"))
    if not statements:
        raise ValueError(f"Schema is empty: {schema}")
    owns_client = client is None
    if client is None:
        try:
            from google.cloud import spanner
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("google-cloud-spanner>=3.65 is required") from exc
        client = spanner.Client(project=project, experimental_host=endpoint, use_plain_text=True, instance_type="omni")
    try:
        db = client.instance(instance).database(database)
        operation = db.update_ddl(statements)
        operation.result(timeout=timeout)
    finally:
        if owns_client and callable(getattr(client, "close", None)):
            client.close()
    return statements


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--schema", type=Path, required=True)
    parser.add_argument("--database", required=True)
    parser.add_argument("--endpoint", default="127.0.0.1:15000")
    parser.add_argument("--project", default="default")
    parser.add_argument("--instance", default="default")
    parser.add_argument("--timeout", type=float, default=600)
    args = parser.parse_args()
    print({"database": args.database, "statements": len(apply_schema(args.schema, args.database, endpoint=args.endpoint, project=args.project, instance=args.instance, timeout=args.timeout))})


if __name__ == "__main__":
    main()
