"""Real in-memory/file DuckDB integration checks for the migration entrypoint."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from benchmark_millennium_queries import _build_adapter, _dataset_config, _translator, execute_work, export_work, parse_args
from millennium_queries import source_specs
from prepare_millennium_duckdb import prepare


class MigrationRunnerTests(unittest.TestCase):
    def setUp(self):
        source_version = patch("benchmark_millennium_queries._load_query_suite", return_value=SimpleNamespace(WORKLOAD_VERSION=1))
        source_version.start()
        self.addCleanup(source_version.stop)
        self.temp = tempfile.TemporaryDirectory(prefix='cpq-runner-test-')
        self.root = Path(self.temp.name)
        self.qm = self.root / 'tiny.qm'
        self.qm.write_text('N0:person oid:10 iid:20\nN1:person oid:12 iid:21\nN2:tag oid:14 iid:22\nN3:tagclass oid:16 iid:23\nN0->N1:knows\nN1->N2:hasInterest\nN2->N3:hasType\n')
        self.db = self.root / 'fixture.duckdb'

    def tearDown(self):
        self.temp.cleanup()

    def args(self, **overrides):
        values = dict(engine='duckdb', datasets=['ldbc01'], arith='lra', query_profile='both',
                      duckdb_path=str(self.db), data_metadata=None, allow_unverified_data=True,
                      extension_directory=None, start_ids=['N0'], sample_size=1, seed=0,
                      max_depth=3, register_semantics='source', translator='legacy', timeout_seconds=10,
                      export_dir=self.root / 'export')
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_prepared_data_runs_all_lra_templates(self):
        metadata = prepare(self.qm, self.db, 'ldbc01', 'lra')
        self.assertEqual(metadata['nodes'], 4)
        self.assertEqual(metadata['edges'], 3)
        rows = execute_work(self.args(), source_specs(), 'sql')
        self.assertEqual(len(rows), 72)
        self.assertTrue(all(row['status'] == 'ok' for row in rows))
        self.assertTrue(all(row['timeout_seconds'] == 10 for row in rows))
        fixed = {row['constraint']: row for row in rows if row['template'] == 'regular03'}
        self.assertTrue(fixed['D1']['hit'])
        self.assertTrue(fixed['D2']['hit'])
        self.assertFalse(fixed['D3']['hit'])

    def test_prepare_uses_multiline_reader_for_duckdb(self):
        self.qm.write_text(
            'N0:person name:"Alice\n'
            'N123 continuation" oid:10 iid:20\n'
            'N1:person name:"Bob" oid:11 iid:21\n'
            'N0->N1:knows\n',
            encoding='utf-8',
        )
        metadata = prepare(self.qm, self.db, 'ldbc01', 'lra')
        self.assertEqual((metadata['nodes'], metadata['edges']), (2, 1))
        import duckdb
        with duckdb.connect(str(self.db), read_only=True) as con:
            self.assertEqual(con.execute("SELECT x FROM cpq_nodes WHERE qm_id='N0'").fetchone()[0], 10.0)

    def test_ldbc10_qm_duplicate_nodes_first_write_wins_and_metadata(self):
        self.qm.write_text(
            'N0:Person id:10 uid:20\n'
            'N0:Person id:999 uid:999\n'
            'N1:Person id:11 uid:21\n'
            'N0->N1:knows\n', encoding='utf-8')
        metadata = prepare(self.qm, self.db, 'ldbc10', 'lra')
        self.assertEqual((metadata['nodes'], metadata['edges'], metadata['duplicate_nodes_skipped']), (2, 1, 1))
        import duckdb
        with duckdb.connect(str(self.db), read_only=True) as con:
            self.assertEqual(con.execute("SELECT x,y FROM cpq_nodes WHERE qm_id='N0'").fetchone(), (10.0, 20.0))
            self.assertEqual(con.execute('SELECT count(*) FROM cpq_edges e LEFT JOIN cpq_nodes n ON n.id=e.src LEFT JOIN cpq_nodes m ON m.id=e.dst WHERE n.id IS NULL OR m.id IS NULL').fetchone()[0], 0)

    def test_non_ldbc10_qm_duplicate_nodes_still_fail(self):
        self.qm.write_text('N0:person oid:10 iid:20\nN0:person oid:99 iid:99\n')
        with self.assertRaisesRegex(ValueError, 'duplicate node ID'):
            prepare(self.qm, self.db, 'ldbc01', 'lra')

    def test_integer_precision_and_existing_database_refusal(self):
        self.qm.write_text('N0:person oid:9007199254740993 iid:1\n')
        prepare(self.qm, self.db, 'ldbc01', 'lia')
        import duckdb
        with duckdb.connect(str(self.db)) as con:
            self.assertEqual(con.execute('SELECT x FROM cpq_nodes').fetchone()[0], 9007199254740993)
        with self.assertRaises(FileExistsError):
            prepare(self.qm, self.db, 'ldbc01', 'lia')

    def test_reject_decimal_integer_input(self):
        self.qm.write_text('N0:person oid:0.5 iid:1\n')
        with self.assertRaisesRegex(ValueError, 'integer'):
            prepare(self.qm, self.db, 'ldbc01', 'lia')

    def test_integer_decimal_literals_are_exact_and_bounded(self):
        accepted = {
            '80113134.0': 80113134,
            '-0.0': 0,
            '9007199254740993.0': 9007199254740993,
            '9223372036854775807': 9223372036854775807,
            '-9223372036854775808': -9223372036854775808,
        }
        import duckdb
        for index, (raw, expected) in enumerate(accepted.items()):
            database = self.root / f'accepted-{index}.duckdb'
            self.qm.write_text(f'N0:person oid:{raw} iid:1\n')
            prepare(self.qm, database, 'ldbc01', 'lia')
            with duckdb.connect(str(database), read_only=True) as con:
                self.assertEqual(con.execute('SELECT x FROM cpq_nodes').fetchone()[0], expected)

    def test_integer_numeric_literals_reject_fraction_nan_strings_and_overflow(self):
        rejected = ('1.2', 'NaN', 'Infinity', 'not-a-number', '900abc',
                    '9223372036854775808.0', '-9223372036854775809.0')
        for index, raw in enumerate(rejected):
            database = self.root / f'rejected-{index}.duckdb'
            self.qm.write_text(f'N0:person oid:{raw} iid:1\n')
            with self.assertRaises(ValueError):
                prepare(self.qm, database, 'ldbc01', 'lia')

    def test_reject_mismatched_mode(self):
        prepare(self.qm, self.db, 'ldbc01', 'lra')
        metadata = self.root / 'metadata.json'
        metadata.write_text(json.dumps({'dataset': 'ldbc01', 'numeric_mode': 'REAL', 'scale': 1}))
        with self.assertRaisesRegex(ValueError, 'numeric_mode'):
            args = self.args(arith='lia', data_metadata=metadata)
            _build_adapter(args, _dataset_config('ldbc01', source_specs()['ldbc01'], 10), source_specs()['ldbc01'])

    def test_export_all_288_combinations(self):
        args = self.args(arith='all', max_depth=1)
        self.assertEqual(export_work(args, source_specs(), 'sqlpgq'), 288)
        manifests = [json.loads(p.read_text()) for p in args.export_dir.glob('*.json')]
        self.assertEqual({m['constraint'] for m in manifests}, {f'D{i}' for i in range(1, 13)})
        self.assertEqual({m['dialect'] for m in manifests}, {'sqlpgq'})
        self.assertTrue(all(m['start_id'] == 'N0' for m in manifests))
        with self.assertRaises(FileExistsError):
            export_work(args, source_specs(), 'sqlpgq')

    def test_default_is_unbounded(self):
        with patch.object(sys, 'argv', ['benchmark_millennium_queries.py']):
            args = parse_args()
            self.assertIsNone(args.max_depth)
            self.assertEqual(_translator(args), 'remp')
        prepare(self.qm, self.db, 'ldbc01', 'lra')
        rows = execute_work(self.args(max_depth=None), source_specs(), 'sql')
        self.assertEqual(len(rows), 72)
        self.assertTrue(all(r['status'] == 'ok' and r['max_depth'] is None
                            and r['path_mode'] == 'unbounded' for r in rows))

    def test_unbounded_export_preserves_mode(self):
        args = self.args(arith='all', max_depth=None)
        self.assertEqual(export_work(args, source_specs(), 'cypher'), 288)
        manifests = [json.loads(p.read_text()) for p in args.export_dir.glob('*.json')]
        self.assertTrue(all(m['max_depth'] is None and m['path_mode'] == 'unbounded'
                            and m['status'] == 'ready' for m in manifests))
        repeated = next(m for m in manifests if m['constraint'] == 'D1'
                        and m['template'] == 'regular02')
        self.assertIn('*0..]', (args.export_dir / repeated['query_file']).read_text())

    def test_gql_never_silently_truncates_unbounded_queries(self):
        args = self.args(max_depth=None)
        self.assertEqual(export_work(args, source_specs(), 'gql'), 72)
        manifests = [json.loads(p.read_text()) for p in args.export_dir.glob('*.json')]
        unsupported = [m for m in manifests if m['status'] == 'unsupported']
        self.assertEqual(len(unsupported), 48)
        self.assertEqual(args.unsupported_exports, 48)
        self.assertTrue(all(m['query_file'] is None and m['error'] for m in unsupported))
        self.assertTrue(all(m['max_depth'] is None for m in manifests))
        with self.assertRaises(FileExistsError):
            export_work(args, source_specs(), 'gql')

    def test_v2_rejects_legacy_translation(self):
        with patch("benchmark_millennium_queries._load_query_suite", return_value=SimpleNamespace(WORKLOAD_VERSION=2)):
            with self.assertRaisesRegex(ValueError, 'requires --translator remp'):
                export_work(self.args(), source_specs(), 'sql')


if __name__ == '__main__':
    unittest.main()
