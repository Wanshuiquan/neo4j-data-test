"""Serial alternating-order bounded-WALK benchmark runner and gate verifier."""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
import math
import platform
import statistics
import subprocess
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import (
    DEFAULT_DATA_ROOT,
    DEFAULT_MILLENNIUM_ROOT,
    DEFAULT_SCRATCH_DIR,
    DEFAULT_TRUTH_PATH,
    EVAL_ROOT,
    UPSTREAM_RECAP_COMMIT,
    WORKSPACE_ROOT,
    canonical_dataset_name,
    ensure_scratch_env,
    load_dataset_spec,
    normalize_shape,
    normalize_start_id,
)
from .compiler_bridge import (
    RealTypeMode,
    compile_recap_d1_for_start,
    compile_shape_automaton,
    verify_upstream_commit,
)
from .duckdb_worker import DuckDBRecapWorker
from .mdb_bounded import MdbServerClient, build_bounded_mdb_mql, sha256_file
from .oracle import (
    BoundedWalkOracle,
    OracleAnswer,
    verify_monotonicity_and_q3_truth,
)
from .recap_style_sql import compile_recap_style_bounded_sql

RESULT_FIELDS = [
    "engine",
    "graph",
    "shape",
    "profile",
    "constraint",
    "hop_bound",
    "start_id",
    "repeat",
    "status",
    "hit",
    "client_ms",
    "setup_ms",
    "oracle_hit",
    "oracle_min_hops",
    "compile_ms",
    "exec_ms",
    "peak_rss_mb",
    "recovery_ms",
    "mdb_idx_searches",
    "mdb_next_calls",
    "mdb_exploration_depth",
    "error",
]


@dataclass(frozen=True)
class WorkloadConfig:
    graph: str
    shape: str
    hop_bound: int
    constraint: str = "D1"
    profile: str = "simple"


@dataclass(frozen=True)
class RunOptions:
    workloads: tuple[WorkloadConfig, ...]
    engines: tuple[str, ...]
    output_dir: Path
    data_root: Path = DEFAULT_DATA_ROOT
    millennium_root: Path = DEFAULT_MILLENNIUM_ROOT
    truth_path: Path = DEFAULT_TRUTH_PATH
    scratch_dir: Path = DEFAULT_SCRATCH_DIR
    upstream_repo_dir: Path | None = None
    timeout_seconds: float = 10.0
    repeats: int = 3
    warmup_count: int = 3
    limit_starts: int = 100
    duckdb_threads: int = 4
    duckdb_memory_limit: str = "12GB"
    real_type: RealTypeMode = "decimal"
    mdb_port: int = 18088
    verify_oracle: bool = True
    allow_discrepancies: bool = False
    diagnostics: bool = False
    python_bin: str | None = None
    validate_recap_agg: bool = True


def _git_head(repo_dir: Path) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        return "unknown"


def _package_version(name: str) -> str:
    try:
        mod = __import__(name)
        return str(getattr(mod, "__version__", "installed"))
    except Exception:
        return "missing"


