"""Structured `template x profile x backend` equivalence & numeric contract matrix.

This matrix describes the historical D1–D12 templates and both register
modes. It includes NIA and does not distinguish the revised NRA guards.
For the paper's D1–D9 workload, see docs/paper-data-map.md and the
`--nra-proposal` option in src/benchmark_millennium_queries.py.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


BackendName = Literal["mdb", "cypher", "sqlpgq", "gql"]
ProfileName = Literal["simple", "complex"]
SemanticMode = Literal["intended", "source"]
NumericDomain = Literal["LRA", "LIA", "NRA", "NIA"]
EquivalenceStatus = Literal[
    "exact_unbounded",
    "conditional_unbounded",
    "bounded_max_hops",
    "unsupported",
]


@dataclass(frozen=True)
class NumericContract:
    """Explicit numeric & missing-attribute contract for a backend + theory."""
    domain: NumericDomain
    semantic_mode: SemanticMode
    backend_numeric_type: str
    null_policy: str
    rounding_policy: str
    overflow_policy: str
    notes: str = ""


@dataclass(frozen=True)
class CoverageEntry:
    """Single cell of the `template x constraint x profile x backend` matrix."""
    template_id: int
    template_name: str
    constraint_name: str
    profile: ProfileName
    backend: BackendName
    semantic_mode: SemanticMode
    numeric_domain: NumericDomain
    status: EquivalenceStatus
    max_hops: int | None = None
    path_mode: Literal["WALK", "TRAIL_SEGMENT", "BOUNDED_WALK"] = "WALK"
    caveat: str = ""


TEMPLATE_SKELETONS: dict[int, tuple[str, bool]] = {
    # template_id -> (skeleton, is_star_free)
    1: ("(a|b|c)c*", False),
    2: ("a*", False),
    3: ("abc", True),
    4: ("a*b", False),
    5: ("(a|b|c)*", False),
    6: ("a+", False),
    7: ("a?b?c?", True),
    8: ("a(b|c)", True),
    9: ("ab?c?", True),
    10: ("ab*|c", False),
    11: ("a?b*", False),
    12: ("abc*", False),
}

CONSTRAINT_DOMAINS: dict[str, NumericDomain] = {
    "D1": "LRA",
    "D2": "LRA",
    "D3": "LRA",
    "D4": "LIA",
    "D5": "LIA",
    "D6": "LIA",
    "D7": "NRA",
    "D8": "NRA",
    "D9": "NRA",
    "D10": "NIA",
    "D11": "NIA",
    "D12": "NIA",
}


def numeric_contract(
    backend: BackendName,
    domain: NumericDomain,
    *,
    semantic_mode: SemanticMode = "intended",
) -> NumericContract:
    """Return the explicit numeric contract for `(backend, domain, semantic_mode)`."""
    is_int = domain in ("LIA", "NIA")
    if backend == "mdb":
        return NumericContract(
            domain=domain,
            semantic_mode=semantic_mode,
            backend_numeric_type="int64 + Z3 Int" if is_int else "double + Z3 Real",
            null_policy="Missing attribute in guard or assignment RHS evaluates transition to false.",
            rounding_policy="Exact Z3 Int/Real arithmetic; MDB real registers store IEEE-754 double.",
            overflow_policy="64-bit integer attribute decoding; Z3 solver uses arbitrary-precision Int/Real.",
        )
    if backend == "sqlpgq":
        return NumericContract(
            domain=domain,
            semantic_mode=semantic_mode,
            backend_numeric_type="HUGEINT (128-bit exact int)" if is_int else "DOUBLE (IEEE-754 float64)",
            null_policy="Explicit IS NOT NULL definedness guards preserved prior to algebraic simplification.",
            rounding_policy="Exact integer division/modulo for LIA/NIA; IEEE-754 float64 for LRA/NRA.",
            overflow_policy="Cast BIGINT operands to HUGEINT before subtraction/multiplication.",
            notes="DuckPGQ 1.4.4 requires materializing GRAPH_TABLE into a TEMP TABLE before WITH RECURSIVE.",
        )
    if backend == "cypher":
        return NumericContract(
            domain=domain,
            semantic_mode=semantic_mode,
            backend_numeric_type="INTEGER (signed 64-bit)" if is_int else "FLOAT (IEEE-754 float64)",
            null_policy="Explicit IS NOT NULL checks; missing properties never silently coalesce.",
            rounding_policy="No implicit toInteger truncation on real attributes in intended mode.",
            overflow_policy="64-bit signed integer range; guard against overflow on large inputs.",
            notes="Neo4j 5.26 defaults single MATCH to TRAIL; separate MATCH clauses preserve WALK on star-free.",
        )
    if backend == "gql":
        return NumericContract(
            domain=domain,
            semantic_mode=semantic_mode,
            backend_numeric_type="INT64" if is_int else "FLOAT64",
            null_policy="Explicit IS NOT NULL checks on all referenced properties.",
            rounding_policy="Avoid CAST(x AS INT64) on floats (Spanner rounds half away from zero); use TRUNC/FLOOR explicitly if integer conversion is requested.",
            overflow_policy="INT64 range.",
            notes="Spanner Omni supports WALK natively but rejects unbounded +/* quantifiers (bounded {1,K} only).",
        )
    raise ValueError(f"Unknown backend: {backend!r}")


def build_coverage_matrix(
    *,
    semantic_mode: SemanticMode = "intended",
    gql_max_hops: int = 100,
) -> tuple[CoverageEntry, ...]:
    """Build the full `12 templates x 12 constraints x 2 profiles x 4 backends` coverage matrix."""
    entries: list[CoverageEntry] = []
    for tid, (_, is_star_free) in sorted(TEMPLATE_SKELETONS.items()):
        tname = f"Q{tid}"
        for cname, domain in CONSTRAINT_DOMAINS.items():
            for profile in ("simple", "complex"):
                p: ProfileName = profile  # type: ignore[assignment]
                # MillenniumDB baseline
                entries.append(
                    CoverageEntry(
                        template_id=tid,
                        template_name=tname,
                        constraint_name=cname,
                        profile=p,
                        backend="mdb",
                        semantic_mode=semantic_mode,
                        numeric_domain=domain,
                        status="exact_unbounded" if domain != "NIA" else "conditional_unbounded",
                        path_mode="WALK",
                        caveat="NIA general theory is undecidable; D10-D12 terminate on finite SMT models." if domain == "NIA" else "",
                    )
                )
                # SQL/PGQ (DuckDB 1.4.4 + DuckPGQ: GRAPH_TABLE + WITH RECURSIVE)
                entries.append(
                    CoverageEntry(
                        template_id=tid,
                        template_name=tname,
                        constraint_name=cname,
                        profile=p,
                        backend="sqlpgq",
                        semantic_mode=semantic_mode,
                        numeric_domain=domain,
                        status="exact_unbounded",
                        path_mode="WALK",
                        caveat=(
                            "Exact via GRAPH_TABLE adjacency materialization + WITH RECURSIVE finite summary."
                            if not is_star_free
                            else "Exact star-free finite join over GRAPH_TABLE."
                        ),
                    )
                )
                # Cypher (Neo4j 5.26)
                if is_star_free:
                    entries.append(
                        CoverageEntry(
                            template_id=tid,
                            template_name=tname,
                            constraint_name=cname,
                            profile=p,
                            backend="cypher",
                            semantic_mode=semantic_mode,
                            numeric_domain=domain,
                            status="exact_unbounded",
                            path_mode="WALK",
                            caveat="Separate single-hop MATCH clauses preserve WALK semantics without TRAIL restriction.",
                        )
                    )
                else:
                    entries.append(
                        CoverageEntry(
                            template_id=tid,
                            template_name=tname,
                            constraint_name=cname,
                            profile=p,
                            backend="cypher",
                            semantic_mode=semantic_mode,
                            numeric_domain=domain,
                            status="conditional_unbounded",
                            path_mode="TRAIL_SEGMENT",
                            caveat="Neo4j 5.26 lacks unbounded REPEATABLE ELEMENTS; unbounded QPP uses TRAIL semantics per segment.",
                        )
                    )
                # GQL (Spanner Omni)
                if is_star_free:
                    entries.append(
                        CoverageEntry(
                            template_id=tid,
                            template_name=tname,
                            constraint_name=cname,
                            profile=p,
                            backend="gql",
                            semantic_mode=semantic_mode,
                            numeric_domain=domain,
                            status="exact_unbounded",
                            path_mode="WALK",
                            caveat="Star-free WALK pattern is exact in Spanner Omni ISO GQL.",
                        )
                    )
                else:
                    entries.append(
                        CoverageEntry(
                            template_id=tid,
                            template_name=tname,
                            constraint_name=cname,
                            profile=p,
                            backend="gql",
                            semantic_mode=semantic_mode,
                            numeric_domain=domain,
                            status="bounded_max_hops",
                            max_hops=gql_max_hops,
                            path_mode="BOUNDED_WALK",
                            caveat=f"Spanner Omni rejects unbounded +/*; bounded {{1,{gql_max_hops}}} WALK is sound for hits and exact on graphs with short-witness bound <= {gql_max_hops}.",
                        )
                    )
    return tuple(entries)


def lookup_coverage(
    matrix: tuple[CoverageEntry, ...],
    *,
    template_id: int | None = None,
    constraint_name: str | None = None,
    profile: ProfileName | None = None,
    backend: BackendName | None = None,
) -> tuple[CoverageEntry, ...]:
    """Filter coverage matrix entries by optional criteria."""
    return tuple(
        e
        for e in matrix
        if (template_id is None or e.template_id == template_id)
        and (constraint_name is None or e.constraint_name == constraint_name)
        and (profile is None or e.profile == profile)
        and (backend is None or e.backend == backend)
    )


__all__ = [
    "BackendName",
    "ProfileName",
    "SemanticMode",
    "NumericDomain",
    "EquivalenceStatus",
    "NumericContract",
    "CoverageEntry",
    "TEMPLATE_SKELETONS",
    "CONSTRAINT_DOMAINS",
    "numeric_contract",
    "build_coverage_matrix",
    "lookup_coverage",
]
