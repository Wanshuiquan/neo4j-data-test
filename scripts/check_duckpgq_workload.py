"""Verify a fixed DuckPGQ sample against the independent full-workload audit."""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from benchmark_millennium_queries import workload_fingerprint
from millennium_queries import PROPERTY_GRAPH_DDL, source_specs
from remp.benchmark import build_source_remp, compile_benchmark_remp


CASES = (
    ("real", ("D3",)),
    ("int", ("D4", "D5", "D6")),
)
DATASETS = ("icij-leak", "paradise", "telecom")
LEAKS_LABEL_REGRESSION_START = "N595952"
PROFILES = ("simple", "complex")


def selected_cases(dataset: str, mode: str, constraints: tuple[str, ...], starts: list[str]):
    for constraint in constraints:
        for template in (3, 7, 12):
            for profile in PROFILES:
                for start in starts[:2]:
                    yield constraint, template, profile, start, "first_two_starts"
    if dataset == "icij-leak" and mode == "real":
        if LEAKS_LABEL_REGRESSION_START not in starts:
            raise ValueError(f"{LEAKS_LABEL_REGRESSION_START} is missing from the frozen Leaks starts")
        for profile in PROFILES:
            yield "D3", 3, profile, LEAKS_LABEL_REGRESSION_START, "composite_label_regression"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--starts-dir", type=Path, required=True)
    parser.add_argument("--truth", type=Path, required=True, help="Independent audit instances.csv.gz")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if duckdb.__version__ != "1.4.4":
        parser.error("DuckDB 1.4.4 and its DuckPGQ extension are required")
    temp_root = Path(os.environ["TMPDIR"]).resolve()
    starts = {
        dataset: json.loads((args.starts_dir / f"{dataset}.starts-100-seed-0.json").read_text())
        for dataset in DATASETS
    }
    key_fields = ("dataset", "D", "Q", "profile", "start_id")
    with gzip.open(args.truth, "rt", encoding="utf-8", newline="") as stream:
        expected = {
            tuple(row[field] for field in key_fields): int(row["expected_hit"])
            for row in csv.DictReader(stream)
            if row["dataset"] in DATASETS and row["start_id"] in starts[row["dataset"]]
        }
    specs = source_specs()
    fingerprint = workload_fingerprint("remp")
    result_fields = ("sample", "expected_hit", "duckpgq_hit", "packed_label_predicate_disabled_hit",
                     "workload_fingerprint")
    checked = mismatches = hits = 0
    with args.output.open("x", encoding="utf-8", newline="") as output:
        writer = csv.writer(output)
        writer.writerow((*key_fields, *result_fields))
        for dataset in DATASETS:
            for mode, constraints in CASES:
                # The extension initializes its property graph catalog when loaded.
                # Use a disposable copy so the benchmark snapshot stays untouched.
                with tempfile.TemporaryDirectory(prefix="duckpgq-replay-", dir=temp_root) as tmp:
                    filename = f"{dataset}-{mode}.duckdb"
                    snapshot = Path(tmp) / filename
                    subprocess.run(
                        ["cp", "--reflink=auto", str(args.data_root / filename), str(snapshot)],
                        check=True,
                    )
                    with duckdb.connect(str(snapshot), config={
                        "temp_directory": tmp,
                        "memory_limit": "4GB",
                        "threads": 2,
                        "autoload_known_extensions": False,
                        "autoinstall_known_extensions": False,
                    }) as db:
                        db.execute("LOAD duckpgq")
                        try:
                            db.execute(PROPERTY_GRAPH_DDL)
                        except duckdb.Error as exc:
                            if "already exists" not in str(exc):
                                raise
                        adjacency_ready = False
                        for constraint, template, profile, start, sample in selected_cases(
                            dataset, mode, constraints, starts[dataset],
                        ):
                            spec = specs[dataset]
                            mql = build_source_remp(
                                spec, constraint, template, profile=profile, start_node=start,
                            )
                            compiled = compile_benchmark_remp(mql, "sqlpgq", spec=spec, start_id=start)
                            if not adjacency_ready:
                                db.execute(compiled.setup_sql)
                                adjacency_ready = True
                            sql, = compiled.queries
                            got = int(bool(db.execute(sql).fetchall()))
                            truth_key = (dataset, constraint[1:], str(template), profile, start)
                            want = expected[truth_key]
                            control = None
                            if sample == "composite_label_regression":
                                control_sql = sql.replace("replace(n.labels, ':', '|')", "n.labels")
                                if control_sql == sql:
                                    raise ValueError("Translated query lacks the composite label check")
                                control = int(bool(db.execute(control_sql).fetchall()))
                            writer.writerow((dataset, constraint, f"Q{template}", profile, start,
                                             sample, want, got, control, fingerprint))
                            output.flush()
                            checked += 1
                            hits += got
                            mismatches += want != got or (control is not None and (got, control) != (1, 0))
    print(json.dumps({"checked": checked, "hits": hits, "mismatches": mismatches}))
    if mismatches:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
