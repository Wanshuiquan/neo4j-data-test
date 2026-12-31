"""Official upstream ReCAP compiler bridge (pinned commit, unmodified code)."""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from . import (
    UPSTREAM_RECAP_COMMIT,
    normalize_shape,
    parse_edge_selector,
)

RealTypeMode = Literal["decimal", "double"]

DECIMAL_SQL_TYPE = "DECIMAL(38, 15)"
DOUBLE_SQL_TYPE = "DOUBLE"

# Matches neo4j-evaluation/src/remp/benchmark.py::_double_col_to_decimal38_15_sql
# with an explicit NULL guard so missing attributes remain NULL on edges.
def _double_col_to_decimal_sql(expr: str) -> str:
    return (
        f"(CASE WHEN {expr} IS NULL THEN NULL "
        f"WHEN {expr} = TRUNC({expr}) AND ABS({expr}) < 1e22 "
        f"THEN CAST(CAST({expr} AS HUGEINT) AS {DECIMAL_SQL_TYPE}) "
        f"ELSE CAST(CAST(TRUNC({expr}) AS HUGEINT) AS {DECIMAL_SQL_TYPE}) "
        f"+ CAST(CAST(({expr}) - TRUNC({expr}) AS VARCHAR) AS {DECIMAL_SQL_TYPE}) END)"
    )


def _format_num_literal(val: Decimal | float | int, real_type: RealTypeMode) -> str:
    if real_type == "decimal":
        dec = val if isinstance(val, Decimal) else Decimal(str(val))
        return f"CAST('{format(dec, 'f')}' AS {DECIMAL_SQL_TYPE})"
    fv = float(val)
    return repr(fv)


def _to_decimal(val: Decimal | float | int) -> Decimal:
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


def _sql_type_name(real_type: RealTypeMode) -> str:
    if real_type == "decimal":
        return DECIMAL_SQL_TYPE
    if real_type == "double":
        return DOUBLE_SQL_TYPE
    raise ValueError(f"Unsupported real_type {real_type!r}; expected 'decimal' or 'double'")


def shape_to_recap_regex(shape: str) -> str:
    """Return the unmodified ReCAP label regex preserving the original automaton."""
    norm = normalize_shape(shape)
    if norm == "Q3":
        return "a1 a2 a3"
    if norm == "Q4":
        return "a1* a2"
    raise ValueError(f"Unsupported shape: {shape!r}")


def transitions_table_name(shape: str) -> str:
    return f"transitions_{normalize_shape(shape)}"


def _sql_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def verify_upstream_commit(repo_dir: Path | str) -> str:
    """Verify upstream ReCAP checkout matches the pinned commit hash."""
    head = subprocess.check_output(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True
    ).strip()
    if head != UPSTREAM_RECAP_COMMIT:
        raise RuntimeError(
            f"Upstream ReCAP commit mismatch at {repo_dir}: expected {UPSTREAM_RECAP_COMMIT}, got {head}"
        )
    return head


def import_upstream_recap() -> dict[str, Any]:
    """Import required symbols from the unmodified upstream recap_compiler package."""
    from recap_compiler.optimizer import build_optimized_query
    from recap_compiler.regex_frontend import compile_regex_to_nfa
    from recap_compiler.selective_aggregate import (
        DictionaryKey,
        SelectiveAggregate,
        validate_selective_aggregate,
    )
    from recap_compiler.standard_sql import materialize_transitions
    from recap_compiler.transitions import (
        build_transitions_relation,
        guard_against_ambiguity,
    )

    return {
        "compile_regex_to_nfa": compile_regex_to_nfa,
        "build_transitions_relation": build_transitions_relation,
        "guard_against_ambiguity": guard_against_ambiguity,
        "DictionaryKey": DictionaryKey,
        "SelectiveAggregate": SelectiveAggregate,
        "validate_selective_aggregate": validate_selective_aggregate,
        "materialize_transitions": materialize_transitions,
        "build_optimized_query": build_optimized_query,
    }


def compile_shape_automaton(shape: str) -> tuple[str, Any, str | None]:
    """Compile a shape regex via upstream ReCAP Stage B + C with ambiguity guard."""
    rc = import_upstream_recap()
    pattern = shape_to_recap_regex(shape)
    nfa = rc["compile_regex_to_nfa"](pattern, minimize=False)
    relation = rc["build_transitions_relation"](nfa)
    _nfa, relation, warning = rc["guard_against_ambiguity"](pattern, nfa, relation)
    return pattern, relation, warning


