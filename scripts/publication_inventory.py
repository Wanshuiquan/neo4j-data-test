#!/usr/bin/env python3
"""Print a bounded publication inventory; never stage, move, or delete files.

Run from any directory:
  python scripts/publication_inventory.py
  python scripts/publication_inventory.py --check-staged

The default scans only explicit publication paths. Raw experiment directories
are deliberately excluded. --check-staged validates staged *blobs*, not working
tree versions; an empty index is reported explicitly, not as a release approval.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
TOP_LEVEL = {
    ".gitignore", "README.md", "requirements.txt", "requirements-dev.txt",
    "docker-compose.yml", "docker-compose.millennium-full.yml",
    "LICENSE", "CITATION.cff", "THIRD_PARTY.md",
}
SOURCE_SUFFIXES = {
    "src": {".py"},
    "tests": {".py"},
    "scripts": {".py", ".sh"},
    "docs": {".md", ".json", ".csv", ".txt"},
    "release": {".md", ".json", ".csv", ".tsv", ".txt"},
}
IMPORT_METADATA = {"manifest.json", "integer_conversion_stats.json", "load.cypher"}


def allowed(path: str) -> bool:
    p = Path(path)
    if p.is_absolute() or ".." in p.parts:
        return False
    if len(p.parts) == 1:
        return path in TOP_LEVEL
    if any(part.startswith(".") or part == "__pycache__" for part in p.parts):
        return False
    if p.parts[0] in SOURCE_SUFFIXES:
        return p.suffix in SOURCE_SUFFIXES[p.parts[0]]
    return (len(p.parts) == 4 and p.parts[:2] == ("neo4j", "import")
            and p.name in IMPORT_METADATA)


def group(path: str) -> str:
    if path.startswith("release/") or path in {
        "docs/paper-data-map.md", "docs/result-audit.md",
        "scripts/audit_paper_results.py",
    }:
        return "3-paper-provenance"
    if path.startswith(("docs/", "neo4j/import/")) or path in {
        "README.md", "LICENSE", "CITATION.cff", "THIRD_PARTY.md",
    }:
        return "2-reproduction-and-metadata"
    return "1-code-and-environment"


def candidates():
    for name in sorted(TOP_LEVEL):
        p = ROOT / name
        if p.exists() or p.is_symlink():
            yield p
    for directory in (*SOURCE_SUFFIXES, "neo4j/import"):
        base = ROOT / directory
        if base.exists():
            for path in sorted(base.rglob("*")):
                if (path.is_file() or path.is_symlink()) and allowed(path.relative_to(ROOT).as_posix()):
                    yield path


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-staged", action="store_true")
    parser.add_argument("--max-file-mib", type=float, default=10)
    args = parser.parse_args()
    if args.max_file_mib <= 0:
        parser.error("--max-file-mib must be positive")
    maximum = int(args.max_file_mib * 1024 * 1024)
    records = []
    violations = []
    if args.check_staged:
        paths = git("diff", "--cached", "--name-only", "-z", "--diff-filter=ACMRT").decode().split("\0")
        for name in filter(None, paths):
            if not allowed(name):
                violations.append({"path": name, "reason": "outside publication allowlist"})
                continue
            mode = git("ls-files", "--stage", "--", name).decode().split()[0]
            if mode not in ("100644", "100755"):
                violations.append({"path": name, "reason": "symlink or non-regular staged file"})
                continue
            size = int(git("cat-file", "-s", ":" + name))
            if size > maximum:
                violations.append({"path": name, "reason": "exceeds per-file size limit", "bytes": size})
                continue
            data = git("show", ":" + name)
            records.append({"path": name, "group": group(name), "bytes": size,
                            "sha256": hashlib.sha256(data).hexdigest()})
    else:
        for path in candidates():
            name = path.relative_to(ROOT).as_posix()
            if path.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != ROOT):
                violations.append({"path": name, "reason": "symlink"})
                continue
            size = path.stat().st_size
            if size > maximum:
                violations.append({"path": name, "reason": "exceeds per-file size limit", "bytes": size})
                continue
            records.append({"path": name, "group": group(name), "bytes": size,
                            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    print(json.dumps({
        "schema_version": 1,
        "mode": "staged-blobs" if args.check_staged else "working-tree-candidates",
        "scope": "Publication candidates only; not a license or final-paper approval.",
        "file_count": len(records),
        "total_bytes": sum(r["bytes"] for r in records),
        "max_file_bytes": maximum,
        "files": records,
        "violations": violations,
        "note": "Raw data and historical runs remain local. No files were staged or modified.",
    }, indent=2))
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
