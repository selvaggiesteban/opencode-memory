"""Offline fixture of the canonical phase 1/2 contract, used by phase-3 tests.

All names, domains and contents are fictional and exist only to exercise the
pipeline. No real project data is used.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3


ROOT = Path(__file__).resolve().parents[3]


def ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp() * 1000)


def build_fixture(path: Path, *, empty: bool = False) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.executescript((ROOT / "sql" / "01_esquema.sql").read_text(encoding="utf-8"))
    con.executescript((ROOT / "sql" / "03_fts_entidades.sql").read_text(encoding="utf-8"))
    con.executemany(
        "INSERT INTO workspace(id,kind,name,policy) VALUES (?,?,?,'isolated')",
        [
            ("personal", "personal", "Personal"),
            ("client:alpha", "client", "Alpha"),
            ("client:beta", "client", "Beta"),
        ],
    )
    con.executemany(
        "INSERT INTO project(id,workspace_id,canonical,name) VALUES (?,?,?,?)",
        [
            ("project-alpha", "client:alpha", "C:/work/alpha", "Alpha Shop"),
            ("project-beta", "client:beta", "C:/work/beta", "Beta Shop"),
            ("project-personal", "personal", "C:/work/personal", "Personal"),
        ],
    )
    if empty:
        con.commit()
        return con

    sessions = [
        ("ses-alpha", "project-alpha", "client:alpha", "XStore variation gallery", "C:/work/alpha", ms("2026-01-02"), ms("2026-01-10")),
        ("ses-beta", "project-beta", "client:beta", "Beta gallery", "C:/work/beta", ms("2026-02-02"), ms("2026-02-10")),
        ("ses-personal", "project-personal", "personal", "Personal notes", "C:/work/personal", ms("2026-03-02"), ms("2026-03-10")),
        ("ses-old", "project-alpha", "client:alpha", "Legacy installation", "C:/work/alpha", ms("2025-01-02"), ms("2025-01-10")),
        ("ses-empty", "project-personal", "personal", None, "C:/work/personal", None, None),
    ]
    con.executemany(
        """INSERT INTO session(
               id,project_id,workspace_id,title,source,visibility,directory,
               time_created,time_updated,content_hash
           ) VALUES (?,?,?,?,'v2','active',?,?,?,NULL)""",
        sessions,
    )
    messages = [
        ("ma1", "ses-alpha", 1, "user", ms("2026-01-02"), "The gallery fails at https://alpha-shop.com.ar/products. I need to review WooCommerce and Playwright."),
        ("ma2", "ses-alpha", 2, "assistant", ms("2026-01-03"), "Changed src/components/Gallery.jsx. Ran `npm run build`.\nTypeError: Cannot read properties of undefined"),
        ("ma3", "ses-alpha", 3, "user", ms("2026-01-04"), "Documentation: https://github.com/acme/repo. Error handling; version 1.2.3."),
        ("ma4", "ses-alpha", 4, "user", ms("2026-01-05"), "Confidential alpha result <script>alert('gallery')</script>"),
        ("mb1", "ses-beta", 1, "user", ms("2026-02-02"), "The gallery and the confidential beta result live at beta.example.com."),
        ("mp1", "ses-personal", 1, "user", ms("2026-03-02"), "Confidential personal result with gallery."),
        ("mp-short", "ses-personal", 2, "user", ms("2026-03-03"), "unique rankingtoken"),
        ("mp-long", "ses-personal", 3, "user", ms("2026-03-04"), "rankingtoken " + "filler " * 50),
        ("mo1", "ses-old", 1, "user", ms("2025-01-02"), "Legacy gallery built with Astro."),
    ]
    con.executemany(
        "INSERT INTO message(id,session_id,seq,role,time_created,text) VALUES (?,?,?,?,?,?)",
        messages,
    )
    parts = [
        ("pa1", "ma1", "ses-alpha", 1, "text", None, "additional gallery", None),
        ("pa2", "ma2", "ses-alpha", 2, "tool", "call-edit", "$ git status\nSQLITE_BUSY: database is locked", json.dumps({"tool": "edit", "input": {"filePath": "C:/work/alpha/src/components/Gallery.jsx"}})),
        ("pa3", "ma2", "ses-alpha", 3, "tool", "call-bash", "", json.dumps({"tool": "bash", "input": {"command": "wrangler deploy --dry-run"}})),
        ("pb1", "mb1", "ses-beta", 1, "text", None, "beta part", None),
    ]
    con.executemany(
        "INSERT INTO part(id,message_id,session_id,ordinal,kind,call_id,text,meta) VALUES (?,?,?,?,?,?,?,?)",
        parts,
    )
    con.commit()
    return con
