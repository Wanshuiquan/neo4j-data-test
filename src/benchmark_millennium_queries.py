"""Run/export the MillenniumDB workload and optional NRA geometry queries.

This is a thin workload/CLI layer over benchmark_core and the shared engine
adapters. It never recreates prepared graph data and can export executable
queries for review before connecting to an engine.
"""
from __future__ import annotations

import argparse
import hashlib
from functools import lru_cache
import json
import re
from pathlib import Path

from benchmark_core import DatasetConfig, QueryCase, run_query_cases, summarize_query_means, write_mean_summary, write_results as write_core_results
from engine_adapters import DuckPgqAdapter, Neo4jAdapter
from spanner_omni_adapter import SpannerOmniAdapter
from millennium_queries import ALIASES, FAMILIES, PROPERTY_GRAPH_DDL, SOURCE, UnsupportedUnboundedError, branches, source_specs
from remp.benchmark import _load_query_suite, build_source_remp, compile_benchmark_remp

ROOT = Path(__file__).resolve().parents[1]
DATASETS = ("pokec", "ldbc01", "ldbc10", "icij-leak", "paradise", "telecom")
DEFAULT_TRANSLATOR = "remp"
FINGERPRINT_VERSION = "relative-content-v1"


def workload_files(translator: str) -> dict[str, Path]:
    """Map canonical workspace-relative names to the input files in use."""
    relative_paths = [
        "src/millennium_queries.py",
        "src/benchmark_millennium_queries.py",
        "src/benchmark_core.py",
        "src/engine_adapters.py",
        "src/spanner_omni_adapter.py",
        "scripts/run_millennium_full.sh",
    ]
    if translator == "remp":
        relative_paths.extend(
            "src/remp/" + name
            for name in ("ast.py", "parser.py", "automaton.py", "qe.py", "gql_iso.py", "benchmark.py", "geometry.py")
        )
    elif translator == "legacy":
        relative_paths.extend(
            f"src/millennium_unbounded_{dialect}.py" for dialect in ("cypher", "sql", "spanner")
        )
    else:
        raise ValueError(f"Unknown translator: {translator!r}")
    return {
        "MillenniumDB/evaluation/query_suite.py": SOURCE,
        **{f"neo4j-evaluation/{name}": ROOT / name for name in relative_paths},
    }


@lru_cache(maxsize=4)
def workload_fingerprint(
    translator: str = DEFAULT_TRANSLATOR,
    *,
    nra_proposal: bool = False,
    center_radius: str | None = None,
    trend_epsilon: str | None = None,
) -> str:
    """Identify the workload independently of checkout and source override paths."""
    digest = hashlib.sha256()
    digest.update(f"{FINGERPRINT_VERSION}\0{translator}\0".encode("utf-8"))
    for name, path in sorted(workload_files(translator).items()):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
        digest.update(b"\0")
    if nra_proposal:
        settings = ("nra-proposal", center_radius, trend_epsilon)
        digest.update(json.dumps(settings, separators=(",", ":")).encode("utf-8"))
    return digest.hexdigest()


