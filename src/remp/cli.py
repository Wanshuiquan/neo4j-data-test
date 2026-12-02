"""Unified `test/agree` generator adapter and inspection CLI for the REMP compiler.

Protocol mode (`--protocol`):
  Reads one JSON request from stdin following `test/agree/adapters.py`:
    {"source_query": "...", "target": "cypher|sqlpgq|gql", ...}
  Rejects any forbidden oracle fields (`expected`, `expected_csv`, `mdb_result`,
  `millennium_result`, `oracle`) loudly to stderr with non-zero exit code.
  Reads ONLY `source_query` and `target` (never branches on `case_id`, `query_path`,
  or `graph_path`), compiles via the unified REMP AST/IR backend, and writes one
  JSON object to stdout:
    - cypher: {"query": ..., "params": ...}
    - sqlpgq: {"query": ..., "setup_sql": ..., "params": ...}
    - gql:    {"query": ..., "params": ...}

Inspection mode (`--target cypher|sqlpgq|gql [--query-file PATH | --query TEXT]`):
  Prints the translated query and full compiler metadata (`strategy`,
  `equivalence_class`, `bounded_max_hops`, `columns`, `caveats`) as JSON.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Literal, Mapping

# Allow direct script execution (`python /path/to/src/remp/cli.py --protocol`) without PYTHONPATH.
# Remove the package directory (`.../src/remp`) from sys.path first so `remp/ast.py`
# never shadows Python's stdlib `ast` module.
_PKG_DIR = str(Path(__file__).resolve().parent)
_SRC_ROOT = str(Path(__file__).resolve().parents[1])
sys.path[:] = [p for p in sys.path if p != _PKG_DIR]
if _SRC_ROOT not in sys.path:
    sys.path.insert(0, _SRC_ROOT)

from remp.cypher import CypherTranslation, translate_to_cypher
from remp.gql import GqlDialect, GqlTranslation, compile_gql
from remp.sqlpgq import SqlPgqTranslation, compile_sqlpgq


_FORBIDDEN_ORACLE_FIELDS = frozenset({
    "expected",
    "expected_csv",
    "mdb_result",
    "millennium_result",
    "oracle",
})

TargetName = Literal["cypher", "sqlpgq", "gql"]


class GeneratorProtocolError(ValueError):
    """Raised when a `test/agree` generator request violates the protocol contract."""


def resolve_gql_dialect(explicit: str | None = None) -> GqlDialect:
    raw = (explicit or os.environ.get("AGREE_GQL_DIALECT") or "spanner").strip().lower()
    if raw not in ("spanner", "iso_gql"):
        raise GeneratorProtocolError(
            f"Unsupported GQL dialect {raw!r}; expected 'spanner' or 'iso_gql'"
        )
    return raw  # type: ignore[return-value]


def generate_for_target(
    source_query: str,
    target: str,
    *,
    gql_dialect: GqlDialect = "spanner",
    max_hops: int = 100,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Compile `source_query` for `target` and return `(protocol_output, metadata)`."""
    if not isinstance(source_query, str) or not source_query.strip():
        raise GeneratorProtocolError("source_query must be a non-empty string")
    if target == "cypher":
        res: CypherTranslation = translate_to_cypher(source_query)
        proto = {"query": res.query, "params": dict(res.params)}
        meta = {
            "target": "cypher",
            "strategy": res.strategy,
            "equivalence_class": res.equivalence_class,
            "bounded_max_hops": None,
            "columns": list(res.columns),
            "caveats": list(res.caveats),
        }
        return proto, meta

    if target == "sqlpgq":
        res_sql: SqlPgqTranslation = compile_sqlpgq(source_query)
        proto = {
            "query": res_sql.query,
            "setup_sql": res_sql.setup_sql,
            "params": dict(res_sql.params),
        }
        meta = {
            "target": "sqlpgq",
            "strategy": res_sql.strategy,
            "equivalence_class": res_sql.equivalence_class,
            "numeric_contract": res_sql.numeric_contract,
            "bounded_max_hops": None,
            "columns": list(res_sql.columns),
            "caveats": list(res_sql.caveats),
        }
        return proto, meta

    if target == "gql":
        res_gql: GqlTranslation = compile_gql(
            source_query,
            dialect=gql_dialect,
            max_hops=max_hops,
        )
        proto = {"query": res_gql.query, "params": dict(res_gql.params)}
        meta = {
            "target": "gql",
            "dialect": res_gql.dialect,
            "strategy": res_gql.strategy,
            "equivalence_class": res_gql.equivalence_class,
            "bounded_max_hops": res_gql.bounded_max_hops,
            "columns": list(res_gql.columns),
            "caveats": list(res_gql.caveats),
        }
        return proto, meta

    raise GeneratorProtocolError(
        f"Unsupported target {target!r}; expected one of 'cypher', 'sqlpgq', 'gql'"
    )


