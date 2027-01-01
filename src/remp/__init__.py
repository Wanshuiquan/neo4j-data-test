"""Unified REMP (Regular Expressions with Memory & Parameters) compiler foundation.

Provides:
  - `remp.ast`: Typed AST dataclasses for MQL DATA_TEST REMP queries, patterns, and expressions.
  - `remp.parser`: Full recursive-descent parser for MQL DATA_TEST REMP queries (including registers).
  - `remp.automaton`: Epsilon-free alternating Node/Edge Register Automaton IR + star-free/bounded unrolling.
  - `remp.qe`: Parameter analysis, quantifier elimination, the ground solver and historical D1–D12 predicates.
  - `remp.geometry`: Parameter elimination for the paper's D7 disk, D8 affine fit and D9 fit through the origin.
  - `remp.qm_graph`: Lossless `.qm` Quad Model graph parser with literal-attribute-edge resolution.
  - `remp.oracle`: Independent pure-Python formal REMP evaluator for small-graph E5 verification.
  - `remp.coverage`: Structured `template x profile x backend` equivalence & numeric contract matrix.
"""
from __future__ import annotations

from .ast import (
    Alt,
    AttrRef,
    BinOp,
    BoolLit,
    Cmp,
    EdgeAtom,
    Endpoint,
    Eps,
    Expr,
    FloatLit,
    IntLit,
    Inverse,
    LogicOp,
    NodeAtom,
    ParamRef,
    Pattern,
    RegAssign,
    RegRef,
    RempQuery,
    Repeat,
    ReturnItem,
    Seq,
    StrLit,
    UnaryOp,
    collect_attrs,
    collect_params,
    collect_pattern_attrs,
    collect_pattern_params,
    collect_pattern_regs,
    collect_regs,
    conjoin,
    conjuncts,
    expr_to_str,
    invert_pattern,
    substitute_expr,
)
from .automaton import (
    Automaton,
    EdgeTransition,
    NodeTransition,
    StepTransition,
    UnrolledBranch,
    compile_automaton,
    unroll_bounded_branches,
    unroll_star_free_branches,
)
from .benchmark import (
    BenchmarkTranslation,
    build_source_remp,
    compile_benchmark_remp,
)
from .coverage import (
    CONSTRAINT_DOMAINS,
    TEMPLATE_SKELETONS,
    CoverageEntry,
    NumericContract,
    build_coverage_matrix,
    lookup_coverage,
    numeric_contract,
)
from .cypher import CypherTranslation, translate_to_cypher
from .gql import (
    GqlDialect,
    GqlEquivalenceClass,
    GqlTranslation,
    compile_gql,
    compile_iso_gql,
    compile_spanner_gql,
)
from .oracle import OracleResult, PathWitness, evaluate_remp
from .parser import RempParseError, parse_formula, parse_pattern, parse_remp, parse_remp_file
from .qe import (
    BoundSpec,
    DefinednessAtom,
    ParamPlan,
    ParamSpec,
    RealPolyCellCoveringSpec,
    TaggedConstraint,
    analyze_guard_list,
    analyze_parameters,
    d1_exact,
    d2_exact,
    d3_exact,
    d4_exact,
    d5_exact,
    d6_exact,
    d7_exact,
    d8_exact,
    d9_exact,
    d10_exact,
    d11_exact,
    d12_exact,
    decompose_linear_in_params,
    solve_ground_constraints,
)
from .qm_graph import QmEdge, QmGraph, QmNode, parse_qm_file, parse_qm_text
from .sqlpgq import (
    SqlPgqCompilationError,
    SqlPgqTranslation,
    compile_sqlpgq,
    make_property_graph_ddl,
    make_setup_sql,
)

__all__ = [
    # ast
    "BoolLit", "IntLit", "FloatLit", "StrLit", "AttrRef", "ParamRef", "RegRef",
    "UnaryOp", "BinOp", "Cmp", "LogicOp", "RegAssign", "Expr",
    "NodeAtom", "EdgeAtom", "Seq", "Alt", "Repeat", "Inverse", "Eps", "Pattern",
    "Endpoint", "ReturnItem", "RempQuery",
    "collect_attrs", "collect_params", "collect_regs",
    "collect_pattern_attrs", "collect_pattern_params", "collect_pattern_regs",
    "substitute_expr", "conjuncts", "conjoin", "expr_to_str", "invert_pattern",
    # parser
    "RempParseError", "parse_formula", "parse_pattern", "parse_remp", "parse_remp_file",
    # automaton
    "NodeTransition", "EdgeTransition", "StepTransition", "UnrolledBranch", "Automaton",
    "compile_automaton", "unroll_bounded_branches", "unroll_star_free_branches",
    # qe
    "BoundSpec", "DefinednessAtom", "TaggedConstraint", "ParamSpec", "ParamPlan", "RealPolyCellCoveringSpec",
    "decompose_linear_in_params", "analyze_parameters", "analyze_guard_list",
    "solve_ground_constraints",
    "d1_exact", "d2_exact", "d3_exact", "d4_exact", "d5_exact", "d6_exact",
    "d7_exact", "d8_exact", "d9_exact", "d10_exact", "d11_exact", "d12_exact",
    # qm_graph
    "QmNode", "QmEdge", "QmGraph", "parse_qm_text", "parse_qm_file",
    # oracle
    "PathWitness", "OracleResult", "evaluate_remp",
    # coverage
    "NumericContract", "CoverageEntry", "TEMPLATE_SKELETONS", "CONSTRAINT_DOMAINS",
    "numeric_contract", "build_coverage_matrix", "lookup_coverage",
    # backends
    "CypherTranslation", "translate_to_cypher",
    "SqlPgqCompilationError", "SqlPgqTranslation", "compile_sqlpgq",
    "make_property_graph_ddl", "make_setup_sql",
    "GqlDialect", "GqlEquivalenceClass", "GqlTranslation",
    "compile_gql", "compile_iso_gql", "compile_spanner_gql",
    # benchmark compiler
    "BenchmarkTranslation", "build_source_remp", "compile_benchmark_remp",
]