def starts_fingerprint(starts: list[str]) -> str:
    return hashlib.sha256(json.dumps(starts, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def _translator(args) -> str:
    # Explicit bounded invocations of historical workloads still use legacy.
    translator = getattr(args, "translator", None) or (
        "legacy" if args.max_depth is not None else DEFAULT_TRANSLATOR
    )
    if translator == "remp" and args.max_depth is not None:
        raise ValueError("--translator remp only supports unbounded mode (omit --max-depth)")
    if translator == "legacy" and getattr(_load_query_suite(), "WORKLOAD_VERSION", 1) >= 2:
        raise ValueError("The recalibrated workload requires --translator remp. "
                         "For legacy reproduction point MILLENNIUM_QUERY_SUITE at the archived source.")
    return translator


def _canonical(name: str) -> str:
    return ALIASES.get(name, name)


def _profiles(arith: str, requested: str) -> list[str]:
    if requested == "both":
        return ["simple", "complex"]
    return [requested]


def _families(arith: str) -> list[str]:
    return list(FAMILIES) if arith == "all" else [arith]


def _dialect(engine: str) -> str:
    return {"neo4j": "cypher", "spanner": "spanner", "duckdb": "sql", "duckpgq": "sqlpgq"}[engine]


def _safe(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in value)


def _nra_proposal_options(args) -> dict:
    if not getattr(args, "nra_proposal", False):
        return {}
    return {
        "nra_proposal": True,
        "center_radius": args.center_radius,
        "trend_epsilon": args.trend_epsilon,
    }


def _nra_proposal_metadata(options: dict) -> dict:
    if not options:
        return {}
    return {
        "workload_variant": "nra-proposal",
        "center_radius": options["center_radius"],
        "trend_epsilon": options["trend_epsilon"],
    }


def _nra_proposal_translation_metadata(translation, queries: list[str]) -> dict:
    cap = translation.bounded_max_hops
    return {
        "path_mode": "unbounded" if cap is None else "bounded_approximation",
        "max_depth": cap,
        "query_sha256": [hashlib.sha256(query.encode("utf-8")).hexdigest() for query in queries],
    }


def _proposal_threshold(text: str) -> str:
    try:
        return format(_load_query_suite().nonnegative_decimal(text), "f")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _iter_work(specs, datasets, arith, profile, constraint_filter=None, template_filter=None):
    for dataset in datasets:
        spec = specs[_canonical(dataset)]
        for fam in _families(arith):
            for prof in _profiles(fam, profile):
                constraints = FAMILIES[fam]
                if fam == "nra" and constraint_filter in ("D13", "D14"):
                    constraints = (constraint_filter,)
                for constraint in constraints:
                    if constraint_filter and constraint != constraint_filter:
                        continue
                    for template in range(1, 13):
                        if template_filter and template != template_filter:
                            continue
                        yield dataset, spec, fam, prof, constraint, template


def _dataset_config(name, spec, timeout):
    return DatasetConfig(
        name=spec.name, start_label=spec.node_labels[0], end_label=spec.node_labels[3],
        a=spec.edge_labels[0].lstrip(":"), b=spec.edge_labels[1].lstrip(":"),
        c=spec.edge_labels[2].lstrip(":"), id_property=spec.attr1,
        second_property=spec.attr2, threshold=spec.two_d_threshold, query_timeout_seconds=timeout,
    )


def _build_adapter(args, dataset_config, spec):
    metadata = json.loads(args.data_metadata.read_text()) if args.data_metadata else None
    native_metadata = json.loads(args.spanner_metadata.read_text()) if getattr(args, "spanner_metadata", None) else None
    def validate(meta):
        if meta:
            if meta.get('dataset') != spec.name:
                raise ValueError('Prepared dataset does not match --datasets')
            required = {'INT' if family in ('lia', 'nia') else 'REAL' for family in _families(args.arith)}
            if required != {meta.get('numeric_mode')}:
                raise ValueError('Prepared numeric_mode does not match --arith')
            expected_scale = 1000 if spec.name == 'telecom' and required == {'INT'} else 1
            if int(meta.get('scale', -1)) != expected_scale:
                raise ValueError('Prepared data scale differs from source experiment')
        elif not args.allow_unverified_data:
            raise ValueError('Provide --data-metadata for prepared resources, or use --allow-unverified-data')
    if args.engine == "neo4j":
        adapter = Neo4jAdapter(args.uri, args.user, args.password, args.database)
    elif args.engine == "spanner":
        adapter = SpannerOmniAdapter(
            endpoint=args.spanner_endpoint, project=args.spanner_project,
            instance=args.spanner_instance, database=args.spanner_database,
            container=args.spanner_container,
        )
    else:
        if not args.duckdb_path:
            raise ValueError("DuckDB compiled workloads require --duckdb-path")
        adapter = DuckPgqAdapter(duckdb_path=args.duckdb_path)
        adapter.engine_name = args.engine
        adapter.configure_compiled_workload(
            dataset_config, metadata=metadata, extension_directory=args.extension_directory,
            property_graph_ddl=PROPERTY_GRAPH_DDL if args.engine == "duckpgq" else None,
        )
        metadata = metadata or adapter._compiled_metadata
    if args.engine == "spanner":
        if not native_metadata:
            raise ValueError("Spanner requires --spanner-metadata with native provenance/counts")
        if native_metadata.get("dataset") != spec.name:
            raise ValueError("Spanner native metadata dataset mismatch")
        if native_metadata.get("target_database") != args.spanner_database:
            raise ValueError("Spanner native metadata database mismatch")
        required_mode = "INT" if any(f in ("lia", "nia") for f in _families(args.arith)) else "REAL"
        if native_metadata.get("numeric_mode") != required_mode:
            raise ValueError("Spanner native metadata numeric_mode mismatch")
        provenance = native_metadata.get("source_provenance") or {}
        expected_scale = 1000 if spec.name == "telecom" and required_mode == "INT" else 1
        if int(provenance.get("scale", -1)) != expected_scale:
            raise ValueError("Spanner native metadata source scale mismatch")
    else:
        validate(metadata)
    if args.engine == "spanner":
        adapter._spanner_metadata = native_metadata
    adapter._compiled_metadata = native_metadata if args.engine == "spanner" else metadata
    return adapter



def _spanner_max_hops(args) -> int:
    value = getattr(args, "spanner_max_hops", 100)
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 100:
        raise ValueError("spanner_max_hops must be an integer in 1..100")
    return value

def export_work(args, specs, dialect: str) -> int:
    translator = _translator(args)
    proposal_options = _nra_proposal_options(args)
    fingerprint = workload_fingerprint(translator, **proposal_options)
    out = args.export_dir
    out.mkdir(parents=True, exist_ok=True)
    count = 0
    args.unsupported_exports = 0
    for dataset, spec, fam, prof, constraint, template in _iter_work(
                specs, args.datasets, args.arith, args.query_profile,
                getattr(args, "constraint", None), getattr(args, "template", None)):
        approximation = args.engine == 'spanner' and args.max_depth is None
        effective_depth = _spanner_max_hops(args) if approximation else args.max_depth
        depth = 'unbounded' if args.max_depth is None and not approximation else str(effective_depth)
        register_semantics = getattr(args, "register_semantics", None) or "intended"
        key = f"{_safe(dataset)}-{fam}-{constraint}-regular{template:02d}-{prof}-depth{depth}-{register_semantics}"
        if constraint == "D14":
            key += f"-radius{_safe(args.radius)}"
        if proposal_options:
            key += f"-nra-proposal-{dialect}-{fingerprint[:16]}"
        start_id = args.start_ids[0] if args.start_ids else 'N0'
        source_sha256 = None
        equivalence_class = None
        numeric_contract = None
        error = ''
        try:
            if translator == "remp":
                mql_source = build_source_remp(spec, constraint, template, profile=prof, start_node=start_id,
                                               radius=getattr(args, "radius", None), **proposal_options)
                tr = compile_benchmark_remp(
                    mql_source,
                    dialect,
                    spec=spec,
                    start_id=start_id,
                    spanner_max_hops=_spanner_max_hops(args),
                    register_semantics=register_semantics,
                )
                source_sha256 = tr.source_sha256
                equivalence_class = tr.equivalence_class
                numeric_contract = tr.numeric_contract
                paths = [tr.setup_sql + "\n" + q for q in tr.queries] if tr.setup_sql else list(tr.queries)
            else:
                paths = branches(spec, constraint, template, dialect=dialect, max_depth=args.max_depth,
                                 profile=prof, register_semantics=register_semantics, start_id=start_id, spanner_max_hops=_spanner_max_hops(args))
        except UnsupportedUnboundedError as exc:
            paths, error = [], str(exc)
            args.unsupported_exports += 1
        ext = {"cypher": "cypher", "gql": "gql", "spanner": "gql", "sql": "sql", "sqlpgq": "sqlpgq"}[dialect]
        query_path = out / f"{key}.{ext}"
        if query_path.exists() or (out / f"{key}.json").exists():
            raise FileExistsError(f'Refusing to overwrite export: {query_path}')
        if not error:
            query_path.write_text(';\n\n'.join(paths) + (';\n' if paths else ''), encoding='utf-8')
        manifest = {
            "dataset": dataset, "source_dataset": spec.name, "arithmetic": fam,
            "constraint": constraint, "template": f"regular{template:02d}",
            "profile": prof, "dialect": dialect, "max_depth": args.max_depth,
            "register_semantics": register_semantics, "branch_count": len(paths),
            "query_file": None if error else query_path.name,
            "status": 'unsupported' if error else 'ready', "error": error,
            "requested_path_mode": 'unbounded' if args.max_depth is None else 'bounded',
            "path_mode": 'bounded_approximation' if approximation else ('unbounded' if args.max_depth is None else 'bounded'),
            "max_depth": effective_depth,
            "start_id": start_id, "execution": "Execute supported query alternatives until one returns a hit",
            "query_workload_fingerprint": fingerprint,
            "query_workload_fingerprint_version": FINGERPRINT_VERSION,
            "translator": translator,
            **_nra_proposal_metadata(proposal_options),
        }
        if constraint == "D14":
            manifest["radius"] = args.radius
        if translator == "remp":
            manifest["translator"] = "remp"
            manifest["source_sha256"] = source_sha256
            manifest["equivalence_class"] = equivalence_class
            manifest["numeric_contract"] = numeric_contract
            if not error:
                manifest["bounded_max_hops_per_segment"] = tr.bounded_max_hops
                manifest["translation_caveats"] = tr.caveats
                manifest["execution"] = "Submit the complete REMP pattern in one query"
                if proposal_options:
                    manifest.update(_nra_proposal_translation_metadata(tr, paths))
        (out / f"{key}.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        count += 1
    return count


def execute_work(args, specs, dialect):
    translator = _translator(args)
    proposal_options = _nra_proposal_options(args)
    if len(args.datasets) != 1:
        raise ValueError('Execute one prepared dataset per connection; export may include all datasets')
    spec = specs[_canonical(args.datasets[0])]
    dataset_config = _dataset_config(args.datasets[0], spec, args.timeout_seconds)
    adapter = _build_adapter(args, dataset_config, spec)
    try:
        if args.start_ids:
            starts = list(dict.fromkeys(args.start_ids))
            if len(starts) != len(args.start_ids):
                raise ValueError('Explicit start IDs must be unique')
            sampling_method = 'explicit'
            pool_size = len(starts)
        elif args.engine == 'legacy-graphlite':
            raise ValueError('GraphLite is no longer an active baseline')
        else:
            starts = adapter.sample_start_nodes(dataset_config, args.sample_size, seed=args.seed)
            sampling_method = 'seeded_sample'
            pool_size = len(starts)
        starts_hash = starts_fingerprint(starts)
        fingerprint = workload_fingerprint(translator, **proposal_options)
        cases = []
        for start_id in starts:
            for dataset, spec, fam, prof, constraint, template in _iter_work(
                specs, args.datasets, args.arith, args.query_profile,
                getattr(args, "constraint", None), getattr(args, "template", None)) :
                queries = []
                approximation = args.engine == 'spanner' and args.max_depth is None
                effective_depth = _spanner_max_hops(args) if approximation else args.max_depth
                register_semantics = getattr(args, "register_semantics", None) or "intended"
                metadata = {'engine': args.engine, 'dialect': dialect, 'dataset': dataset,
                            'arithmetic': fam, 'profile': prof, 'constraint': constraint,
                            'template': f'regular{template:02d}', 'pattern': f'regular{template:02d}', 'max_depth': effective_depth,
                            'requested_path_mode': 'unbounded' if args.max_depth is None else 'bounded',
                            'path_mode': 'bounded_approximation' if approximation else ('unbounded' if args.max_depth is None else 'bounded'),
                            'timeout_seconds': args.timeout_seconds,
                            'register_semantics': register_semantics,
                            'data_verified': bool(getattr(adapter, '_compiled_metadata', None)),
                            'sampling_seed': args.seed,
                            'sampling_method': sampling_method,
                            'sampling_pool_size': pool_size,
                            'starts_fingerprint': starts_hash,
                            'execution_protocol': getattr(args, 'execution_protocol', 'legacy'),
                            'query_workload_fingerprint': fingerprint,
                            'query_workload_fingerprint_version': FINGERPRINT_VERSION,
                            'translator': translator, **_nra_proposal_metadata(proposal_options)}
                try:
                    branch_start_id = None if args.engine == "spanner" else start_id
                    if translator == "remp":
                        start_node = "?from" if branch_start_id is None else branch_start_id
                        mql_source = build_source_remp(spec, constraint, template, profile=prof, start_node=start_node,
                                                       radius=getattr(args, "radius", None), **proposal_options)
                        tr = compile_benchmark_remp(
                            mql_source,
                            dialect,
                            spec=spec,
                            start_id=branch_start_id,
                            spanner_max_hops=_spanner_max_hops(args),
                            register_semantics=register_semantics,
                        )
                        queries = [tr.setup_sql + "\n" + q for q in tr.queries] if tr.setup_sql else list(tr.queries)
                        metadata["source_sha256"] = tr.source_sha256
                        metadata["equivalence_class"] = tr.equivalence_class
                        metadata["numeric_contract"] = tr.numeric_contract
                        metadata["bounded_max_hops_per_segment"] = tr.bounded_max_hops
                        if constraint in ("D13", "D14"):
                            metadata["radius"] = args.radius
                        if proposal_options:
                            metadata.update(_nra_proposal_translation_metadata(tr, queries))
                        elif constraint in ("D13", "D14"):
                            metadata["query_sha256"] = [
                                hashlib.sha256(query.encode("utf-8")).hexdigest() for query in queries
                            ]
                    else:
                        queries = branches(spec, constraint, template, dialect=dialect, start_id=branch_start_id,
                                           max_depth=args.max_depth, profile=prof, register_semantics=register_semantics, spanner_max_hops=_spanner_max_hops(args))
                except UnsupportedUnboundedError as exc:
                    metadata['_status'] = 'unsupported'
                    metadata['_error'] = str(exc)
                cases.append(QueryCase(f'{fam}_{constraint}_regular{template:02d}_{prof}', queries,
                                       start_id, dataset_config, f'regular{template:02d}', str(template), metadata))
        completed = 0

        def progress(_message: str) -> None:
            nonlocal completed
            completed += 1
            progress_every = getattr(args, 'progress_every', 0)
            if completed == 1 or completed == len(cases) or (progress_every and completed % progress_every == 0):
                print(
                    f"Progress {args.datasets[0]} ({args.engine}/{args.arith}): "
                    f"{completed}/{len(cases)} logical queries",
                    flush=True,
                )

        return run_query_cases(
            adapter,
            cases,
            timeout_seconds=args.timeout_seconds,
            log=progress if getattr(args, 'progress_every', 0) else None,
        )
    finally:
        adapter.close()


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Export/run MillenniumDB queries (default: no hop limit)")
    p.add_argument("--engine", choices=["neo4j", "spanner", "duckpgq", "duckdb"], default="neo4j")
    p.add_argument("--arith", choices=["lra", "lia", "nra", "nia", "all"], default="all")
    p.add_argument("--query-profile", choices=["simple", "complex", "both"], default="both")
    p.add_argument("--datasets", nargs="+", default=["ldbc01"], choices=sorted(set(DATASETS) | set(ALIASES)))
    p.add_argument("--max-depth", type=int, default=None,
                   help='Explicit finite hop limit for bounded tests only; omitted means unbounded')
    p.add_argument("--sample-size", type=int, default=100)
    p.add_argument("--constraint", choices=[f"D{i}" for i in range(1, 15)], help="Run one constraint group")
    p.add_argument("--radius", help="Fixed Euclidean radius for D14 (in source attribute units)")
    p.add_argument("--nra-proposal", action="store_true", help="Use the new NRA D7–D9 constraints.")
    p.add_argument("--center-radius", type=_proposal_threshold, help="Fixed radius for proposal D7.")
    p.add_argument("--trend-epsilon", type=_proposal_threshold, help="Fixed tolerance for proposal D8 and D9.")
    p.add_argument("--template", type=int, choices=range(1, 13), help="Run one regular template group")
    p.add_argument("--start-ids", nargs="*", default=[])
    p.add_argument("--register-semantics", choices=["source", "intended"], default="intended",
                   help="Register semantics: 'intended' (default, matches MillenniumDB double LRA registers) or 'source' (opt-in legacy integer truncation)")
    p.add_argument("--translator", choices=["remp", "legacy"],
                   help="Default remp for unbounded workloads. Legacy requires the archived source and is used by default for explicit bounded tests.")
    p.add_argument("--export-dir", type=Path)
    p.add_argument("--results-dir", type=Path, default=ROOT / "millennium-results")
    p.add_argument("--duckdb-path")
    p.add_argument("--extension-directory", type=Path, default=None)
    p.add_argument('--uri', default='bolt://localhost:7687')
    p.add_argument('--user', default='neo4j')
    p.add_argument('--password', default='password')
    p.add_argument('--database', default='neo4j')
    p.add_argument("--spanner-endpoint", default="127.0.0.1:15000")
    p.add_argument("--spanner-project", default="default")
    p.add_argument("--spanner-instance", default="default")
    p.add_argument("--spanner-database", default="cpq")
    p.add_argument("--spanner-container", default="cpq-millennium-full-spanneromni")
    p.add_argument("--spanner-max-hops", type=int, default=100, help="Finite Spanner approximation cap when --max-depth is omitted")
    p.add_argument("--spanner-metadata", type=Path, help="native bundle metadata with expected counts/provenance")
    p.add_argument('--data-metadata', type=Path)
    p.add_argument('--allow-unverified-data', action='store_true')
    p.add_argument('--start-ids-file', type=Path, help='JSON list of shared qm_id strings')
    p.add_argument('--seed', type=int, default=0)
    p.add_argument('--timeout-seconds', type=float, default=10)
    p.add_argument('--execution-protocol', choices=['legacy', 'restart-per-template-v1', 'restart-per-template-v2'], default='legacy', help='Protocol recorded in each result row')
    p.add_argument('--validate-only', action='store_true', help='Validate compiled asset/marker and exit without running queries')
    p.add_argument(
        '--progress-every',
        type=int,
        default=100,
        help='Print progress every N logical queries; use 0 to disable',
    )
    args = p.parse_args()
    if args.constraint in ("D13", "D14"):
        if args.arith != "nra" or args.translator == "legacy" or args.max_depth is not None:
            p.error("D13 and D14 require --arith nra and the unbounded REMP translator")
    if args.constraint == "D14" and args.radius is None:
        p.error("Specify --radius for D14")
    if args.radius is not None and args.constraint != "D14":
        p.error("--radius requires --constraint D14")
    if args.nra_proposal:
        if args.arith != "nra" or args.constraint not in (None, *FAMILIES["nra"]):
            p.error("--nra-proposal requires --arith nra and an optional D7, D8 or D9 constraint")
        if args.translator == "legacy" or args.max_depth is not None or args.register_semantics != "intended":
            p.error("--nra-proposal requires the unbounded REMP translator and intended register semantics")
        if args.constraint in (None, "D7") and args.center_radius is None:
            p.error("Proposal D7 requires --center-radius")
        if args.constraint in (None, "D8", "D9") and args.trend_epsilon is None:
            p.error("Proposal D8 and D9 require --trend-epsilon")
    elif args.center_radius is not None or args.trend_epsilon is not None:
        p.error("--center-radius and --trend-epsilon require --nra-proposal")
    return args


def main() -> None:
    args = parse_args()
    if args.max_depth is not None and not 0 <= args.max_depth <= 8:
        raise SystemExit("Explicit bounded expansion supports --max-depth 0..8; omit it for unbounded queries")
    if _spanner_max_hops(args) < 1 or _spanner_max_hops(args) > 100:
        raise SystemExit('--spanner-max-hops must be an integer in 1..100')
    if args.sample_size < 1 or args.timeout_seconds <= 0 or args.progress_every < 0:
        raise SystemExit('--sample-size and --timeout-seconds must be positive; --progress-every must be nonnegative')
    if args.start_ids_file:
        if args.start_ids:
            raise SystemExit('Use only one of --start-ids and --start-ids-file')
        args.start_ids = json.loads(args.start_ids_file.read_text())
        if not isinstance(args.start_ids, list) or not args.start_ids or not all(isinstance(s, str) for s in args.start_ids):
            raise SystemExit('--start-ids-file must contain a nonempty JSON list of strings')
    specs = source_specs()
    dialect = _dialect(args.engine)
    if args.validate_only:
        if args.engine != 'spanner' or len(args.datasets) != 1:
            raise SystemExit('--validate-only is supported only for one Spanner dataset')
        spec = specs[_canonical(args.datasets[0])]
        adapter = _build_adapter(args, _dataset_config(args.datasets[0], spec, args.timeout_seconds), spec)
        try:
            native_meta = json.loads(args.spanner_metadata.read_text()) if args.spanner_metadata else {}
            actual = adapter.validate_native_counts(native_meta)
            print(json.dumps({"native_counts": actual}, sort_keys=True))
        finally:
            adapter.close()
        print(json.dumps({'validated': True, 'engine': args.engine, 'dataset': args.datasets[0]}))
        return
    try:
        args.translator = _translator(args)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if args.export_dir:
        exported = export_work(args, specs, dialect)
        print(json.dumps({'exported_combinations': exported, 'unsupported': args.unsupported_exports,
                          'requested_path_mode': 'unbounded' if args.max_depth is None else 'bounded',
                          'path_mode': 'bounded_approximation' if args.engine == 'spanner' and args.max_depth is None else ('unbounded' if args.max_depth is None else 'bounded'),
                          'max_depth': _spanner_max_hops(args) if args.engine == 'spanner' and args.max_depth is None else args.max_depth,
                          'engine': args.engine, 'dialect': dialect}, indent=2))
        if args.unsupported_exports:
            raise SystemExit(1)
        return
    rows = execute_work(args, specs, dialect)
    write_core_results(rows, args.results_dir)
    write_mean_summary(summarize_query_means(rows), args.results_dir)
    failures = sum(r['status'] not in {'ok', 'timeout', 'overflow'} for r in rows)
    status_counts = {status: sum(r['status'] == status for r in rows) for status in ('ok', 'timeout', 'overflow', 'error', 'unsupported')}
    print(json.dumps({'result_rows': len(rows), 'failures': failures, 'status_counts': status_counts, 'engine': args.engine, 'dialect': dialect}, indent=2))
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
