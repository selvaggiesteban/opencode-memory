"""Extract sessions into memory.db with prior redaction and idempotence.

Dry run on a phase-1 copy::

    python scripts/extraer.py --dry-run --limit 5 --check-secrets

Full extraction into ``data/memory.db``::

    python scripts/extraer.py --check-secrets

Useful options::

    python scripts/extraer.py --only ses_example --json reports/extraction.json
    python scripts/extraer.py --rebuild           # reprocess even if unchanged
    python scripts/extraer.py --source data/source-snapshot.db --target data/memory.db

The source is always opened read-only. The target must already exist and contain
the phase-1 inventory; this command neither creates nor reclassifies sessions.

Environment:
    OCMEM_DB  Canonical database path, used when --target is not provided.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from ocmem.extract import run_extraction  # noqa: E402

DATA = ROOT / "data"


def latest_snapshot() -> pathlib.Path:
    configured = os.environ.get("OCMEM_SOURCE_DB")
    if configured:
        return pathlib.Path(configured)
    snapshots = sorted(DATA.glob("opencode-*.db"))
    if not snapshots:
        raise FileNotFoundError(f"no source snapshots found in {DATA}; set OCMEM_SOURCE_DB or pass --source")
    return snapshots[-1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=pathlib.Path, default=None)
    parser.add_argument("--target", type=pathlib.Path, default=pathlib.Path(os.environ.get("OCMEM_DB", str(DATA / "memory.db"))))
    parser.add_argument("--rebuild", action="store_true", help="reprocess even when the fingerprint is unchanged")
    parser.add_argument("--dry-run", action="store_true", help="compute everything without writing the target")
    parser.add_argument("--only", action="append", default=[], help="single session; repeatable or comma-separated")
    parser.add_argument("--limit", type=int, default=0, help="limit sessions by id (for pilots)")
    parser.add_argument("--expect-sessions", type=int, default=None)
    parser.add_argument("--check-secrets", action="store_true", help="rescan the target and fail on any residue")
    parser.add_argument("--json", type=pathlib.Path, help="save statistics as JSON")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()
    source = args.source or latest_snapshot()
    selected = {sid.strip() for value in args.only for sid in value.split(",") if sid.strip()}
    try:
        if args.limit:
            # The limit is resolved in SQL before the ETL, avoiding a full scan.
            from ocmem.extract.pipeline import load_source_sessions, readonly_connection
            con = readonly_connection(source)
            try:
                ids = [s.id for s in load_source_sessions(con)[: args.limit]]
            finally:
                con.close()
            if selected:
                ids = [sid for sid in ids if sid in selected]
            if not ids:
                raise ValueError("the --limit/--only filter selected no sessions")
            selected = set(ids)
        stats = run_extraction(
            source_path=source,
            target_path=args.target,
            rebuild=args.rebuild,
            dry_run=args.dry_run,
            session_ids=selected or None,
            expect_sessions=args.expect_sessions,
            check_secrets=args.check_secrets,
            progress=not args.quiet,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    payload = stats.as_dict()
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    print(text)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
