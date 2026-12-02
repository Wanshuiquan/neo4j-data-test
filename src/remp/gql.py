"""Unified GQL Compiler Dispatcher exposing BOTH `iso_gql` and `spanner` dialects.

Usage:
    from remp.gql import compile_gql, GqlTranslation

    # Pure Standard ISO/IEC 39075 GQL (zero hop cap, engine-agnostic):
    iso = compile_gql(query, dialect="iso_gql")

    # Spanner Omni GQL 2026.r2.1-beta (runnable verbatim on live Spanner Omni):
    sp = compile_gql(query, dialect="spanner", max_hops=100)

Also provides a `test/agree` generator CLI entrypoint (`python -m remp.gql --protocol [--dialect spanner|iso_gql]`).
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .ast import RempQuery
from .gql_iso import GqlDialect, GqlEquivalenceClass, GqlTranslation, compile_iso_gql
from .gql_spanner import compile_spanner_gql


def compile_gql(
    query: RempQuery | str,
    *,
    dialect: GqlDialect = "iso_gql",
    max_hops: int = 100,
    mdb_inverse_semantics: bool = True,
    horner_depth_cap: int | None = None,
    register_unroll_cap: int = 5,
) -> GqlTranslation:
    """Compile a REMP query to either pure standard ISO GQL (`iso_gql`) or Spanner Omni GQL (`spanner`)."""
    if dialect == "iso_gql":
        return compile_iso_gql(
            query,
            mdb_inverse_semantics=mdb_inverse_semantics,
            horner_depth_cap=horner_depth_cap,
        )
    if dialect == "spanner":
        return compile_spanner_gql(
            query,
            max_hops=max_hops,
            mdb_inverse_semantics=mdb_inverse_semantics,
            register_unroll_cap=register_unroll_cap,
        )
    raise ValueError(f"Unsupported GQL dialect {dialect!r}; expected 'iso_gql' or 'spanner'")


def _run_agree_generator_protocol(dialect: GqlDialect, max_hops: int) -> int:
    """Speak the `test/agree` generator stdin/stdout JSON protocol."""
    raw = sys.stdin.read()
    payload: dict[str, Any] = json.loads(raw)
    source_query = payload["source_query"]
    translation = compile_gql(source_query, dialect=dialect, max_hops=max_hops)
    out = translation.to_agree_dict()
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="REMP -> GQL compiler (iso_gql / spanner)")
    parser.add_argument("--protocol", action="store_true", help="Run test/agree stdin/stdout JSON generator protocol")
    parser.add_argument("--dialect", choices=("iso_gql", "spanner"), default="spanner", help="Target GQL dialect")
    parser.add_argument("--max-hops", type=int, default=100, help="Bounded hop cap for Spanner QPP (1..100)")
    args = parser.parse_args(argv)
    if args.protocol:
        return _run_agree_generator_protocol(args.dialect, args.max_hops)
    source = sys.stdin.read()
    res = compile_gql(source, dialect=args.dialect, max_hops=args.max_hops)
    sys.stdout.write(res.query + "\n")
    return 0


__all__ = [
    "GqlDialect",
    "GqlEquivalenceClass",
    "GqlTranslation",
    "compile_gql",
    "compile_iso_gql",
    "compile_spanner_gql",
]


if __name__ == "__main__":
    raise SystemExit(main())
