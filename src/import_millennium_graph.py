"""Import a prepared normalized MillenniumDB database into a new graph.

This importer never clears data. Neo4j targets must be empty; GraphLite paths
must not already exist. The normalized DuckDB remains untouched.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path

from millennium_queries import graph_literal, identifier


def _metadata(con) -> dict[str, str]:
    return {str(k): str(v) for k, v in con.execute("SELECT key, value FROM cpq_metadata").fetchall()}


def import_neo4j(args, con, metadata: dict[str, str]) -> None:
    from neo4j import GraphDatabase

    driver = GraphDatabase.driver(args.uri, auth=(args.user, args.password))
    try:
        with driver.session(database=args.database) as session:
            if session.run("MATCH (n) RETURN count(n) AS c").single()["c"]:
                raise RuntimeError("Refusing non-empty Neo4j target; use a new database/container")
            labels = [row[0] for row in con.execute("SELECT DISTINCT labels FROM cpq_nodes").fetchall()]
            xprop, yprop = identifier(metadata['attr1'], 'cypher'), identifier(metadata['attr2'], 'cypher')
            session.run('CREATE CONSTRAINT cpq_qm_id IF NOT EXISTS FOR (n:_CPQNode) REQUIRE n.qm_id IS UNIQUE').consume()
            for packed in labels:
                node_labels = [label for label in packed.split('|') if label]
                if not node_labels:
                    raise ValueError("Node label is empty")
                safe = ':'.join(identifier(label, 'cypher') for label in node_labels)
                cursor = con.execute("SELECT qm_id, x, y FROM cpq_nodes WHERE labels = ?", [packed])
                while rows := cursor.fetchmany(args.batch_size):
                    batch = [{"qm_id": r[0], "x": r[1], "y": r[2]} for r in rows]
                    session.run(f"UNWIND $rows AS r CREATE (n:_CPQNode:{safe} {{qm_id:r.qm_id, {xprop}:r.x, {yprop}:r.y}})", rows=batch).consume()
            edge_kinds = [row[0] for row in con.execute("SELECT DISTINCT kind FROM cpq_edges").fetchall()]
            for kind in edge_kinds:
                safe = "`" + str(kind).replace("`", "``") + "`"
                cursor = con.execute("SELECT s.qm_id, t.qm_id FROM cpq_edges e JOIN cpq_nodes s ON s.id=e.src JOIN cpq_nodes t ON t.id=e.dst WHERE e.kind = ?", [kind])
                while rows := cursor.fetchmany(args.batch_size):
                    batch = [{"src": r[0], "dst": r[1]} for r in rows]
                    session.run(f"UNWIND $rows AS r MATCH (s:_CPQNode {{qm_id:r.src}}), (t:_CPQNode {{qm_id:r.dst}}) CREATE (s)-[:{safe}]->(t)", rows=batch).consume()
    finally:
        driver.close()


def import_graphlite(args, con, metadata):
    if not args.graphlite_root:
        raise ValueError('--graphlite-root is required')
    if args.graphlite_root.exists():
        raise FileExistsError('Refusing existing GraphLite path; specify a new directory')
    if not re.fullmatch(r'/[A-Za-z0-9_/-]+/[A-Za-z0-9_]+', args.graph_path):
        raise ValueError('Invalid absolute graph path')
    args.graphlite_root.mkdir(parents=True, mode=0o777)
    args.graphlite_root.chmod(0o777)
    base = ['docker', 'run', '--rm', '-i', '-v', f'{args.graphlite_root.resolve()}:/db',
            args.graphlite_image, 'graphlite']

    def command(argv, script=None):
        result = subprocess.run(base + argv, input=script, text=True, capture_output=True, timeout=300)
        output = result.stdout + '\n' + result.stderr
        if result.returncode or re.search(r'(?im)(error:|parse error|query failed)', output):
            raise RuntimeError(output.strip())
        return output

    command(['install', '--path', '/db', '--admin-user', args.graphlite_user,
             '--admin-password', args.graphlite_password, '--force'])
    gql_args = ['gql', '--path', '/db', '-u', args.graphlite_user, '-p', args.graphlite_password]
    schema = args.graph_path.rsplit('/', 1)[0]
    command(gql_args, f'CREATE SCHEMA IF NOT EXISTS {schema};\nCREATE GRAPH {args.graph_path};\n')

    def run(script):
        return command(gql_args, f'SESSION SET GRAPH {args.graph_path};\n{script};\n')

    q = lambda text: identifier(text, 'gql')
    batch_size = min(args.batch_size, 50)
    cursor = con.execute('SELECT qm_id, labels, x, y FROM cpq_nodes ORDER BY id')
    while rows := cursor.fetchmany(batch_size):
        inserts = []
        for qm_id, labels, x, y in rows:
            props = ['qm_id: ' + graph_literal(qm_id)]
            for prop, value in ((metadata['attr1'], x), (metadata['attr2'], y)):
                if value is not None:
                    props.append(q(prop) + ': ' + json.dumps(value, allow_nan=False))
            label_text = ':'.join(q(label) for label in labels.split('|') if label)
            inserts.append(f'(:{label_text} {{{", ".join(props)}}})')
        run('INSERT ' + ',\n'.join(inserts))
    cursor = con.execute('SELECT s.qm_id, t.qm_id, e.kind FROM cpq_edges e JOIN cpq_nodes s ON s.id=e.src JOIN cpq_nodes t ON t.id=e.dst ORDER BY e.id')
    while rows := cursor.fetchmany(batch_size):
        matches, inserts = [], []
        for i, (src, dst, kind) in enumerate(rows):
            matches += [f'(s{i} {{qm_id: {graph_literal(src)}}})', f'(t{i} {{qm_id: {graph_literal(dst)}}})']
            inserts.append(f'(s{i})-[:{q(kind)}]->(t{i})')
        run('MATCH ' + ', '.join(matches) + '\nINSERT ' + ', '.join(inserts))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--duckdb-path", type=Path, required=True)
    p.add_argument("--engine", choices=("neo4j", "graphlite"), default="neo4j")
    p.add_argument("--uri", default="bolt://localhost:7687")
    p.add_argument("--user", default="neo4j")
    p.add_argument("--password", default="password")
    p.add_argument("--database", default="neo4j")
    p.add_argument("--graphlite-root", type=Path)
    p.add_argument("--graph-path", default="/millennium/cpq")
    p.add_argument("--graphlite-image", default="graphlite-ai-local")
    p.add_argument('--graphlite-user', default='admin')
    p.add_argument('--graphlite-password', default='admin')
    p.add_argument("--batch-size", type=int, default=1000)
    p.add_argument("--metadata-out", type=Path)
    args = p.parse_args()
    if args.batch_size < 1:
        raise SystemExit('--batch-size must be positive')
    if args.metadata_out and args.metadata_out.exists():
        raise FileExistsError('Refusing to replace existing metadata file')
    import duckdb
    con = duckdb.connect(str(args.duckdb_path), read_only=True)
    try:
        metadata = _metadata(con)
        if args.engine == "neo4j":
            import_neo4j(args, con, metadata)
        else:
            import_graphlite(args, con, metadata)
    finally:
        con.close()
    if args.metadata_out:
        args.metadata_out.parent.mkdir(parents=True, exist_ok=True)
        args.metadata_out.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    print(json.dumps(metadata, indent=2))


if __name__ == "__main__":
    main()
