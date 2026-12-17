"""Smoke-test the schema and views (Phase 0/1).

- Create a temporary database and apply sql/01_esquema.sql.
- Attach the OpenCode database (a snapshot from data/opencode-*.db when available;
  otherwise the live database) and apply sql/02_vistas_inventario.sql.
- Validate the structure and counts.

With a snapshot, validate exact (frozen) counts.
Without a snapshot, validate the structure and minimum counts because the live
database changes while work is in progress.

Environment:
    OCMEM_SOURCE_DB: Override the source/live OpenCode database path. By default,
        use ~/.local/share/opencode/opencode.db.

Usage:  python scripts/smoke_schema.py
"""
from __future__ import annotations

import os
import pathlib
import re
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
LIVE = pathlib.Path(
    os.environ.get("OCMEM_SOURCE_DB")
    or pathlib.Path.home() / ".local" / "share" / "opencode" / "opencode.db"
)

# Optional expectations for your own corpus. When they are all zero the smoke
# test validates structure only and never assumes a particular dataset size.
FROZEN_EXPECTED = {
    "sesiones": int(os.environ.get("OCMEM_EXPECT_SESSIONS", "0")),
    "todos": int(os.environ.get("OCMEM_EXPECT_TODOS", "0")),
}
MINIMUMS = {
    "sesiones": int(os.environ.get("OCMEM_EXPECT_SESSIONS", "0")),
    "mensajes": int(os.environ.get("OCMEM_MIN_MESSAGES", "0")),
    "todos": int(os.environ.get("OCMEM_EXPECT_TODOS", "0")),
}


def main() -> int:
    (ROOT / "data").mkdir(exist_ok=True)
    snapshots = sorted((ROOT / "data").glob("opencode-*.db"))
    source = str(snapshots[-1]) if snapshots else str(LIVE)
    frozen = bool(snapshots)
    print(f"source: {'SNAPSHOT' if frozen else 'LIVE DB'} -> {source}")

    tmp = ROOT / "data" / "smoke.db"
    tmp.unlink(missing_ok=True)

    con = sqlite3.connect(tmp)
    con.executescript((ROOT / "sql" / "01_esquema.sql").read_text(encoding="utf-8"))
    print("DDL OK")

    con.execute(f"ATTACH DATABASE '{source}' AS oc")
    views = (ROOT / "sql" / "02_vistas_inventario.sql").read_text(encoding="utf-8")
    views = re.sub(r"ATTACH DATABASE '[^']*' AS oc;", "", views)
    views = re.sub(r"DETACH DATABASE oc;", "", views)
    con.executescript(views)
    con.execute("PRAGMA query_only = ON")  # Read-only from this point onward.
    print("VIEWS OK")

    got = {
        "sesiones": con.execute("SELECT COUNT(*) FROM v_session").fetchone()[0],
        "mensajes": con.execute("SELECT SUM(mensajes) FROM v_session_counts").fetchone()[0],
        "todos": con.execute("SELECT SUM(todos) FROM v_session_counts").fetchone()[0],
    }
    print("source     :", con.execute("SELECT source, COUNT(*) FROM v_session GROUP BY source").fetchall())
    print("visibility :", con.execute("SELECT visibility, COUNT(*) FROM v_session GROUP BY visibility").fetchall())
    print("projects   :", con.execute("SELECT COUNT(*) FROM v_project").fetchone()[0])
    print("counts     :", got)
    con.close()
    tmp.unlink(missing_ok=True)

    if frozen and any(FROZEN_EXPECTED.values()):
        ok = all(got[k] == v for k, v in FROZEN_EXPECTED.items())
        print("RESULT:", "OK (snapshot, exact counts)" if ok else f"DIFFERENCES vs {FROZEN_EXPECTED}")
    elif any(MINIMUMS.values()):
        ok = all(got[k] >= v for k, v in MINIMUMS.items())
        print("RESULT:", "OK (live DB: minimum counts)" if ok else f"BELOW {MINIMUMS}")
    else:
        ok = got["sesiones"] >= 0
        print("RESULT: OK (structure validated; no corpus expectations configured)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
