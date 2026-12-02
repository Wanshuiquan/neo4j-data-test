"""Small lifecycle checks for scripts/verify_duckpgq_drop_protocol.py.

These tests deliberately use ordinary DuckDB SQL.  They validate the worker,
deadline, generation, and temp-table lifecycle without requiring the optional
DuckPGQ extension or a large graph.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "verify_duckpgq_drop_protocol.py"
PYTHON = Path(os.environ.get("CPQ_DUCKPGQ_PYTHON", "/tmp/cpq-drop-validation-runtime/bin/python"))


@unittest.skipUnless(PYTHON.exists(), "DuckDB validation runtime is unavailable")
class DuckPgqDropProtocolTests(unittest.TestCase):
    def run_probe(self, cases, *, mode="both", timeout=5.0, memory_limit=0):
        with tempfile.TemporaryDirectory(prefix="cpq-drop-test-") as temp:
            root = Path(temp)
            database = root / "fixture.duckdb"
            queries = root / "queries.json"
            queries.write_text(json.dumps(cases), encoding="utf-8")
            command = [
                str(PYTHON), str(SCRIPT), "--database", str(database),
                "--queries", str(queries), "--mode", mode, "--read-write",
                "--timeout", str(timeout), "--startup-timeout", "10",
            ]
            if memory_limit:
                command += ["--memory-limit-bytes", str(memory_limit)]
            completed = subprocess.run(command, text=True, capture_output=True, timeout=30)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            return json.loads(completed.stdout)

    @staticmethod
    def normal_cases(count=2):
        return [
            {
                "id": str(i),
                "setup_sql": "CREATE OR REPLACE TEMP TABLE temp.main.cpq_millennium_adjacency AS SELECT 1 AS src",
                "query_sql": "SELECT src FROM temp.main.cpq_millennium_adjacency",
            }
            for i in range(count)
        ]

    def test_shared_reuses_generation_and_drops_temp_table(self):
        result = self.run_probe(self.normal_cases(), mode="shared")
        rows = result["modes"]["shared"]
        self.assertEqual([row["status"] for row in rows], ["ok", "ok"])
        self.assertEqual([row["generation"] for row in rows], [1, 1])
        self.assertTrue(all(row.get("cleanup") == "drop" for row in rows))
        self.assertEqual([row["record_count"] for row in rows], [1, 1])

    def test_isolated_starts_one_generation_per_case(self):
        result = self.run_probe(self.normal_cases(3), mode="isolated")
        rows = result["modes"]["isolated"]
        self.assertEqual([row["status"] for row in rows], ["ok"] * 3)
        self.assertEqual([row["generation"] for row in rows], [1, 2, 3])
        self.assertTrue(all(row.get("cleanup") == "drop" for row in rows))

    def test_missing_table_terminates_generation_and_next_case_recovers(self):
        cases = [
            {"id": "bad", "setup_sql": "", "query_sql": "SELECT * FROM temp.main.cpq_millennium_adjacency"},
            self.normal_cases(1)[0] | {"id": "good"},
        ]
        result = self.run_probe(cases, mode="shared")
        rows = result["modes"]["shared"]
        self.assertEqual(rows[0]["status"], "worker_exit")
        self.assertEqual(rows[0]["cleanup"], "process_terminated")
        self.assertEqual(rows[1]["status"], "ok")
        self.assertEqual(rows[1]["generation"], 2)

    def test_memory_limit_terminates_and_recovers_next_generation(self):
        cases = [
            {
                "id": "memory",
                "setup_sql": "CREATE OR REPLACE TEMP TABLE temp.main.cpq_millennium_adjacency AS SELECT 1 AS src",
                "query_sql": "SELECT i FROM range(1000000000) t(i)",
            },
            self.normal_cases(1)[0] | {"id": "recovered"},
        ]
        # The worker starts below this cap; the large fetch must cross it.
        result = self.run_probe(cases, mode="shared", timeout=10.0, memory_limit=64 * 1024 * 1024)
        rows = result["modes"]["shared"]
        self.assertEqual(rows[0]["status"], "memory_limit")
        self.assertEqual(rows[0]["cleanup"], "process_terminated")
        self.assertEqual(rows[1]["status"], "ok")
        self.assertEqual(rows[1]["generation"], 2)

    def test_query_deadline_terminates_worker(self):
        cases = [{
            "id": "slow",
            "setup_sql": "CREATE OR REPLACE TEMP TABLE temp.main.cpq_millennium_adjacency AS SELECT 1 AS src",
            # Deliberately large cross product; the short deadline should stop it.
            "query_sql": "SELECT count(*) FROM range(1000000000) a(i), range(100) b(j)",
        }]
        result = self.run_probe(cases, mode="shared", timeout=0.1)
        row = result["modes"]["shared"][0]
        self.assertEqual(row["status"], "timeout")
        self.assertEqual(row["cleanup"], "process_terminated")


if __name__ == "__main__":
    unittest.main()