def build_shared_edges_sql(
    spec: Any,
    *,
    real_type: RealTypeMode = "decimal",
    snap_schema: str = "snap",
    edges_table: str = "edges",
    slots: tuple[int, ...] = (1, 2, 3),
) -> str:
    """Build DuckDB SQL creating the shared token-labeled directed edges table.

    Each edge token 'a<k>' encodes the k-th slot's edge kind, direction, and
    destination vertex label. Destination attributes (dst_x, dst_y) retain NULL
    values so ReCAP's is_viable_d enforces missing-attribute semantics.
    """
    _sql_type_name(real_type)
    unions: list[str] = []
    for slot_idx in slots:
        kind, is_reverse = parse_edge_selector(spec.edge_labels[slot_idx - 1])
        target_label = spec.node_labels[slot_idx]
        src_col = "e.dst" if is_reverse else "e.src"
        dst_col = "e.src" if is_reverse else "e.dst"
        if real_type == "decimal":
            x_expr = _double_col_to_decimal_sql("n.x")
            y_expr = _double_col_to_decimal_sql("n.y")
        else:
            x_expr = "CAST(n.x AS DOUBLE)"
            y_expr = "CAST(n.y AS DOUBLE)"
        kind_lit = _sql_quote(kind)
        lbl_lit = _sql_quote(f"|{target_label}|")
        unions.append(
            f"SELECT {src_col}::BIGINT AS src, {dst_col}::BIGINT AS dst, "
            f"'a{slot_idx}'::VARCHAR AS label, "
            f"{x_expr} AS dst_x, {y_expr} AS dst_y\n"
            f"FROM {snap_schema}.cpq_edges e\n"
            f"JOIN {snap_schema}.cpq_nodes n ON n.id = {dst_col}\n"
            f"WHERE e.kind = {kind_lit} AND strpos(replace(n.labels, ':', '|'), {lbl_lit}) > 0"
        )
    union_body = "\nUNION ALL\n".join(unions)
    return (
        f"CREATE OR REPLACE TABLE {edges_table} AS\n"
        f"SELECT src, dst, label, dst_x, dst_y FROM (\n{union_body}\n) s\n"
        f"ORDER BY src, label"
    )


def build_start_lookup_sql(
    spec: Any,
    *,
    real_type: RealTypeMode = "decimal",
    snap_schema: str = "snap",
) -> str:
    """SQL fetching (id, x, y) for a start qm_id with start-label and non-NULL checks."""
    _sql_type_name(real_type)
    start_label = spec.node_labels[0]
    lbl_lit = _sql_quote(f"|{start_label}|")
    if real_type == "decimal":
        x_expr = _double_col_to_decimal_sql("x")
        y_expr = _double_col_to_decimal_sql("y")
    else:
        x_expr = "CAST(x AS DOUBLE)"
        y_expr = "CAST(y AS DOUBLE)"
    return (
        f"SELECT id::BIGINT, {x_expr}, {y_expr} "
        f"FROM {snap_schema}.cpq_nodes "
        f"WHERE qm_id = ? "
        f"AND strpos(replace(labels, ':', '|'), {lbl_lit}) > 0 "
        f"AND x IS NOT NULL AND y IS NOT NULL "
        f"LIMIT 1"
    )


