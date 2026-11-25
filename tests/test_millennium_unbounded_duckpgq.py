"""Optional native DuckPGQ 1.4.4 result checks.

Run with /tmp/cpq-duckpgq-venv-144/bin/python.  The regular test suite uses
DuckDB SQL; this file verifies that GRAPH_TABLE materialization produces the
same fixed-point result.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from millennium_queries import FAMILIES, PROPERTY_GRAPH_DDL, source_specs
from millennium_unbounded_sql import unbounded_sql

EXTENSION = Path("/tmp/cpq-duckpgq-ext-144/v1.4.4/linux_amd64/duckpgq.duckdb_extension")


def _db(values, edges):
    con = duckdb.connect()
    con.execute("SET extension_directory='/tmp/cpq-duckpgq-ext-144'")
    con.execute(f"LOAD '{EXTENSION}'")
    con.execute("CREATE TABLE cpq_nodes(id BIGINT, qm_id VARCHAR, labels VARCHAR, x DOUBLE, y DOUBLE)")
    con.execute("CREATE TABLE cpq_edges(id BIGINT, src BIGINT, dst BIGINT, kind VARCHAR)")
    con.executemany("INSERT INTO cpq_nodes VALUES (?, ?, ?, ?, ?)", [
        (i, "s0" if i == 0 else f"n{i}", "|people|", float(x), float(y))
        for i, (x, y) in enumerate(values)])
    con.executemany("INSERT INTO cpq_edges VALUES (?, ?, ?, ?)", edges)
    con.execute(PROPERTY_GRAPH_DDL)
    return con


def _hit(con, query):
    return bool(con.execute(query).fetchone())


class NativeDuckPGQUnboundedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if duckdb.__version__ != '1.4.4':
            raise unittest.SkipTest('Native DuckPGQ fixture requires DuckDB 1.4.4; incompatible versions may crash')
        if not EXTENSION.is_file():
            raise unittest.SkipTest(f"DuckPGQ extension missing: {EXTENSION}")
        cls.spec = source_specs()["pokec"]

    def test_all_constraints_profiles_templates_match_sql(self):
        values = [(0, 0), (1, -1), (2, 2), (3, -3)]
        edges = []
        eid = 1
        for src in range(3):
            for dst in range(src + 1, 4):
                for kind in ("Follow", "Favorite", "FollowAnonymously"):
                    edges.append((eid, src, dst, kind))
                    eid += 1
        con = _db(values, edges)
        comparisons = 0
        for constraint in sum(FAMILIES.values(), ()):
            for profile in ("simple", "complex"):
                for template in range(1, 13):
                    sql_hit = _hit(con, unbounded_sql(self.spec, constraint, template,
                                                       start_id="s0", dialect="sql",
                                                       profile=profile)[0])
                    pgq_hit = _hit(con, unbounded_sql(self.spec, constraint, template,
                                                       start_id="s0", dialect="sqlpgq",
                                                       profile=profile)[0])
                    self.assertEqual(pgq_hit, sql_hit, (constraint, profile, template))
                    comparisons += 1
        self.assertEqual(comparisons, 12 * 2 * 12)
        con.close()

    def test_thirteen_hop_and_negative_cycle(self):
        values = [(0, 0)] * 14
        edges = [(i + 1, i, i + 1, "Follow") for i in range(12)]
        edges.append((100, 12, 13, "Favorite"))
        con = _db(values, edges)
        pgq = unbounded_sql(self.spec, "D1", 4, start_id="s0", dialect="sqlpgq", profile="simple")[0]
        sql = unbounded_sql(self.spec, "D1", 4, start_id="s0", dialect="sql", profile="simple")[0]
        self.assertEqual(_hit(con, pgq), _hit(con, sql))
        self.assertTrue(_hit(con, pgq))
        con.close()

        values = [(0, 0), (1000, 1000), (2000, 2000), (3000, 3000)]
        edges = [(i + 1, i, i + 1, "Follow") for i in range(3)]
        edges += [(10, 0, 0, "Follow"), (11, 1, 0, "Follow"),
                  (12, 2, 1, "Follow"), (13, 3, 2, "Follow")]
        con = _db(values, edges)
        pgq = unbounded_sql(self.spec, "D3", 4, start_id="s0", dialect="sqlpgq", profile="simple")[0]
        sql = unbounded_sql(self.spec, "D3", 4, start_id="s0", dialect="sql", profile="simple")[0]
        self.assertEqual(_hit(con, pgq), _hit(con, sql))
        self.assertFalse(_hit(con, pgq))
        con.close()


if __name__ == "__main__":
    unittest.main()
