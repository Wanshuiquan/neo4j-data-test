import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from benchmark_core import DatasetConfig
from millennium_queries import Step, UnsupportedUnboundedError, branches, graph_branch, source_specs
from spanner_omni_adapter import SpannerOmniAdapter


class FakeSnapshot:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []
    def __enter__(self):
        return self
    def __exit__(self, *_):
        return False
    def execute_sql(self, query, **kwargs):
        self.calls.append((query, kwargs))
        return self.rows


class FakeDatabase:
    def __init__(self, snapshot):
        self._snapshot = snapshot
    def snapshot(self):
        return self._snapshot


class FakeInstance:
    def __init__(self, database):
        self._database = database
    def database(self, _):
        return self._database


class FakeClient:
    def __init__(self, database):
        self._database = database
    def instance(self, _):
        return FakeInstance(self._database)


def test_adapter_uses_request_options_and_parameterized_start():
    snap = FakeSnapshot([(1,)])
    adapter = SpannerOmniAdapter(client=FakeClient(FakeDatabase(snap)), container=None)
    result = adapter.execute_compiled_query("GRAPH cpq_graph MATCH (n) RETURN 1", "N0", 2, DatasetConfig("d", "p", "p", "a", "b", "c", "x"), "regular01", "1")
    assert result.status == "ok"
    kwargs = snap.calls[-1][1]
    assert kwargs["params"] == {"start_id": "N0"}
    assert kwargs["request_options"]["request_tag"].startswith("cpq-")
    assert len(kwargs["request_options"]["request_tag"]) <= 50


def test_native_count_mismatch_is_rejected():
    snap = FakeSnapshot([(2, 3), ("people", 2), ("follow", 3)])
    adapter = SpannerOmniAdapter(client=FakeClient(FakeDatabase(snap)), container=None)
    with pytest.raises(ValueError, match="native nodes mismatch"):
        adapter.validate_native_counts({"nodes": 1, "edges": 3})


def test_spanner_query_uses_normalized_properties_and_lower_dynamic_labels():
    spec = source_specs()["pokec"]
    query = graph_branch(spec, "D1", (Step(1, 1),), dialect="spanner")
    assert "n0.x" in query and "n1.y" in query
    assert "n0.label = 'people'" in query
    assert "e1.kind = 'follow'" in query


@pytest.mark.parametrize("template", range(1, 13))
def test_spanner_all_regular_templates_have_unbounded_query_shape(template):
    spec = source_specs()["pokec"]
    queries = branches(spec, "D1", template, dialect="spanner")
    assert queries
    assert all("@start_id" in query for query in queries)
    if template not in (3, 7, 8, 9):
        assert all("MATCH ANY (" in query for query in queries)
        assert all("((s)((u)-[e]->(v)){1,100}(t)" in query or "MATCH ANY (s WHERE" in query for query in queries)
    if template in (2, 5, 11):
        assert any("MATCH ANY (s WHERE" in query for query in queries)


@pytest.mark.parametrize("constraint", [f"D{i}" for i in range(1, 13)])
def test_spanner_all_constraints_and_templates_generate(constraint):
    spec = source_specs()["pokec"]
    for template in range(1, 13):
        queries = branches(spec, constraint, template, dialect="spanner")
        assert queries, (constraint, template)
        assert all("@start_id" in query for query in queries)


def test_spanner_regex_predicate_fingerprints_are_complete():
    spec = source_specs()["pokec"]
    expected = {
        1: ["ARRAY_LENGTH(e) >= 1", "ARRAY_FIRST(e).kind", "i >= 1 AND x.kind"],
        2: ["ARRAY_LENGTH(e) >= 1", "x.kind <>"],
        3: ["ARRAY_LENGTH(e) = 3", "e[OFFSET(1)].kind"],
        4: ["ARRAY_LAST(e).kind", "i < ARRAY_LENGTH(e)-1"],
        5: ["NOT IN", "ARRAY_FILTER"],
        6: ["x.kind <>"],
        7: ["BETWEEN 1 AND 3", "ARRAY_FIRST(e).kind"],
        8: ["= 2", "IN"],
        9: ["BETWEEN 1 AND 3", "ARRAY_LAST(e).kind"],
        10: ["ARRAY_LENGTH(e)=1", "i >= 1 AND x.kind"],
        11: ["ARRAY_FILTER(e", "i >= 1 AND x.kind"],
        12: ["ARRAY_LENGTH(e) >= 2", "ARRAY_FILTER(e"],
    }
    for template, fragments in expected.items():
        query = branches(spec, "D1", template, dialect="spanner")[0]
        if template in (3, 7, 8, 9):
            assert "RETURN 1 AS hit" in query
        else:
            assert all(fragment in query for fragment in fragments), (template, fragments, query)