def _remp_fingerprint() -> str:
    src_dir = str(EVAL_ROOT / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    try:
        from benchmark_millennium_queries import workload_fingerprint

        return str(workload_fingerprint("remp"))
    except Exception:
        return "unknown"


def _geomean(values: list[float]) -> float | None:
    if not values:
        return None
    clamped = [max(v, 1e-6) for v in values]
    return math.exp(sum(math.log(v) for v in clamped) / len(clamped))


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (pct / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def _mdb_db_dir(millennium_root: Path, graph_name: str) -> Path:
    canon = canonical_dataset_name(graph_name)
    return millennium_root / "evaluation" / "database" / f"{canon}_lra"


def _duckdb_snapshot_path(data_root: Path, graph_name: str) -> Path:
    canon = canonical_dataset_name(graph_name)
    return data_root / f"{canon}-real.duckdb"


def _starts_file_path(data_root: Path, graph_name: str) -> Path:
    canon = canonical_dataset_name(graph_name)
    return data_root / f"{canon}.starts-100-seed-0.json"


def _append_jsonl(path: Path, obj: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")


def _write_representative_queries(
    *,
    output_dir: Path,
    opts: RunOptions,
    wl: WorkloadConfig,
    spec: Any,
    sample_start: str,
    oracle: BoundedWalkOracle | None,
) -> None:
    qdir = output_dir / "queries"
    qdir.mkdir(parents=True, exist_ok=True)
    stem = f"{wl.graph}_{wl.shape}_H{wl.hop_bound}"

    if "mdb" in opts.engines:
        mql = build_bounded_mdb_mql(
            spec,
            shape=wl.shape,
            hop_bound=wl.hop_bound,
            start_id=sample_start,
            constraint=wl.constraint,
            profile=wl.profile,
        )
        (qdir / f"{stem}_mdb.mql").write_text(mql + "\n", encoding="utf-8")

    if "recap_official" in opts.engines:
        try:
            _pat, rel, _warn = compile_shape_automaton(wl.shape)
            vid = oracle.qm_to_id.get(sample_start) if oracle is not None else None
            node = oracle.nodes.get(vid) if (oracle is not None and vid is not None) else None
            if vid is not None and node is not None and node[2] is not None and node[3] is not None:
                compiled = compile_recap_d1_for_start(
                    start_vid=vid,
                    x0=node[2],
                    y0=node[3],
                    threshold_c=spec.two_d_threshold,
                    shape=wl.shape,
                    hop_bound=wl.hop_bound,
                    relation=rel,
                    real_type=opts.real_type,
                )
                (qdir / f"{stem}_recap_official.sql").write_text(
                    compiled.boolean_sql + ";\n", encoding="utf-8"
                )
                (qdir / f"{stem}_recap_official_transitions.json").write_text(
                    json.dumps(
                        {
                            "regex": compiled.regex,
                            "q0": compiled.q0,
                            "accepting_states": list(compiled.accepting_states),
                            "transitions": list(compiled.transition_rows),
                            "ambiguity_warning": compiled.ambiguity_warning,
                        },
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
        except Exception as exc:
            (qdir / f"{stem}_recap_official.err").write_text(f"{exc}\n", encoding="utf-8")

    for style_eng, umode in (
        ("recap_style_sql", "UNION ALL"),
        ("remp_bounded_union_sql", "UNION"),
    ):
        if style_eng in opts.engines:
            compiled_s = compile_recap_style_bounded_sql(
                spec=spec,
                shape=wl.shape,
                hop_bound=wl.hop_bound,
                start_id=sample_start,
                constraint=wl.constraint,
                profile=wl.profile,
                union_mode=umode,
                real_type=opts.real_type,
                snap_schema="snap",
            )
            (qdir / f"{stem}_{style_eng}.sql").write_text(
                compiled_s.sql + ";\n", encoding="utf-8"
            )


def _compute_summaries(
    *,
    rows: list[dict[str, Any]],
    opts: RunOptions,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    by_wl_eng: dict[tuple[str, str, int, str], list[dict[str, Any]]] = defaultdict(list)
    wl_keys: list[tuple[str, str, int]] = []
    seen_wl: set[tuple[str, str, int]] = set()
    for wl in opts.workloads:
        k = (canonical_dataset_name(wl.graph), normalize_shape(wl.shape), wl.hop_bound)
        if k not in seen_wl:
            seen_wl.add(k)
            wl_keys.append(k)
    for r in rows:
        key = (r["graph"], r["shape"], int(r["hop_bound"]), r["engine"])
        by_wl_eng[key].append(r)

    penalty_ms = float(opts.timeout_seconds) * 1000.0
    engine_rows: list[dict[str, Any]] = []
    pair_rows: list[dict[str, Any]] = []

    for graph, shape, hop_bound in wl_keys:
        for eng in opts.engines:
            erows = by_wl_eng.get((graph, shape, hop_bound, eng), [])
            ok_rows = [r for r in erows if r["status"] == "ok"]
            to_rows = [r for r in erows if r["status"] == "timeout"]
            unk_rows = [r for r in erows if r["status"] == "unknown"]
            err_rows = [r for r in erows if r["status"] == "error"]
            ok_ms = [float(r["client_ms"]) for r in ok_rows]
            pen_ms = [
                float(r["client_ms"]) if r["status"] == "ok" else penalty_ms
                for r in erows
                if r["status"] in ("ok", "timeout")
            ]
            disagree = sum(
                1
                for r in ok_rows
                if r["oracle_hit"] is not None and bool(r["hit"]) != bool(r["oracle_hit"])
            )
            setup_vals = [float(r["setup_ms"]) for r in erows if r["setup_ms"] is not None]
            engine_rows.append(
                {
                    "graph": graph,
                    "shape": shape,
                    "hop_bound": hop_bound,
                    "engine": eng,
                    "total_execs": len(erows),
                    "ok": len(ok_rows),
                    "timeout": len(to_rows),
                    "unknown": len(unk_rows),
                    "error": len(err_rows),
                    "completion_rate": round(len(ok_rows) / len(erows), 6) if erows else 0.0,
                    "ok_pos": sum(1 for r in ok_rows if r["hit"] is True),
                    "ok_neg": sum(1 for r in ok_rows if r["hit"] is False),
                    "oracle_disagreements": disagree,
                    "ok_median_ms": round(statistics.median(ok_ms), 3) if ok_ms else None,
                    "ok_mean_ms": round(statistics.mean(ok_ms), 3) if ok_ms else None,
                    "ok_geomean_ms": round(_geomean(ok_ms), 3) if ok_ms else None,
                    "ok_p95_ms": round(_percentile(ok_ms, 95.0), 3) if ok_ms else None,
                    "penalty_10s_n": len(pen_ms),
                    "penalty_10s_median_ms": round(statistics.median(pen_ms), 3) if pen_ms else None,
                    "penalty_10s_geomean_ms": round(_geomean(pen_ms), 3) if pen_ms else None,
                    "median_setup_ms": round(statistics.median(setup_vals), 3) if setup_vals else None,
                }
            )

        if "mdb" in opts.engines:
            mdb_map = {
                (r["start_id"], int(r["repeat"])): r
                for r in by_wl_eng.get((graph, shape, hop_bound, "mdb"), [])
            }
            for other in opts.engines:
                if other == "mdb":
                    continue
                oth_map = {
                    (r["start_id"], int(r["repeat"])): r
                    for r in by_wl_eng.get((graph, shape, hop_bound, other), [])
                }
                common_keys = sorted(set(mdb_map) & set(oth_map))
                both_ok = [
                    (mdb_map[k], oth_map[k])
                    for k in common_keys
                    if mdb_map[k]["status"] == "ok" and oth_map[k]["status"] == "ok"
                ]
                mdb_c_ms = [float(a["client_ms"]) for a, _b in both_ok]
                oth_c_ms = [float(b["client_ms"]) for _a, b in both_ok]
                gm_mdb = _geomean(mdb_c_ms)
                gm_oth = _geomean(oth_c_ms)

                # Per-start median paired summary across repeats
                starts_common = sorted({k[0] for k in common_keys})
                mdb_start_meds: list[float] = []
                oth_start_meds: list[float] = []
                for sid in starts_common:
                    s_pairs = [
                        (mdb_map[(sid, rep)], oth_map[(sid, rep)])
                        for rep in range(1, opts.repeats + 1)
                        if (sid, rep) in mdb_map
                        and (sid, rep) in oth_map
                        and mdb_map[(sid, rep)]["status"] == "ok"
                        and oth_map[(sid, rep)]["status"] == "ok"
                    ]
                    if s_pairs:
                        mdb_start_meds.append(statistics.median(float(a["client_ms"]) for a, _b in s_pairs))
                        oth_start_meds.append(statistics.median(float(b["client_ms"]) for _a, b in s_pairs))

                # 10s penalty paired summary (timeout -> penalty_ms)
                pen_pairs = [
                    (mdb_map[k], oth_map[k])
                    for k in common_keys
                    if mdb_map[k]["status"] in ("ok", "timeout")
                    and oth_map[k]["status"] in ("ok", "timeout")
                ]
                mdb_p_ms = [
                    float(a["client_ms"]) if a["status"] == "ok" else penalty_ms
                    for a, _b in pen_pairs
                ]
                oth_p_ms = [
                    float(b["client_ms"]) if b["status"] == "ok" else penalty_ms
                    for _a, b in pen_pairs
                ]
                pgm_mdb = _geomean(mdb_p_ms)
                pgm_oth = _geomean(oth_p_ms)

                pair_rows.append(
                    {
                        "graph": graph,
                        "shape": shape,
                        "hop_bound": hop_bound,
                        "base_engine": "mdb",
                        "compare_engine": other,
                        "total_paired_keys": len(common_keys),
                        "common_ok_execs": len(both_ok),
                        "common_ok_starts": len(mdb_start_meds),
                        "common_mdb_geomean_ms": round(gm_mdb, 3) if gm_mdb else None,
                        "common_compare_geomean_ms": round(gm_oth, 3) if gm_oth else None,
                        "common_ratio_compare_over_mdb": round(gm_oth / gm_mdb, 4)
                        if (gm_mdb and gm_oth)
                        else None,
                        "common_start_mdb_geomean_ms": round(_geomean(mdb_start_meds), 3)
                        if mdb_start_meds
                        else None,
                        "common_start_compare_geomean_ms": round(_geomean(oth_start_meds), 3)
                        if oth_start_meds
                        else None,
                        "common_start_ratio_compare_over_mdb": round(
                            _geomean(oth_start_meds) / _geomean(mdb_start_meds), 4
                        )
                        if (mdb_start_meds and oth_start_meds)
                        else None,
                        "penalty_10s_paired_execs": len(pen_pairs),
                        "penalty_10s_mdb_geomean_ms": round(pgm_mdb, 3) if pgm_mdb else None,
                        "penalty_10s_compare_geomean_ms": round(pgm_oth, 3) if pgm_oth else None,
                        "penalty_10s_ratio_compare_over_mdb": round(pgm_oth / pgm_mdb, 4)
                        if (pgm_mdb and pgm_oth)
                        else None,
                    }
                )

    md_lines = [
        "# ReCAP Bounded WALK Comparison Summary",
        "",
        "| Graph | Shape | H | Engine | OK/Total | Comp% | TO | UNK | ERR | Disag | OK Med (ms) | OK GM (ms) | Penalty10s GM (ms) |",
        "| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for er in engine_rows:
        md_lines.append(
            f"| {er['graph']} | {er['shape']} | {er['hop_bound']} | {er['engine']} | "
            f"{er['ok']}/{er['total_execs']} | {er['completion_rate']*100:.1f}% | "
            f"{er['timeout']} | {er['unknown']} | {er['error']} | {er['oracle_disagreements']} | "
            f"{er['ok_median_ms']} | {er['ok_geomean_ms']} | {er['penalty_10s_geomean_ms']} |"
        )
    if pair_rows:
        md_lines.extend(
            [
                "",
                "## Paired Ratios (`compare / mdb`)",
                "",
                "| Graph | Shape | H | Compare | Common OK (exec/start) | Common MDB GM | Common Compare GM | Ratio | Penalty10s Ratio |",
                "| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for pr in pair_rows:
            md_lines.append(
                f"| {pr['graph']} | {pr['shape']} | {pr['hop_bound']} | {pr['compare_engine']} | "
                f"{pr['common_ok_execs']}/{pr['common_ok_starts']} | {pr['common_mdb_geomean_ms']} | "
                f"{pr['common_compare_geomean_ms']} | {pr['common_ratio_compare_over_mdb']} | "
                f"{pr['penalty_10s_ratio_compare_over_mdb']} |"
            )
    return engine_rows, pair_rows, "\n".join(md_lines) + "\n"


def run_comparison(opts: RunOptions) -> dict[str, Any]:
    scratch = ensure_scratch_env(opts.scratch_dir)
    out = opts.output_dir.resolve()
    out.mkdir(parents=True, exist_ok=True)
    (out / "logs").mkdir(parents=True, exist_ok=True)
    (out / "queries").mkdir(parents=True, exist_ok=True)

    results_jsonl = out / "results.jsonl"
    results_csv = out / "results.csv"
    warmup_jsonl = out / "warmup.jsonl"
    failures_jsonl = out / "failures.jsonl"
    discrepancies_jsonl = out / "discrepancies.jsonl"
    diagnostics_jsonl = out / "diagnostics.jsonl"

    upstream_commit_checked = None
    if "recap_official" in opts.engines:
        repo_dir = opts.upstream_repo_dir or (scratch / "upstream-ReCAP")
        if repo_dir.is_dir():
            upstream_commit_checked = verify_upstream_commit(repo_dir)
        else:
            upstream_commit_checked = UPSTREAM_RECAP_COMMIT

    # Load specs, starts, and input hashes per graph
    graphs = []
    seen_g: set[str] = set()
    for wl in opts.workloads:
        cg = canonical_dataset_name(wl.graph)
        if cg not in seen_g:
            seen_g.add(cg)
            graphs.append(cg)

    specs: dict[str, Any] = {}
    starts_by_graph: dict[str, list[str]] = {}
    input_hashes: dict[str, dict[str, Any]] = {}
    oracles: dict[str, BoundedWalkOracle] = {}
    oracle_answers: dict[str, dict[tuple[str, int, str], OracleAnswer]] = {}
    oracle_gate_reports: dict[str, dict[str, Any]] = {}

    for cg in graphs:
        spec = load_dataset_spec(cg)
        specs[cg] = spec
        db_path = _duckdb_snapshot_path(opts.data_root, cg)
        starts_path = _starts_file_path(opts.data_root, cg)
        raw_starts = json.loads(starts_path.read_text(encoding="utf-8"))
        if not isinstance(raw_starts, list):
            raise ValueError(f"Start file must be a JSON list: {starts_path}")
        selected_starts = [normalize_start_id(s) for s in raw_starts[: opts.limit_starts]]
        starts_by_graph[cg] = selected_starts
        input_hashes[cg] = {
            "duckdb_path": str(db_path),
            "duckdb_sha256": sha256_file(db_path),
            "starts_path": str(starts_path),
            "starts_sha256": hashlib.sha256(starts_path.read_bytes()).hexdigest(),
            "starts_count_used": len(selected_starts),
            "starts_ordered_sha256": hashlib.sha256(
                json.dumps(selected_starts, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
        }
        if opts.verify_oracle or "recap_official" in opts.engines:
            oracles[cg] = BoundedWalkOracle.from_duckdb(db_path, spec, scratch_dir=scratch)
        if opts.verify_oracle:
            g_ans: dict[tuple[str, int, str], OracleAnswer] = {}
            for wl in opts.workloads:
                if canonical_dataset_name(wl.graph) != cg:
                    continue
                sh = normalize_shape(wl.shape)
                for sid in selected_starts:
                    g_ans[(sh, wl.hop_bound, sid)] = oracles[cg].solve_start(
                        sid, sh, wl.hop_bound, constraint=wl.constraint, profile=wl.profile
                    )
            oracle_answers[cg] = g_ans
            if opts.truth_path.is_file():
                oracle_gate_reports[cg] = verify_monotonicity_and_q3_truth(
                    dataset=cg,
                    starts=selected_starts,
                    oracle_results=g_ans,
                    truth_csv_gz=opts.truth_path,
                )

    # Save oracle truth table
    if oracle_answers:
        truth_records = []
        for cg, g_ans in oracle_answers.items():
            for (sh, hb, sid), ans in sorted(g_ans.items()):
                truth_records.append(
                    {
                        "graph": cg,
                        "shape": sh,
                        "hop_bound": hb,
                        "start_id": sid,
                        "oracle_hit": ans.hit,
                        "oracle_min_hops": ans.min_hops,
                        "witness_nodes": list(ans.witness_nodes) if ans.witness_nodes else None,
                        "witness_slots": list(ans.witness_slots) if ans.witness_slots else None,
                    }
                )
        (out / "oracle_truth.json").write_text(
            json.dumps({"gate_reports": oracle_gate_reports, "records": truth_records}, indent=2)
            + "\n",
            encoding="utf-8",
        )
        with (out / "oracle_truth.csv").open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(
                fh,
                fieldnames=["graph", "shape", "hop_bound", "start_id", "oracle_hit", "oracle_min_hops"],
            )
            w.writeheader()
            for rec in truth_records:
                w.writerow({k: rec[k] for k in w.fieldnames})

    mdb_bin = opts.millennium_root / "build" / "Release" / "bin" / "mdb"
    config_payload = {
        "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "platform": platform.platform(),
        "python_version": sys.version,
        "upstream_recap_commit": upstream_commit_checked or UPSTREAM_RECAP_COMMIT,
        "neo4j_evaluation_git_head": _git_head(EVAL_ROOT),
        "millenniumdb_git_head": _git_head(opts.millennium_root),
        "mdb_binary": str(mdb_bin),
        "mdb_binary_sha256": sha256_file(mdb_bin) if mdb_bin.is_file() else None,
        "remp_workload_fingerprint": _remp_fingerprint(),
        "packages": {
            "duckdb": _package_version("duckdb"),
            "pandas": _package_version("pandas"),
            "pyformlang": _package_version("pyformlang"),
            "sqlglot": _package_version("sqlglot"),
        },
        "options": {
            "workloads": [asdict(wl) for wl in opts.workloads],
            "engines": list(opts.engines),
            "timeout_seconds": opts.timeout_seconds,
            "repeats": opts.repeats,
            "warmup_count": opts.warmup_count,
            "limit_starts": opts.limit_starts,
            "duckdb_threads": opts.duckdb_threads,
            "duckdb_memory_limit": opts.duckdb_memory_limit,
            "real_type": opts.real_type,
            "verify_oracle": opts.verify_oracle,
            "diagnostics": opts.diagnostics,
            "scratch_dir": str(scratch),
        },
        "inputs": input_hashes,
        "oracle_gate_reports": oracle_gate_reports,
    }
    (out / "config.json").write_text(json.dumps(config_payload, indent=2) + "\n", encoding="utf-8")

    # Emit representative queries per workload
    for wl in opts.workloads:
        cg = canonical_dataset_name(wl.graph)
        starts = starts_by_graph[cg]
        if starts:
            _write_representative_queries(
                output_dir=out,
                opts=opts,
                wl=wl,
                spec=specs[cg],
                sample_start=starts[0],
                oracle=oracles.get(cg),
            )

    all_rows: list[dict[str, Any]] = []
    discrepancies: list[dict[str, Any]] = []

    for wl in opts.workloads:
        cg = canonical_dataset_name(wl.graph)
        sh = normalize_shape(wl.shape)
        spec = specs[cg]
        starts = starts_by_graph[cg]
        db_path = _duckdb_snapshot_path(opts.data_root, cg)
        mdb_db = _mdb_db_dir(opts.millennium_root, cg)
        g_ans = oracle_answers.get(cg, {})

        for rep in range(1, opts.repeats + 1):
            order = list(opts.engines) if (rep % 2 == 1) else list(reversed(opts.engines))
            for eng in order:
                warmup_ids = starts[: min(opts.warmup_count, len(starts))]
                if eng == "mdb":
                    client = MdbServerClient(
                        db_dir=mdb_db,
                        millennium_root=opts.millennium_root,
                        timeout_seconds=opts.timeout_seconds,
                        port=opts.mdb_port,
                        log_path=out / "logs" / f"mdb_{cg}_{sh}_H{wl.hop_bound}_r{rep}.log",
                        scratch_dir=scratch,
                    )
                    try:
                        client.start()
                        for wid in warmup_ids:
                            wmql = build_bounded_mdb_mql(
                                spec,
                                shape=sh,
                                hop_bound=wl.hop_bound,
                                start_id=wid,
                                constraint=wl.constraint,
                                profile=wl.profile,
                            )
                            wres = client.execute(wmql)
                            _append_jsonl(
                                warmup_jsonl,
                                {
                                    "engine": eng,
                                    "graph": cg,
                                    "shape": sh,
                                    "hop_bound": wl.hop_bound,
                                    "repeat": rep,
                                    "start_id": wid,
                                    "status": wres.status,
                                    "hit": wres.hit,
                                    "client_ms": wres.client_ms,
                                },
                            )
                        for sid in starts:
                            mql = build_bounded_mdb_mql(
                                spec,
                                shape=sh,
                                hop_bound=wl.hop_bound,
                                start_id=sid,
                                constraint=wl.constraint,
                                profile=wl.profile,
                            )
                            res = client.execute(mql)
                            o_ans = g_ans.get((sh, wl.hop_bound, sid))
                            row = {
                                "engine": eng,
                                "graph": cg,
                                "shape": sh,
                                "profile": wl.profile,
                                "constraint": wl.constraint,
                                "hop_bound": wl.hop_bound,
                                "start_id": sid,
                                "repeat": rep,
                                "status": res.status,
                                "hit": res.hit,
                                "client_ms": res.client_ms,
                                "setup_ms": res.setup_ms,
                                "oracle_hit": o_ans.hit if o_ans is not None else None,
                                "oracle_min_hops": o_ans.min_hops if o_ans is not None else None,
                                "compile_ms": None,
                                "exec_ms": res.server_execution_ms,
                                "peak_rss_mb": None,
                                "recovery_ms": 0.0,
                                "mdb_idx_searches": res.mdb_idx_searches,
                                "mdb_next_calls": res.mdb_next_calls,
                                "mdb_exploration_depth": res.mdb_exploration_depth,
                                "error": res.error,
                            }
                            all_rows.append(row)
                            _append_jsonl(results_jsonl, row)
                            if res.status != "ok":
                                _append_jsonl(failures_jsonl, row)
                            elif o_ans is not None and bool(res.hit) != bool(o_ans.hit):
                                disc = {
                                    **row,
                                    "query_text": mql,
                                    "witness_nodes": list(o_ans.witness_nodes) if o_ans.witness_nodes else None,
                                    "witness_slots": list(o_ans.witness_slots) if o_ans.witness_slots else None,
                                }
                                discrepancies.append(disc)
                                _append_jsonl(discrepancies_jsonl, disc)
                    finally:
                        client.close()
                else:
                    worker = DuckDBRecapWorker(
                        engine=eng,
                        db_path=db_path,
                        graph_name=cg,
                        shapes=[sh],
                        threads=opts.duckdb_threads,
                        memory_limit=opts.duckdb_memory_limit,
                        real_type=opts.real_type,
                        scratch_dir=scratch,
                        python_bin=opts.python_bin,
                    )
                    try:
                        worker.start()
                        for wid in warmup_ids:
                            wres = worker.run_start(
                                start_id=wid,
                                shape=sh,
                                hop_bound=wl.hop_bound,
                                timeout_seconds=opts.timeout_seconds,
                                validate=opts.validate_recap_agg,
                            )
                            _append_jsonl(
                                warmup_jsonl,
                                {
                                    "engine": eng,
                                    "graph": cg,
                                    "shape": sh,
                                    "hop_bound": wl.hop_bound,
                                    "repeat": rep,
                                    "start_id": wid,
                                    "status": wres.status,
                                    "hit": wres.hit,
                                    "client_ms": wres.client_ms,
                                    "recovery_ms": wres.recovery_ms,
                                },
                            )
                        for sid in starts:
                            res = worker.run_start(
                                start_id=sid,
                                shape=sh,
                                hop_bound=wl.hop_bound,
                                timeout_seconds=opts.timeout_seconds,
                                return_sql=opts.allow_discrepancies,
                                validate=opts.validate_recap_agg,
                            )
                            o_ans = g_ans.get((sh, wl.hop_bound, sid))
                            row = {
                                "engine": eng,
                                "graph": cg,
                                "shape": sh,
                                "profile": wl.profile,
                                "constraint": wl.constraint,
                                "hop_bound": wl.hop_bound,
                                "start_id": sid,
                                "repeat": rep,
                                "status": res.status,
                                "hit": res.hit,
                                "client_ms": res.client_ms,
                                "setup_ms": res.setup_ms,
                                "oracle_hit": o_ans.hit if o_ans is not None else None,
                                "oracle_min_hops": o_ans.min_hops if o_ans is not None else None,
                                "compile_ms": res.compile_ms,
                                "exec_ms": res.exec_ms,
                                "peak_rss_mb": res.peak_rss_mb,
                                "recovery_ms": res.recovery_ms,
                                "mdb_idx_searches": None,
                                "mdb_next_calls": None,
                                "mdb_exploration_depth": None,
                                "error": res.error,
                            }
                            all_rows.append(row)
                            _append_jsonl(results_jsonl, row)
                            if res.status != "ok" or res.recovery_ms > 0:
                                _append_jsonl(failures_jsonl, row)
                            if res.status == "ok" and o_ans is not None and bool(res.hit) != bool(o_ans.hit):
                                # Fetch query SQL on mismatch for full repro
                                sql_repro = res.sql
                                if not sql_repro and eng == "recap_official":
                                    o = oracles[cg]
                                    vid = o.qm_to_id.get(sid)
                                    nd = o.nodes.get(vid) if vid is not None else None
                                    if vid is not None and nd is not None and nd[2] is not None and nd[3] is not None:
                                        _p, rel, _w = compile_shape_automaton(sh)
                                        sql_repro = compile_recap_d1_for_start(
                                            start_vid=vid,
                                            x0=nd[2],
                                            y0=nd[3],
                                            threshold_c=spec.two_d_threshold,
                                            shape=sh,
                                            hop_bound=wl.hop_bound,
                                            relation=rel,
                                            real_type=opts.real_type,
                                        ).boolean_sql
                                disc = {
                                    **row,
                                    "query_text": sql_repro,
                                    "witness_nodes": list(o_ans.witness_nodes) if o_ans.witness_nodes else None,
                                    "witness_slots": list(o_ans.witness_slots) if o_ans.witness_slots else None,
                                }
                                discrepancies.append(disc)
                                _append_jsonl(discrepancies_jsonl, disc)
                        if opts.diagnostics and rep == 1:
                            for sid in starts:
                                diag = worker.diagnose_start(
                                    start_id=sid,
                                    shape=sh,
                                    hop_bound=wl.hop_bound,
                                    timeout_seconds=opts.timeout_seconds,
                                )
                                _append_jsonl(
                                    diagnostics_jsonl,
                                    {
                                        "engine": eng,
                                        "graph": cg,
                                        "shape": sh,
                                        "hop_bound": wl.hop_bound,
                                        "start_id": sid,
                                        **diag,
                                    },
                                )
                    finally:
                        worker.close()

    with results_csv.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=RESULT_FIELDS)
        writer.writeheader()
        for row in all_rows:
            writer.writerow(row)

    engine_rows, pair_rows, summary_md = _compute_summaries(rows=all_rows, opts=opts)
    summary_payload = {
        "engines": engine_rows,
        "paired": pair_rows,
        "discrepancy_count": len(discrepancies),
        "oracle_gate_reports": oracle_gate_reports,
    }
    (out / "summary.json").write_text(json.dumps(summary_payload, indent=2) + "\n", encoding="utf-8")
    (out / "summary.md").write_text(summary_md, encoding="utf-8")
    with (out / "summary.csv").open("w", newline="", encoding="utf-8") as fh:
        if engine_rows:
            writer = csv.DictWriter(fh, fieldnames=list(engine_rows[0].keys()))
            writer.writeheader()
            writer.writerows(engine_rows)

    if discrepancies and not opts.allow_discrepancies:
        raise RuntimeError(
            f"Detected {len(discrepancies)} oracle discrepancies; inspect {discrepancies_jsonl}"
        )
    return summary_payload
