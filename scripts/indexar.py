"""Index FTS5 and entities per workspace (incremental, idempotent).

Dry run on a copy::

    python scripts/indexar.py --workspace personal --dry-run

Real indexing into ``data/memory.db``::

    python scripts/indexar.py --workspace personal --check

Reindex everything (ignores state)::

    python scripts/indexar.py --workspace personal --full

Every query filters by workspace_id; content is never mixed across tenants.

Environment:
    OCMEM_DB  Canonical database path, used when --db is not provided.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from ocmem.index.fts import index_database, validate_index, apply_migration, IndexValidationError  # noqa: E402

DEFAULT_DB = pathlib.Path(os.environ.get("OCMEM_DB", str(ROOT / "data" / "memory.db")))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=pathlib.Path, default=DEFAULT_DB)
    parser.add_argument("--workspace", required=True, help="tenant to index (e.g. personal, client:acme)")
    parser.add_argument("--full", action="store_true", help="reindex every session in the workspace")
    parser.add_argument("--dry-run", action="store_true", help="validate only, do not write")
    parser.add_argument("--check", action="store_true", help="validate the index after writing")
    parser.add_argument("--json", type=pathlib.Path, help="save statistics as JSON")
    parser.add_argument("--expect-sessions", type=int, default=None, help="expected number of sessions in the source")
    args = parser.parse_args()
    if not args.db.exists():
        parser.error(f"database not found: {args.db}")
    mode = "ro" if args.dry_run else "rw"
    con = sqlite3.connect(f"file:{args.db.resolve().as_posix()}?mode={mode}", uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    try:
        if args.dry_run:
            report = validate_index(con, args.workspace)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0 if report["ok"] else 1
        # FTS/entity migration (read-only when it already exists)
        con.execute("PRAGMA foreign_keys=ON")
        apply_migration(con)
        stats = index_database(
            con,
            workspace_id=args.workspace,
            full=args.full,
            validate=args.check,
        )
        payload = stats.to_dict()
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        if args.json:
            args.json.parent.mkdir(parents=True, exist_ok=True)
            args.json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0
    except (IndexValidationError, sqlite3.Error, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        con.close()


if __name__ == "__main__":
    import sqlite3
    raise SystemExit(main())