def test_spanner_transition_parentheses_and_single_array_filter():
    spec = source_specs()["pokec"]
    for constraint in [f"D{i}" for i in range(1, 13)]:
        for template in range(1, 13):
            for query in branches(spec, constraint, template, dialect="spanner"):
                text = query.split("RETURN", 1)[0]
                assert text.count("(") == text.count(")"), (constraint, template, text)
                if "MATCH ANY (" in text and "MATCH ANY (s WHERE" not in text:
                    assert "ARRAY_FILTER(GENERATE_ARRAY" in text
                    assert "LOGICAL_AND(ARRAY_TRANSFORM(e" not in text


def test_spanner_d456_use_violation_filters():
    spec = source_specs()["pokec"]
    for constraint, forbidden in (("D4", "LOGICAL_AND(ARRAY_TRANSFORM"), ("D5", "LOGICAL_AND(ARRAY_TRANSFORM"), ("D6", "LOGICAL_AND(ARRAY_TRANSFORM")):
        query = branches(spec, constraint, 2, dialect="spanner")[0]
        assert forbidden not in query
        assert "ARRAY_LENGTH(ARRAY_FILTER" in query


def test_spanner_d123_threshold_fingerprints():
    spec = source_specs()["pokec"]
    d1 = branches(spec, "D1", 2, dialect="spanner")[0]
    d2 = branches(spec, "D2", 2, dialect="spanner")[0]
    d3 = branches(spec, "D3", 2, dialect="spanner")[0]
    assert "MAX(ABS(v.x-CAST(s.x AS INT64))+ABS(v.y-CAST(s.y AS INT64)))" in d1
    r2 = format(float(spec.two_d_threshold), ".15g")
    r = format(float(spec.scalar_threshold), ".15g")
    gap = format(float(spec.end_gap), ".15g")
    assert "MAX(ABS(v.x-CAST(s.x AS INT64))+ABS(v.y-CAST(s.y AS INT64)))" in d2 and f"<= {r2}" in d2
    assert "MAX(v.x)" in d3 and "MIN(v.x)" in d3 and f"-{r}" in d3


def test_spanner_final_array_and_constraint_invariants():
    spec = source_specs()["pokec"]
    for template in range(1, 13):
        for query in branches(spec, "D1", template, dialect="spanner"):
            assert "ARRAY_SLICE(e,2)" not in query
            assert "ARRAY_SLICE(e,1)" not in query
    d1 = branches(spec, "D1", 2, dialect="spanner")[0]
    d3 = branches(spec, "D3", 2, dialect="spanner")[0]
    assert "MAX(ABS(v.x-CAST(s.x AS INT64))+ABS(v.y-CAST(s.y AS INT64)))" in d1
    assert "MAX(v.x)" in d3 and "MIN(v.x)" in d3 and "ARRAY_TRANSFORM(v" not in d3
    d4 = branches(spec, "D4", 2, dialect="spanner")[0]
    d5 = branches(spec, "D5", 2, dialect="spanner")[0]
    assert "SAFE_OFFSET(i-1)" in d4 and "ARRAY_LAST(v).x-s.x" in d4
    assert "GREATEST(1, GREATEST" in d5 and "SAFE_OFFSET(i-1)" in d5
    d11 = branches(spec, "D11", 2, dialect="spanner")[0]
    assert "z.y-s.y" not in d11


def test_spanner_generator_has_no_undefined_scaffold_or_alternation():
    spec = source_specs()["pokec"]
    for template in range(1, 13):
        for query in branches(spec, "D1", template, dialect="spanner"):
            assert "EVERY(" not in query and "LAG(" not in query
            assert "|" not in query
            assert "v2" not in query and "v3" not in query


def test_spanner_unbounded_constraint_is_inside_any_wrapper():
    query = branches(source_specs()["pokec"], "D1", 2, dialect="spanner")[0]
    assert query.index("MATCH ANY (") < query.index("WHERE") < query.index("RETURN")