def handle_protocol_payload(
    payload: Mapping[str, Any],
    *,
    gql_dialect: GqlDialect = "spanner",
    max_hops: int = 100,
) -> dict[str, Any]:
    """Validate and dispatch a single `test/agree` generator protocol JSON object.

    Reads ONLY `source_query` and `target`; rejects any forbidden oracle fields.
    """
    if not isinstance(payload, Mapping):
        raise GeneratorProtocolError("generator payload must be a JSON object")
    bad = sorted(_FORBIDDEN_ORACLE_FIELDS.intersection(payload.keys()))
    if bad:
        raise GeneratorProtocolError("forbidden oracle fields: " + ", ".join(bad))
    source_query = payload.get("source_query")
    target = payload.get("target")
    if not isinstance(source_query, str) or not source_query.strip():
        raise GeneratorProtocolError("missing non-empty 'source_query'")
    if not isinstance(target, str) or not target.strip():
        raise GeneratorProtocolError("missing non-empty 'target'")
    proto, _ = generate_for_target(
        source_query,
        target.strip().lower(),
        gql_dialect=gql_dialect,
        max_hops=max_hops,
    )
    return proto


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Unified REMP -> Cypher / SQL-PGQ / GQL compiler CLI & test/agree generator."
    )
    parser.add_argument(
        "--protocol",
        action="store_true",
        help="Speak the test/agree generator stdin/stdout JSON protocol.",
    )
    parser.add_argument(
        "--gql-dialect",
        choices=("spanner", "iso_gql"),
        default=None,
        help="GQL dialect (default: $AGREE_GQL_DIALECT or 'spanner').",
    )
    parser.add_argument(
        "--max-hops",
        type=int,
        default=100,
        help="Bounded hop cap for Spanner GQL unbounded patterns (default: 100).",
    )
    parser.add_argument(
        "--target",
        choices=("cypher", "sqlpgq", "gql"),
        default=None,
        help="Target language for inspection mode.",
    )
    parser.add_argument(
        "--query-file",
        type=Path,
        default=None,
        help="Path to an .mql source query file (inspection mode).",
    )
    parser.add_argument(
        "--query",
        type=str,
        default=None,
        help="Inline MQL source query text (inspection mode).",
    )
    args = parser.parse_args(argv)

    try:
        dialect = resolve_gql_dialect(args.gql_dialect)
        if args.protocol:
            raw = sys.stdin.read()
            if not raw.strip():
                raise GeneratorProtocolError("expected JSON request payload on stdin")
            payload = json.loads(raw)
            out = handle_protocol_payload(
                payload,
                gql_dialect=dialect,
                max_hops=args.max_hops,
            )
            sys.stdout.write(json.dumps(out, ensure_ascii=False, allow_nan=False) + "\n")
            sys.stdout.flush()
            return 0

        if not args.target:
            parser.error("specify --protocol or --target {cypher,sqlpgq,gql}")
        if args.query_file is not None:
            source_query = args.query_file.read_text(encoding="utf-8")
        elif args.query is not None:
            source_query = args.query
        else:
            source_query = sys.stdin.read()
        proto, meta = generate_for_target(
            source_query,
            args.target,
            gql_dialect=dialect,
            max_hops=args.max_hops,
        )
        inspection = dict(meta)
        inspection.update(proto)
        sys.stdout.write(json.dumps(inspection, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        sys.stdout.flush()
        return 0
    except GeneratorProtocolError as exc:
        print(f"remp.cli protocol error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"remp.cli error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


__all__ = [
    "GeneratorProtocolError",
    "TargetName",
    "resolve_gql_dialect",
    "generate_for_target",
    "handle_protocol_payload",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