def build_d1_selective_aggregate(
    *,
    x0: Decimal | float | int,
    y0: Decimal | float | int,
    threshold_c: Decimal | float | int,
    real_type: RealTypeMode = "decimal",
) -> Any:
    """Build upstream ReCAP SelectiveAggregate encoding D1 simple (u=x+y, v=x-y) intervals."""
    rc = import_upstream_recap()
    sql_type = _sql_type_name(real_type)
    if real_type == "decimal":
        dx0 = _to_decimal(x0)
        dy0 = _to_decimal(y0)
        dc = _to_decimal(threshold_c)
        u0_lo = _format_num_literal((dx0 + dy0) - dc, real_type)
        u0_hi = _format_num_literal((dx0 + dy0) + dc, real_type)
        v0_lo = _format_num_literal((dx0 - dy0) - dc, real_type)
        v0_hi = _format_num_literal((dx0 - dy0) + dc, real_type)
        c_lit = _format_num_literal(dc, real_type)
    else:
        fx0, fy0, fc = float(x0), float(y0), float(threshold_c)
        u0_lo = _format_num_literal((fx0 + fy0) - fc, real_type)
        u0_hi = _format_num_literal((fx0 + fy0) + fc, real_type)
        v0_lo = _format_num_literal((fx0 - fy0) - fc, real_type)
        v0_hi = _format_num_literal((fx0 - fy0) + fc, real_type)
        c_lit = _format_num_literal(fc, real_type)

    dict_key = rc["DictionaryKey"]
    sel_agg = rc["SelectiveAggregate"]

    # CRITICAL: DuckDB's GREATEST/LEAST ignore NULL arguments, so dst_x/dst_y
    # IS NOT NULL MUST guard every transition before tightening bounds.
    nulo = f"GREATEST(D.u_lo, (e.dst_x + e.dst_y) - {c_lit})"
    nuhi = f"LEAST(D.u_hi, (e.dst_x + e.dst_y) + {c_lit})"
    nvlo = f"GREATEST(D.v_lo, (e.dst_x - e.dst_y) - {c_lit})"
    nvhi = f"LEAST(D.v_hi, (e.dst_x - e.dst_y) + {c_lit})"

    return sel_agg(
        dictionary_keys=(
            dict_key("u_lo", sql_type),
            dict_key("u_hi", sql_type),
            dict_key("v_lo", sql_type),
            dict_key("v_hi", sql_type),
        ),
        init_d=f"{{u_lo: {u0_lo}, u_hi: {u0_hi}, v_lo: {v0_lo}, v_hi: {v0_hi}}}",
        update_d=f"{{u_lo: {nulo}, u_hi: {nuhi}, v_lo: {nvlo}, v_hi: {nvhi}}}",
        is_viable_d=(
            f"e.dst_x IS NOT NULL AND e.dst_y IS NOT NULL "
            f"AND {nulo} <= {nuhi} "
            f"AND {nvlo} <= {nvhi}"
        ),
        is_viable_d_final="TRUE",
        finalize_d="1",
        factorized=True,
    )


@dataclass(frozen=True)
class CompiledRecapQuery:
    shape: str
    regex: str
    hop_bound: int
    real_type: RealTypeMode
    raw_sql: str
    boolean_sql: str
    prefix_count_sql: str
    cte_sql: str
    transitions_table: str
    transition_rows: tuple[tuple[int, int, str], ...]
    q0: int
    accepting_states: tuple[int, ...]
    ambiguity_warning: str | None


def compile_recap_d1_for_start(
    *,
    start_vid: int,
    x0: Decimal | float | int,
    y0: Decimal | float | int,
    threshold_c: Decimal | float | int,
    shape: str,
    hop_bound: int,
    relation: Any,
    real_type: RealTypeMode = "decimal",
    edge_columns: set[str] | None = None,
    edges_table: str = "edges",
    transitions_table: str | None = None,
    validate: bool = True,
    ambiguity_warning: str | None = None,
) -> CompiledRecapQuery:
    """Compile an optimized upstream ReCAP boolean EXISTS query for one start vertex."""
    if hop_bound < 0:
        raise ValueError(f"hop_bound must be >= 0, got {hop_bound}")
    rc = import_upstream_recap()
    norm_shape = normalize_shape(shape)
    pattern = shape_to_recap_regex(norm_shape)
    t_table = transitions_table or transitions_table_name(norm_shape)
    cols = edge_columns if edge_columns is not None else {"src", "dst", "label", "dst_x", "dst_y"}

    aggregate = build_d1_selective_aggregate(
        x0=x0,
        y0=y0,
        threshold_c=threshold_c,
        real_type=real_type,
    )
    if validate:
        rc["validate_selective_aggregate"](aggregate, edge_columns=cols)

    opt = rc["build_optimized_query"](
        aggregate=aggregate,
        relation=relation,
        start_vertices=[int(start_vid)],
        length_bound=int(hop_bound),
        edges_table=edges_table,
        transitions_table=t_table,
    )
    boolean_sql = f"SELECT EXISTS (\n{opt.sql}\n) AS hit"
    prefix_count_sql = f"WITH RECURSIVE {opt.cte}\nSELECT count(*) AS intermediate_paths FROM paths"

    return CompiledRecapQuery(
        shape=norm_shape,
        regex=pattern,
        hop_bound=int(hop_bound),
        real_type=real_type,
        raw_sql=opt.sql,
        boolean_sql=boolean_sql,
        prefix_count_sql=prefix_count_sql,
        cte_sql=opt.cte,
        transitions_table=t_table,
        transition_rows=tuple(relation.rows),
        q0=int(relation.q0),
        accepting_states=tuple(sorted(relation.accepting_states)),
        ambiguity_warning=ambiguity_warning,
    )