@pytest.mark.parametrize("template", (3, 7, 8, 9))
def test_spanner_star_free_templates_are_exact_finite_walk_branches(template):
    spec = source_specs()["pokec"]
    queries = branches(spec, "D1", template, dialect="spanner")
    assert queries
    assert all("ANY" not in query.upper() for query in queries)
    assert all("RETURN 1 AS hit" in query for query in queries)


def test_spanner_fixed_branch_preserves_longer_walk_shape():
    spec = source_specs()["pokec"]
    query = graph_branch(spec, "D1", tuple(Step(1, 1) for _ in range(9)), dialect="spanner", start_id=None)
    assert query.count("MATCH") == 1
    assert query.count("-[e") == 9
    assert "@start_id" in query

def test_spanner_d456_use_new_interval_semantics():
    spec = source_specs()["ldbc01"]
    for constraint in ("D4", "D5", "D6"):
        for template in (3, 7, 8, 9):
            queries = branches(spec, constraint, template, dialect="spanner")
            assert queries and all("MOD(" not in query and "2*" not in query for query in queries)
            assert all("SAFE_OFFSET" in query or "ARRAY_LENGTH(v)" not in query for query in queries)


def test_spanner_rejects_removed_d13():
    spec = source_specs()["pokec"]
    with pytest.raises(ValueError, match="Unknown constraint"):
        branches(spec, "D13", 1, dialect="spanner")

def test_spanner_regular01_accepts_single_a_b_or_c_then_c_tail():
    q = branches(source_specs()["pokec"], "D1", 1, dialect="spanner")[0]
    assert "ARRAY_LENGTH(e) >= 1" in q and "ARRAY_FIRST(e).kind IN" in q
    assert "i >= 1 AND x.kind" in q


def test_spanner_telecom_integer_threshold_is_scaled():
    q = branches(source_specs()["telecom"], "D4", 2, dialect="spanner")[0]
    assert "100" in q


def test_unbounded_d6_drift_guard_is_complex_only():
    from millennium_unbounded_cypher import unbounded_cypher
    from millennium_unbounded_spanner import unbounded_spanner
    spec = source_specs()["pokec"]
    for builder in (unbounded_cypher, unbounded_spanner):
        simple = builder(spec, "D6", 2, profile="simple")[0]
        complex_q = builder(spec, "D6", 2, profile="complex")[0]
        if builder is unbounded_cypher:
            drift = "abs(v.x - head(vals).x)"
        else:
            drift = "ABS(z.x-s.x)"
        assert drift not in simple
        assert drift in complex_q


def test_spanner_complex_d123_have_consuming_drift_guards():
    spec = source_specs()["pokec"]
    for c in ("D1", "D2", "D3"):
        q = branches(spec, c, 2, dialect="spanner", profile="complex")[0]
        assert "ARRAY_FILTER(v" in q and "s.x" in q


def test_full_launcher_does_not_accept_unsupported_as_complete():
    script = (ROOT / "scripts" / "run_millennium_full.sh").read_text()
    assert 'allowed.add("unsupported")' not in script


def test_spanner_branch_keeps_parameter_placeholder():
    spec = source_specs()["pokec"]
    query = graph_branch(spec, "D1", (Step(1, 1),), dialect="spanner", start_id=None)
    assert "N0" not in query


def test_schema_admin_api_splits_ddl_and_waits_for_operation(tmp_path):
    from apply_spanner_omni_schema import apply_schema, split_ddl
    schema = tmp_path / "schema.sql"
    schema.write_text("CREATE TABLE a (id INT64 NOT NULL) PRIMARY KEY (id);\nCREATE INDEX i ON a(id);\n")
    class Operation:
        def __init__(self): self.timeout = None
        def result(self, timeout=None): self.timeout = timeout
    class Database:
        def __init__(self): self.statements = None; self.operation = Operation()
        def update_ddl(self, statements): self.statements = statements; return self.operation
    class Instance:
        def __init__(self, db): self.db = db
        def database(self, _): return self.db
    class Client:
        def __init__(self, db): self.db = db
        def instance(self, _): return Instance(self.db)
    db = Database()
    statements = apply_schema(schema, "cpq", client=Client(db), timeout=17)
    assert statements == split_ddl(schema.read_text())
    assert db.statements == statements
    assert db.operation.timeout == 17


