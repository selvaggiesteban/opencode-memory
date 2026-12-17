"""Verify integrity, tenant isolation and redaction of ``memory.db`` (read-only).

Examples::

    python scripts/verificar.py
    python scripts/verificar.py --require-extracted --require-indexed
    python scripts/verificar.py --json reports/verification.json

Returns exit code 1 on any violation. Phases that are not populated yet are
reported as warnings unless explicitly required with --require-*.

Environment:
    OCMEM_DB  Canonical database path, used when --db is not provided.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_DB = pathlib.Path(os.environ.get("OCMEM_DB", str(ROOT / "data" / "memory.db")))

SECRET_PATTERNS = {
    "openai_key": re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    "nvidia_key": re.compile(r"\bnvapi-[A-Za-z0-9_-]{16,}\b"),
    "github_token": re.compile(r"\b(?:ghp_|gho_|ghu_|ghs_|ghr_|github_pat_)[A-Za-z0-9_]{16,}\b"),
    "slack_token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{16,}\b"),
    "google_key": re.compile(r"\bAIza[A-Za-z0-9_-]{30,}\b"),
    "aws_key": re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    "jwt": re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\b"),
}


def exists(con: sqlite3.Connection, table: str) -> bool:
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def samples(con: sqlite3.Connection, sql: str, args: tuple = (), limit: int = 5) -> list:
    return [list(r) for r in con.execute(sql, args).fetchmany(limit)]


def verify(con: sqlite3.Connection, require: set[str]) -> dict:
    violations: list[dict] = []
    warnings: list[str] = []

    def check(name: str, sql: str, args: tuple = ()) -> None:
        count = con.execute(sql, args).fetchone()[0]
        if count:
            violations.append({"check": name, "count": count})

    fk = con.execute("PRAGMA foreign_key_check").fetchmany(20)
    if fk:
        violations.append({"check": "foreign_key_check", "count": len(fk), "samples": [list(r) for r in fk]})

    # Every relationship must keep the tenant of its session. These queries are
    # deliberadamente independientes: un join que omita workspace no tapa otra.
    relation_checks = {
        "part_session_distinto_al_mensaje": """
            SELECT COUNT(*) FROM part p JOIN message m ON m.id=p.message_id
            WHERE p.session_id<>m.session_id""",
        "session_entity_workspace": """
            SELECT COUNT(*) FROM session_entity se JOIN session s ON s.id=se.session_id
            WHERE se.workspace_id<>s.workspace_id""",
        "session_insight_workspace": """
            SELECT COUNT(*) FROM session_insight si
            JOIN insight i ON i.id=si.insight_id JOIN session s ON s.id=si.session_id
            WHERE i.workspace_id<>s.workspace_id""",
        "session_artifact_workspace": """
            SELECT COUNT(*) FROM session_artifact sa
            JOIN artifact a ON a.id=sa.artifact_id JOIN session s ON s.id=sa.session_id
            WHERE a.workspace_id<>s.workspace_id""",
        "edge_cruza_tenant": """
            SELECT COUNT(*) FROM edge e
            JOIN session a ON a.id=e.src_session JOIN session b ON b.id=e.dst_session
            WHERE a.workspace_id<>b.workspace_id""",
        "fts_workspace": """
            SELECT COUNT(*) FROM search_fts f JOIN session s ON s.id=f.session_id
            WHERE f.workspace_id<>s.workspace_id""",
        "embedding_workspace": """
            SELECT COUNT(*) FROM embedding e JOIN session s ON s.id=e.session_id
            WHERE e.workspace_id<>s.workspace_id""",
        "message_seq_duplicado": """
            SELECT COUNT(*) FROM (
              SELECT session_id,seq FROM message WHERE seq IS NOT NULL
              GROUP BY session_id,seq HAVING COUNT(*)>1)""",
        "part_ordinal_duplicado": """
            SELECT COUNT(*) FROM (
              SELECT message_id,ordinal FROM part WHERE ordinal IS NOT NULL
              GROUP BY message_id,ordinal HAVING COUNT(*)>1)""",
    }
    for name, sql in relation_checks.items():
        try:
            check(name, sql)
        except sqlite3.Error as exc:
            violations.append({"check": name, "error": str(exc)})

    counts = {}
    for table in ("session", "message", "part", "insight", "artifact", "edge", "search_fts", "embedding"):
        counts[table] = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] if exists(con, table) else 0
    counts["redactions"] = con.execute("SELECT COUNT(*) FROM redaction_log").fetchone()[0]

    for name, table in [("extracted", "message"), ("indexed", "search_fts"), ("insights", "insight")]:
        if counts[table] == 0:
            message = f"{table} is empty"
            if name in require:
                violations.append({"check": f"require_{name}", "message": message})
            else:
                warnings.append(message)

    # Scan limited to high-precision patterns. Only fields that can reach
    # search/LLM output are reviewed, never the original source snapshots.
    secret_hits = []
    for table, columns in [("message", ("id", "text")), ("part", ("id", "text", "meta")),
                           ("insight", ("id", "title", "body")), ("artifact", ("id", "title", "body")),
                           ("search_fts", ("rowid", "text"))]:
        if not exists(con, table) or counts.get(table, 1) == 0:
            continue
        for row in con.execute(f"SELECT {','.join(columns)} FROM {table}"):
            haystack = "\n".join(str(v or "") for v in row[1:])
            for pattern, regex in SECRET_PATTERNS.items():
                if regex.search(haystack):
                    secret_hits.append({"table": table, "id": row[0], "pattern": pattern})
                    if len(secret_hits) >= 20:
                        break
            if len(secret_hits) >= 20:
                break
        if len(secret_hits) >= 20:
            break
    if secret_hits:
        violations.append({"check": "secretos_sin_redactar", "samples": secret_hits})

    cross_tenant = {
        "session_entity": samples(con, """SELECT se.session_id,se.workspace_id,s.workspace_id
            FROM session_entity se JOIN session s ON s.id=se.session_id
            WHERE se.workspace_id<>s.workspace_id LIMIT 5"""),
        "session_insight": samples(con, """SELECT si.session_id,i.workspace_id,s.workspace_id
            FROM session_insight si JOIN insight i ON i.id=si.insight_id
            JOIN session s ON s.id=si.session_id WHERE i.workspace_id<>s.workspace_id LIMIT 5"""),
        "edge": samples(con, """SELECT e.src_session,e.dst_session,a.workspace_id,b.workspace_id
            FROM edge e JOIN session a ON a.id=e.src_session JOIN session b ON b.id=e.dst_session
            WHERE a.workspace_id<>b.workspace_id LIMIT 5"""),
    }
    return {
        "ok": not violations,
        "counts": counts,
        "violations": violations,
        "cross_tenant_samples": {k: v for k, v in cross_tenant.items() if v},
        "warnings": warnings,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=pathlib.Path, default=DEFAULT_DB)
    parser.add_argument("--require-extracted", action="store_true")
    parser.add_argument("--require-indexed", action="store_true")
    parser.add_argument("--require-insights", action="store_true")
    parser.add_argument("--json", type=pathlib.Path, help="also save the JSON report")
    args = parser.parse_args()
    if not args.db.exists():
        parser.error(f"no existe {args.db}")
    con = sqlite3.connect(f"file:{args.db.resolve().as_posix()}?mode=ro", uri=True)
    con.execute("PRAGMA query_only=ON")
    require = {name for name, enabled in [
        ("extracted", args.require_extracted), ("indexed", args.require_indexed),
        ("insights", args.require_insights)] if enabled}
    try:
        report = verify(con, require)
    finally:
        con.close()
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(text, encoding="utf-8")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
