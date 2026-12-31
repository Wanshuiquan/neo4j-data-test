import hashlib
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import benchmark_millennium_queries as runner
from remp.benchmark import _load_query_suite, build_source_remp


THRESHOLDS = {"nra_proposal": True, "center_radius": "25", "trend_epsilon": "25"}


def test_source_uses_mdb_proposal_queries():
    suite = _load_query_suite()
    spec = suite.QUERY_SPECS["pokec"]
    for profile in ("simple", "complex"):
        expected = suite.build_constraint_queries(
            spec, mode="mid", integer_mode=False, query_profile=profile,
            constraint_names=("D7", "D8", "D9"), **THRESHOLDS,
        )
        assert len(expected) == 36
        for item in expected:
            source = build_source_remp(
                spec, item.constraint_name, item.template_id,
                profile=profile, start_node="N25760", **THRESHOLDS,
            )
            assert source == f"MATCH (N25760) =[{item.query}]=> (?to) RETURN 1 LIMIT 1"
            assert source != build_source_remp(
                spec, item.constraint_name, item.template_id, profile=profile, start_node="N25760"
            )


@pytest.mark.parametrize(
    "flags",
    [
        ["--arith", "nra", "--nra-proposal", "--constraint", "D7"],
        ["--arith", "nra", "--nra-proposal", "--constraint", "D8", "--trend-epsilon", "-1"],
        ["--arith", "nra", "--nra-proposal", "--constraint", "D9", "--trend-epsilon", "NaN"],
        ["--arith", "nra", "--nra-proposal", "--constraint", "D13"],
        ["--arith", "nra", "--nra-proposal", "--center-radius", "25", "--trend-epsilon", "25", "--max-depth", "5"],
        ["--arith", "nra", "--nra-proposal", "--center-radius", "25", "--trend-epsilon", "25", "--register-semantics", "source"],
        ["--arith", "nra", "--center-radius", "25"],
    ],
)
def test_cli_rejects_invalid_proposal_options(flags, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["benchmark_millennium_queries.py", *flags])
    with pytest.raises(SystemExit) as exc:
        runner.parse_args()
    assert exc.value.code == 2


def test_proposal_export_records_source_and_workload_identity(tmp_path, monkeypatch):
    flags = [
        "--engine", "duckpgq", "--datasets", "pokec", "--arith", "nra",
        "--query-profile", "simple", "--constraint", "D7", "--template", "3",
        "--nra-proposal", "--center-radius", "25", "--export-dir", str(tmp_path),
    ]
    monkeypatch.setattr(sys, "argv", ["benchmark_millennium_queries.py", *flags])
    args = runner.parse_args()
    assert runner.export_work(args, runner.source_specs(), "sqlpgq") == 1
    manifest_path, = tmp_path.glob("*.json")
    manifest = json.loads(manifest_path.read_text())
    source = build_source_remp("pokec", "D7", 3, profile="simple", nra_proposal=True, center_radius="25")
    assert manifest["source_sha256"] == hashlib.sha256(source.encode()).hexdigest()
    assert manifest["workload_variant"] == "nra-proposal"
    assert manifest["center_radius"] == "25"
    assert manifest["trend_epsilon"] is None
    fingerprint = manifest["query_workload_fingerprint"]
    assert fingerprint != runner.workload_fingerprint()
    assert fingerprint != runner.workload_fingerprint(nra_proposal=True, center_radius="26")
    assert "nra-proposal" in manifest_path.name


@pytest.mark.parametrize("shape,cap", [(7, None), (6, 100), (12, 100)])
def test_proposal_execution_carries_geometry_identity(monkeypatch, shape, cap):
    class MockAdapter:
        closed = False

        def close(self):
            self.closed = True

    flags = [
        "--engine", "spanner", "--datasets", "pokec", "--arith", "nra",
        "--nra-proposal", "--constraint", "D9", "--trend-epsilon", "25",
        "--template", str(shape), "--start-ids", "N25760",
    ]
    monkeypatch.setattr(sys, "argv", ["benchmark_millennium_queries.py", *flags])
    args = runner.parse_args()
    adapter = MockAdapter()
    monkeypatch.setattr(runner, "_build_adapter", lambda *_: adapter)
    monkeypatch.setattr(runner, "run_query_cases", lambda _adapter, cases, **_: cases)
    cases = runner.execute_work(args, runner.source_specs(), "spanner")
    assert adapter.closed
    assert len(cases) == 2
    for case in cases:
        metadata = case.metadata
        assert metadata["workload_variant"] == "nra-proposal"
        assert metadata["trend_epsilon"] == "25"
        assert metadata["path_mode"] == ("bounded_approximation" if cap else "unbounded")
        assert metadata["max_depth"] == metadata["bounded_max_hops_per_segment"] == cap
        assert len(metadata["query_sha256"]) == len(case.alternatives) == 1
        expected = build_source_remp(
            "pokec", "D9", shape, profile=metadata["profile"], start_node="?from",
            nra_proposal=True, trend_epsilon="25",
        )
        assert metadata["source_sha256"] == hashlib.sha256(expected.encode()).hexdigest()