def test_sharded_import_bundle_has_ordered_node_and_edge_manifests(tmp_path):
    import duckdb
    from prepare_spanner_omni_import import prepare
    db = tmp_path / "source.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE cpq_nodes(id INT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
        con.execute("INSERT INTO cpq_nodes VALUES (2, 'N2', '|post|', 2, 2), (1, 'N1', '|person|', 1, 1)")
        con.execute("CREATE TABLE cpq_edges(src INT, dst INT, id INT, kind VARCHAR)")
        con.execute("INSERT INTO cpq_edges VALUES (1, 2, 1, 'knows')")
        con.execute("CREATE TABLE cpq_metadata(key VARCHAR, value VARCHAR)")
        con.execute("INSERT INTO cpq_metadata VALUES ('dataset', 'smoke')")
    out = tmp_path / "bundle"
    meta = prepare(db, out, "REAL", dataset="smoke", target_database="cpq_smoke", shard_rows=1)
    assert meta["native_import"]["node_shards"] == 2
    assert meta["native_import"]["edge_shards"] == 1
    assert [p.name for p in sorted((out / "nodes").glob("cpq_nodes-*.csv"))] == ["cpq_nodes-000000.csv", "cpq_nodes-000001.csv"]
    assert (out / "nodes" / "csv-export.json").exists()
    assert (out / "edges" / "csv-export.json").exists()
    top = json.loads((out / "manifest.json").read_text())
    assert len(top["tables"][0]["file_patterns"]) == 2
    assert len(top["tables"][1]["file_patterns"]) == 1
    assert meta["native_import"]["node_manifest_uri"].endswith("/nodes/csv-export.json")
    assert meta["native_import"]["edge_manifest_uri"].endswith("/edges/csv-export.json")


def test_empty_graph_is_rejected_before_sharding(tmp_path):
    import duckdb
    from prepare_spanner_omni_import import prepare
    db = tmp_path / "empty.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE cpq_nodes(id INT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
        con.execute("CREATE TABLE cpq_edges(src INT, dst INT, id INT, kind VARCHAR)")
    with pytest.raises(ValueError, match="Cannot prepare empty graph"):
        prepare(db, tmp_path / "bundle", "REAL", dataset="empty", target_database="cpq_empty", shard_rows=1)


def test_full_launcher_resume_reuses_valid_bundle_and_rejects_mismatch():
    script = (ROOT / "scripts" / "run_millennium_full.sh").read_text()
    assert "RESUME existing Spanner bundle" in script
    assert "${phase}.done" in script and "${phase}.last" in script
    assert "${phase}.op" in script and "op_file" in script
    assert "normalize_spanner_output" in script
    assert "normalized_status=$(normalize_spanner_output" in script
    assert "done:[[:space:]]*true" in script
    assert "error:[[:space:]]*null" in script
    assert 'docker inspect "${SPANNER_CONTAINER}"' in script
    assert "Reusing running Spanner Omni container" in script
    assert "Starting existing Spanner Omni container" in script
    assert 'docker start "${SPANNER_CONTAINER}"' in script
    assert "schema_marker" in script and "INFORMATION_SCHEMA.PROPERTY_GRAPHS" in script
    assert "Unable to verify Spanner property graph; refusing unsafe resume" in script
    assert "schema_marker}.tmp" in script and "mv -f" in script
    assert "Spanner bundle is incomplete; refusing unsafe resume" in script
    assert "Spanner bundle metadata mismatch" in script
    assert "target database is missing; refusing unsafe resume" in script
    # A resumed node phase must be able to reach the edge phase without
    # re-creating the database or re-applying schema.
    resume_block = script.split("if [[ -e \"${bundle}\" ]]; then", 1)[1].split("else", 1)[0]
    assert "databases create" not in resume_block
    assert "apply_spanner_omni_schema.py" not in resume_block


def test_spanner_profile_and_register_semantics_change_predicates():
    spec = source_specs()["ldbc01"]
    simple = branches(spec, "D7", 2, dialect="spanner", profile="simple")[0]
    complex_q = branches(spec, "D7", 2, dialect="spanner", profile="complex")[0]
    source = branches(spec, "D1", 2, dialect="spanner", register_semantics="source")[0]
    intended = branches(spec, "D1", 2, dialect="spanner", register_semantics="intended")[0]
    assert "ARRAY_LENGTH(ARRAY_FILTER(v, (z,i) -> z.x-" not in simple
    assert "ARRAY_LENGTH(ARRAY_FILTER(v, (z,i) -> z.x-" in complex_q
    assert "v[OFFSET(0)].x >= CAST(s.x AS INT64)" in complex_q
    assert "v[OFFSET(0)].y >= CAST(s.y AS INT64)" in complex_q
    assert "CAST(s.x AS INT64)" in source and "CAST(s.x AS INT64)" not in intended


