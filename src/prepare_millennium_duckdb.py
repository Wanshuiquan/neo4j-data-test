#!/usr/bin/env python3
"""Build a new normalized SQL/PGQ database from an exact source .qm file.

No integer conversion is performed here: use the source runner's converted
QM file for INT experiments, including telecom's decimal-attribute x1000 rule.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path

from convert_qm_to_csv import iter_qm_records, parse_qm_line
from millennium_queries import ALIASES, source_specs



def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _quote_ident(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _manifest_expected(info: dict, mapping: dict, filename: str, key: str):
    value = info.get(key)
    if value is None:
        value = info.get('row_count' if key == 'rows' else 'sha256sum')
    if value is None:
        value = mapping.get(filename)
    return value


def _prepare_from_csv(con, bundle: Path, dataset: str, arith: str, spec, qm: Path) -> tuple[int, int, dict]:
    """Load a validated CSV bundle with DuckDB SQL, preserving the QM schema."""
    integer = arith in ('lia', 'nia')
    asset = 'soc-pokec' if dataset == 'pokec' else ('icij-paradise' if dataset == 'paradise' else dataset)
    expected_bundle = asset + ('-integer' if integer else '')
    manifest_path = bundle / 'manifest.json'
    if not manifest_path.is_file():
        raise ValueError(f'Missing CSV manifest: {manifest_path}')
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    if manifest.get('dataset') != expected_bundle:
        raise ValueError(f'CSV manifest dataset mismatch: expected {expected_bundle}')
    if manifest.get('mode') is not None and manifest['mode'] != ('int' if integer else 'real'):
        raise ValueError('CSV manifest mode mismatch')
    if manifest.get('arith') is not None and manifest['arith'] not in (arith, 'all'):
        raise ValueError('CSV manifest arithmetic mode mismatch')
    if manifest.get('attr1') is not None and manifest['attr1'] != spec.attr1:
        raise ValueError('CSV manifest attr1 mismatch')
    if manifest.get('attr2') is not None and manifest['attr2'] != spec.attr2:
        raise ValueError('CSV manifest attr2 mismatch')
    source_qm_hash = _sha256_file(qm)
    if manifest.get('source_qm_sha256') is not None and manifest['source_qm_sha256'] != source_qm_hash:
        raise ValueError('CSV manifest source QM SHA-256 mismatch')

    node_entries = list(manifest.get('nodes', {}).values())
    edge_entries = list(manifest.get('relationships', {}).values())
    if not node_entries or not edge_entries:
        raise ValueError('CSV manifest must contain nodes and relationships')
    hash_mapping = manifest.get('file_hashes', {})
    row_mapping = manifest.get('row_counts', {})
    files = []
    for role, entries in (('node', node_entries), ('edge', edge_entries)):
        for entry in entries:
            filename = entry.get('file')
            if not filename or Path(filename).name != filename:
                raise ValueError(f'Invalid CSV file name in manifest: {filename}')
            path = bundle / filename
            if not path.is_file():
                raise ValueError(f'Missing CSV file listed in manifest: {path}')
            digest = _sha256_file(path)
            rows = sum(1 for _ in path.open(encoding='utf-8', newline='')) - 1
            expected_hash = _manifest_expected(entry, hash_mapping, filename, 'sha256')
            expected_rows = _manifest_expected(entry, row_mapping, filename, 'rows')
            if expected_hash is not None and str(expected_hash) != digest:
                raise ValueError(f'CSV SHA-256 mismatch for {filename}')
            if expected_rows is not None and int(expected_rows) != rows:
                raise ValueError(f'CSV row count mismatch for {filename}')
            files.append((role, entry, path, digest, rows))

    node_labels = {entry.get('label') for entry in node_entries}
    missing_labels = set(spec.node_labels) - node_labels
    if missing_labels:
        raise ValueError(f'CSV manifest missing node labels: {sorted(missing_labels)}')
    for entry in node_entries:
        properties = {item.get('name'): item.get('type') for item in entry.get('properties', [])}
        for attr in (spec.attr1, spec.attr2):
            if attr not in properties:
                raise ValueError(f'CSV node table {entry.get("label")} lacks required attribute {attr}')
            if integer and properties[attr] != 'integer':
                raise ValueError(f'INT CSV attribute {attr} is not integer')
            if not integer and properties[attr] not in ('integer', 'float'):
                raise ValueError(f'REAL CSV attribute {attr} is not numeric')

    views = []
    actual_file_rows = {}
    for index, (role, entry, path, _, _) in enumerate(files):
        view = f'_cpq_csv_{role}_{index}'
        sql_path = _sql_literal(str(path.resolve()))
        con.execute(
            f'CREATE OR REPLACE TEMP VIEW {_quote_ident(view)} AS '
            f'SELECT * FROM read_csv_auto({sql_path}, header=true, all_varchar=true)'
        )
        columns = {row[0] for row in con.execute(f'DESCRIBE {_quote_ident(view)}').fetchall()}
        actual_rows = con.execute(f'SELECT count(*) FROM {_quote_ident(view)}').fetchone()[0]
        expected_rows = _manifest_expected(entry, row_mapping, path.name, 'rows')
        if expected_rows is not None and int(expected_rows) != actual_rows:
            raise ValueError(f'CSV row count mismatch for {path.name}')
        actual_file_rows[path.name] = actual_rows
        views.append((role, entry, view, columns))

    node_count = edge_count = 0
    source_edge_rows = dangling_edges_skipped = invalid_edge_rows = 0
    duplicate_nodes_skipped = 0
    # Keep source file/view order in a staging ordinal.  The final QUALIFY is
    # first-write-wins for LDBC10 only; later rows are skipped.
    con.execute(f'CREATE TEMP TABLE _cpq_csv_nodes (id BIGINT, qm_id VARCHAR, labels VARCHAR, x {"BIGINT" if integer else "DOUBLE"}, y {"BIGINT" if integer else "DOUBLE"}, source_order BIGINT)')
    source_order = 0
    for role, entry, view, columns in views:
        if role != 'node':
            continue
        label = entry['label']
        def attr_expr(name):
            if name not in columns:
                return 'NULL'
            target = 'BIGINT' if integer else 'DOUBLE'
            return f'TRY_CAST(NULLIF({_quote_ident(name)}, \'\') AS {target})'
        count = con.execute(f'SELECT count(*) FROM {_quote_ident(view)}').fetchone()[0]
        con.execute(
            f'INSERT INTO _cpq_csv_nodes '
            f'SELECT TRY_CAST(substr({_quote_ident("qm_id")}, 2) AS BIGINT), '
            f'{_quote_ident("qm_id")}, {_sql_literal("|" + label + "|")}, '
            f'{attr_expr(spec.attr1)}, {attr_expr(spec.attr2)}, '
            f'row_number() OVER () - 1 + {source_order} '
            f'FROM {_quote_ident(view)}'
        )
        source_order += count

    null_nodes = con.execute('SELECT count(*) FROM _cpq_csv_nodes WHERE id IS NULL OR qm_id IS NULL').fetchone()[0]
    duplicate_total = con.execute('SELECT coalesce(sum(group_count - 1), 0) FROM (SELECT count(*) AS group_count FROM _cpq_csv_nodes GROUP BY qm_id HAVING count(*) > 1)').fetchone()[0]
    if null_nodes:
        raise ValueError('CSV contains invalid node IDs')
    if duplicate_total and dataset != 'ldbc10':
        raise ValueError('CSV contains duplicate node IDs')
    if dataset == 'ldbc10' and duplicate_total:
        duplicate_nodes_skipped = duplicate_total
        con.execute(
            'INSERT INTO cpq_nodes SELECT id, qm_id, labels, x, y '
            'FROM _cpq_csv_nodes '
            'QUALIFY row_number() OVER (PARTITION BY qm_id ORDER BY source_order) = 1'
        )
    else:
        con.execute('INSERT INTO cpq_nodes SELECT id, qm_id, labels, x, y FROM _cpq_csv_nodes')
    node_count = con.execute('SELECT count(*) FROM cpq_nodes').fetchone()[0]

    edge_offset = 0
    for role, entry, view, columns in views:
        if role == 'edge':
            rel_type = entry['type']
            count = con.execute(f'SELECT count(*) FROM {_quote_ident(view)}').fetchone()[0]
            source_edge_rows += count
            invalid = con.execute(
                f"""SELECT count(*) FROM {_quote_ident(view)}
                    WHERE NOT regexp_full_match(coalesce({_quote_ident('from_qm_id')}, ''), 'N[0-9]+')
                       OR NOT regexp_full_match(coalesce({_quote_ident('to_qm_id')}, ''), 'N[0-9]+')"""
            ).fetchone()[0]
            if invalid:
                invalid_edge_rows += invalid
                raise ValueError(f'CSV contains {invalid} invalid edge rows')
            valid = con.execute(
                f"""SELECT count(*) FROM {_quote_ident(view)} e
                    JOIN cpq_nodes s ON s.id=TRY_CAST(substr(e.from_qm_id, 2) AS BIGINT)
                    JOIN cpq_nodes t ON t.id=TRY_CAST(substr(e.to_qm_id, 2) AS BIGINT)"""
            ).fetchone()[0]
            dangling = count - valid
            if dangling and dataset != 'ldbc10':
                raise ValueError(f'CSV contains {dangling} dangling edge endpoints')
            dangling_edges_skipped += dangling
            con.execute(
                f"""INSERT INTO cpq_edges
                    SELECT row_number() OVER () - 1 + {edge_offset},
                           TRY_CAST(substr(e.from_qm_id, 2) AS BIGINT),
                           TRY_CAST(substr(e.to_qm_id, 2) AS BIGINT),
                           {_sql_literal(rel_type)}
                    FROM {_quote_ident(view)} e
                    JOIN cpq_nodes s ON s.id=TRY_CAST(substr(e.from_qm_id, 2) AS BIGINT)
                    JOIN cpq_nodes t ON t.id=TRY_CAST(substr(e.to_qm_id, 2) AS BIGINT)"""
            )
            edge_count += valid
            edge_offset += valid

    expected_nodes = manifest.get('node_count', manifest.get('nodes_count'))
    expected_edges = manifest.get('edge_count', manifest.get('edges_count'))
    if expected_nodes is not None and int(expected_nodes) != node_count:
        raise ValueError(f'CSV total node count mismatch: expected {expected_nodes}, got {node_count}')
    if expected_edges is not None:
        expected_edges = int(expected_edges)
        observed_edges = source_edge_rows if dataset == 'ldbc10' else edge_count
        if expected_edges != observed_edges:
            raise ValueError(f'CSV total edge count mismatch: expected {expected_edges}, got {observed_edges}')
    null_nodes = con.execute('SELECT count(*) FROM cpq_nodes WHERE id IS NULL OR qm_id IS NULL').fetchone()[0]
    duplicates = con.execute('SELECT coalesce(sum(group_count - 1), 0) FROM (SELECT count(*) AS group_count FROM cpq_nodes GROUP BY qm_id HAVING count(*) > 1)').fetchone()[0]
    if null_nodes or duplicates:
        raise ValueError('CSV contains invalid or duplicate node IDs')
    null_edges = con.execute('SELECT count(*) FROM cpq_edges WHERE src IS NULL OR dst IS NULL').fetchone()[0]
    if null_edges:
        raise ValueError('CSV contains invalid edge endpoints')
    file_hashes = {path.name: digest for _, _, path, digest, _ in files}
    file_rows = actual_file_rows
    provenance = {
        'conversion': 'validated CSV bundle via DuckDB read_csv_auto',
        'csv_bundle': str(bundle.resolve()),
        'csv_manifest_sha256': hashlib.sha256(manifest_bytes).hexdigest(),
        'csv_file_hashes': json.dumps(file_hashes, sort_keys=True),
        'csv_file_rows': json.dumps(file_rows, sort_keys=True),
        'source_qm_sha256': source_qm_hash,
    }
    provenance['duplicate_nodes_skipped'] = duplicate_nodes_skipped
    provenance['source_edge_rows'] = source_edge_rows
    provenance['dangling_edges_skipped'] = dangling_edges_skipped
    provenance['invalid_edge_rows'] = invalid_edge_rows
    return node_count, edge_count, provenance

def prepare(qm: Path, database: Path, dataset: str, arith: str, csv_bundle: Path | None = None) -> dict:
    import duckdb
    dataset = ALIASES.get(dataset, dataset)
    spec = source_specs()[dataset]
    integer = arith in ('lia', 'nia')
    qm = qm.resolve(strict=True)
    database.parent.mkdir(parents=True, exist_ok=True)
    if database.exists():
        raise FileExistsError(f'Refusing to replace existing database: {database}')
    con = duckdb.connect(str(database))
    node_count = edge_count = 0
    duplicate_nodes_skipped = 0
    source_edge_rows = dangling_edges_skipped = invalid_edge_rows = 0
    try:
        con.execute('BEGIN TRANSACTION')
        numeric_type = 'BIGINT' if integer else 'DOUBLE'
        con.execute(f'CREATE TABLE cpq_nodes (id BIGINT PRIMARY KEY, qm_id VARCHAR UNIQUE, labels VARCHAR, x {numeric_type}, y {numeric_type})')
        con.execute('CREATE TABLE cpq_edges (id BIGINT PRIMARY KEY, src BIGINT, dst BIGINT, kind VARCHAR)')
        con.execute('CREATE TABLE cpq_metadata (key VARCHAR PRIMARY KEY, value VARCHAR)')
        node_rows, edge_rows = [], []

        def flush():
            if node_rows:
                con.executemany('INSERT INTO cpq_nodes VALUES (?, ?, ?, ?, ?)', node_rows)
                node_rows.clear()
            if edge_rows:
                con.executemany('INSERT INTO cpq_edges VALUES (?, ?, ?, ?)', edge_rows)
                edge_rows.clear()

        def numeric(properties, types, name, line_number):
            value = properties.get(name)
            kind = types.get(name)
            if value is None:
                return None
            if not integer:
                if kind not in ('integer', 'float'):
                    return None
                return float(value)

            # INT input is parsed directly as Decimal: converting through float
            # would lose precision for values above 2**53.  A present value
            # with a string kind is invalid for a numeric source attribute;
            # never silently turn it into SQL NULL.
            if kind not in ('integer', 'float'):
                raise ValueError(f'{qm}:{line_number}: {name} is not a numeric literal')
            try:
                parsed = Decimal(value.strip())
            except (InvalidOperation, ValueError) as exc:
                raise ValueError(f'{qm}:{line_number}: {name} is not a valid integer literal') from exc
            if not parsed.is_finite() or parsed != parsed.to_integral_value():
                raise ValueError(f'{qm}:{line_number}: {name} must be a finite mathematical integer')
            result = int(parsed)
            if not -(1 << 63) <= result <= (1 << 63) - 1:
                raise ValueError(f'{qm}:{line_number}: {name} is outside signed BIGINT range')
            return result

        if csv_bundle is not None:
            node_count, edge_count, provenance = _prepare_from_csv(con, csv_bundle.resolve(strict=True), dataset, arith, spec, qm)
            duplicate_nodes_skipped = int(provenance.get('duplicate_nodes_skipped', 0))
        else:
            provenance = {
                'conversion': 'none; input must match the source experiment',
                'source_qm_sha256': _sha256_file(qm),
            }
            seen_node_ids = set()
            for line, start_line, end_line in iter_qm_records(qm):
                line_number = start_line if start_line == end_line else f"{start_line}-{end_line}"
                kind, label, props, types, _, first, second = parse_qm_line(line, qm, line_number)
                if kind == 'node':
                    node_id = int(first[1:])
                    if node_id in seen_node_ids:
                        if dataset != 'ldbc10':
                            raise ValueError(f'{qm}:{line_number}: duplicate node ID {first}')
                        duplicate_nodes_skipped += 1
                        continue
                    seen_node_ids.add(node_id)
                    node_rows.append((node_id, first, '|' + label + '|',
                                      numeric(props, types, spec.attr1, line_number),
                                      numeric(props, types, spec.attr2, line_number)))
                    node_count += 1
                else:
                    edge_rows.append((edge_count, int(first[1:]), int(second[1:]), label))
                    edge_count += 1
                    source_edge_rows += 1
                if len(node_rows) + len(edge_rows) >= 5000:
                    flush()
            flush()
        dangling = con.execute('SELECT count(*) FROM cpq_edges e LEFT JOIN cpq_nodes s ON s.id=e.src LEFT JOIN cpq_nodes t ON t.id=e.dst WHERE s.id IS NULL OR t.id IS NULL').fetchone()[0]
        if dangling and dataset != 'ldbc10':
            raise ValueError(f'Source contains {dangling} dangling edges')
        if dangling:
            dangling_edges_skipped = dangling
            con.execute('''CREATE TEMP TABLE _cpq_valid_edges AS
                SELECT row_number() OVER () - 1 AS id, e.src, e.dst, e.kind
                FROM cpq_edges e
                JOIN cpq_nodes s ON s.id=e.src
                JOIN cpq_nodes t ON t.id=e.dst''')
            con.execute('DELETE FROM cpq_edges')
            con.execute('INSERT INTO cpq_edges SELECT id, src, dst, kind FROM _cpq_valid_edges')
            edge_count = con.execute('SELECT count(*) FROM cpq_edges').fetchone()[0]
        metadata = {'dataset': dataset, 'arith': arith,
                    'numeric_mode': 'INT' if integer else 'REAL',
                    'scale': 1000 if integer and dataset == 'telecom' else 1,
                    'source_qm': str(qm), 'attr1': spec.attr1, 'attr2': spec.attr2,
                    'nodes': node_count, 'edges': edge_count,
                    'duplicate_nodes_skipped': duplicate_nodes_skipped,
                    'source_edge_rows': source_edge_rows,
                    'dangling_edges_skipped': dangling_edges_skipped,
                    'invalid_edge_rows': invalid_edge_rows,
                    **provenance}
        con.executemany('INSERT INTO cpq_metadata VALUES (?, ?)',
                        [(key, str(value)) for key, value in metadata.items()])
        con.execute('COMMIT')
        return metadata
    except Exception:
        con.execute('ROLLBACK')
        raise
    finally:
        con.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qm', type=Path, required=True)
    parser.add_argument('--csv-bundle', type=Path, default=None)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--dataset', required=True)
    parser.add_argument('--arith', choices=('lra', 'lia', 'nra', 'nia'), required=True)
    args = parser.parse_args()
    print(json.dumps(prepare(args.qm, args.database, args.dataset, args.arith, csv_bundle=args.csv_bundle), indent=2))


if __name__ == '__main__':
    main()