def test_spanner_d6_and_d8_use_start_registers():
    spec = source_specs()["ldbc01"]
    d6 = branches(spec, "D6", 2, dialect="spanner")[0]
    d8 = branches(spec, "D8", 2, dialect="spanner")[0]
    assert "GENERATE_ARRAY(0" in d6 and "SAFE_OFFSET(i-1)" in d6
    assert "ARRAY_FILTER(v" in d8 and "CAST(s.x AS INT64)" in d8


def test_spanner_d1_d3_complex_are_consumed_only_and_d3_endpoint_slots():
    spec = source_specs()["pokec"]
    d1 = branches(spec, "D1", 2, dialect="spanner", profile="complex")[0]
    d3_simple = branches(spec, "D3", 2, dialect="spanner", profile="simple")[0]
    d3_complex = branches(spec, "D3", 2, dialect="spanner", profile="complex")[0]
    assert "MAX(ABS(v.x-CAST(s.x AS INT64))+ABS(v.y-CAST(s.y AS INT64)))" in d1
    assert "GREATEST(CAST(s.x AS INT64), MAX(v.x))" in d3_simple and "LEAST(CAST(s.x AS INT64), MIN(v.x))" in d3_simple
    assert "ARRAY_TRANSFORM(v, z -> z.x)" not in d3_complex
    assert "MAX(ARRAY_TRANSFORM" not in d3_complex and "MIN(ARRAY_TRANSFORM" not in d3_complex
    q = branches(spec, "D3", 10, dialect="spanner", profile="complex")[0]
    assert "ARRAY_LAST(e).kind" in q and "<= ARRAY_LAST(v).x" in q
    q = branches(spec, "D3", 12, dialect="spanner", profile="complex")[0]
    assert "ARRAY_MIN(ARRAY_TRANSFORM(ARRAY_FILTER(v" in q
    q = branches(spec, "D3", 2, dialect="spanner", profile="complex")[0]
    assert "z-100" not in q


def test_cypher_d5_d6_use_reduce_for_scalar_extrema():
    from millennium_unbounded_cypher import unbounded_cypher
    spec = source_specs()["pokec"]
    for constraint in ("D5", "D6"):
        query = unbounded_cypher(spec, constraint, 2)[0]
        assert "min(" not in query and "max(" not in query
        assert "reduce(m =" in query


def test_spanner_d456_have_no_lambda_horizontal_extrema():
    spec = source_specs()["pokec"]
    for constraint in ("D4", "D5", "D6"):
        for template in range(1, 13):
            for query in branches(spec, constraint, template, dialect="spanner"):
                assert "MIN(ARRAY_TRANSFORM" not in query
                assert "MAX(ARRAY_TRANSFORM" not in query
                assert "MIN(ARRAY_FILTER" not in query
                assert "MAX(ARRAY_FILTER" not in query
                assert "REDUCE(" not in query


def test_spanner_d6_cross_uses_start_for_i_zero_without_reduce():
    query = branches(source_specs()["pokec"], "D6", 2, dialect="spanner")[0]
    assert "ARRAY_LENGTH(v) >= 1" in query
    assert "IF(i=0, s.x, v[SAFE_OFFSET(i-1)].x)" in query
    assert "REDUCE(" not in query
    assert "GREATEST(1, IF(i=0" in query
    assert "LEAST(100, v[SAFE_OFFSET(i)].x, ARRAY_LAST(v).x)" in query


def test_spanner_d6_regular03_eliminates_target_enumeration():
    spec = source_specs()["pokec"]
    query = branches(spec, "D6", 3, dialect="spanner", profile="complex")[0]
    # The finite three-hop branch should use one interval per crossing, not
    # an OR over target-boundary candidates (which exceeded Omni's limit).
    assert len(query) < 2000
    assert "GREATEST(" not in query and "LEAST(" not in query
    assert query.count("1 <= ") >= 3
    assert "target" not in query.lower()


def test_finite_d6_regular03_shape_is_portable_across_dialects():
    spec = source_specs()["pokec"]
    steps = (Step(1, 1), Step(2, 2), Step(3, 3))
    for dialect in ("cypher", "gql", "spanner"):
        query = graph_branch(spec, "D6", steps, dialect=dialect, profile="complex")
        assert "GREATEST(" not in query and "LEAST(" not in query
        assert "target" not in query.lower()
        assert len(query) < 2500
