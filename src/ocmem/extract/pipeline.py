"""Incremental persistence and validation of the extraction pipeline.

The source is always opened ``mode=ro`` + ``query_only``. The target must be a
copy/database previously created by phase 1 (``session`` and ``workspace`` are
required). Each session is replaced in its own transaction; sessions, projects
and inventory classifications are never deleted.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import pathlib
import sqlite3
import time
from typing import Any, Iterable, Sequence
from urllib.parse import quote

from ocmem.redact import Redactor, canonical_json
from ocmem.extract.v2 import (
    EXTRACT_VERSION,
    MESSAGE_META_PREFIX,
    SOURCE_STATE_PREFIX,
    SessionExtraction,
    extract_session,
)


@dataclass(slots=True)
class RunStats:
    source_sessions: int = 0
    target_sessions: int = 0
    extracted_sessions: int = 0
    changed_sessions: int = 0
    skipped_sessions: int = 0
    source_messages: int = 0
    source_parts: int = 0
    messages: int = 0
    parts: int = 0
    embedded_parts: int = 0
    redactions: int = 0
    dry_run: bool = False
    rebuild: bool = False
    elapsed_seconds: float = 0.0
    warnings: list[str] = field(default_factory=list)
    validation: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class SourceSession:
    id: str
    title: str | None
    time_updated: int | None
    message_count: int
    source_part_count: int
    message_updated: int | None
    part_updated: int | None


def readonly_connection(path: pathlib.Path) -> sqlite3.Connection:
    uri = f"file:{quote(str(path.resolve()), safe='/:')}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def writable_connection(path: pathlib.Path) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=60)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=60000")
    return con


def _tables(con: sqlite3.Connection) -> set[str]:
    return {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _source_fingerprint(session: SourceSession) -> str:
    # Source timestamps move forward when data changes. --rebuild is the explicit
    # guarantee for external sources whose content changes without updating them.
    title_digest = hashlib.sha256((session.title or "").encode("utf-8")).hexdigest()
    return canonical_json(
        {
            "extractor": EXTRACT_VERSION,
            "session_updated": session.time_updated,
            "title_sha256": title_digest,
            "messages": session.message_count,
            "parts": session.source_part_count,
            "message_updated": session.message_updated,
            "part_updated": session.part_updated,
        }
    )


def _selected_clause(session_ids: set[str] | None, column: str = "id") -> tuple[str, list[str]]:
    if not session_ids:
        return "", []
    ordered = sorted(session_ids)
    return f" AND {column} IN ({','.join('?' for _ in ordered)})", ordered


def preflight_source(con: sqlite3.Connection, session_ids: set[str] | None = None) -> dict[str, int]:
    required = {"session_v2", "session_message", "session_part"}
    missing = sorted(required - _tables(con))
    if missing:
        raise RuntimeError(f"origen sin tablas V2 requeridas: {', '.join(missing)}")
    clause, params = _selected_clause(session_ids, "s.id")
    rows = con.execute(
        f"""
        SELECT
          (SELECT COUNT(*) FROM session_v2 s
             WHERE NOT EXISTS (SELECT 1 FROM project p WHERE p.id=s.project_id){clause}) AS orphan_sessions,
          (SELECT COUNT(*) FROM session_message m
             WHERE NOT EXISTS (SELECT 1 FROM session_v2 s WHERE s.id=m.session_id)) AS orphan_messages,
          (SELECT COUNT(*) FROM session_part p
             WHERE NOT EXISTS (SELECT 1 FROM session_message m WHERE m.id=p.message_id)) AS orphan_parts_message,
          (SELECT COUNT(*) FROM session_part p
             WHERE NOT EXISTS (SELECT 1 FROM session_v2 s WHERE s.id=p.session_id)) AS orphan_parts_session,
          (SELECT COUNT(*) FROM session_part p JOIN session_message m ON m.id=p.message_id
             WHERE p.session_id<>m.session_id) AS mismatched_part_sessions
        """,
        params,
    ).fetchone()
    result = {key: int(rows[key] or 0) for key in rows.keys()}
    # Session filters are applied separately for messages/parts; the query
    # anterior valida siempre la integridad global, lo que es seguro y barato.
    failures = {key: value for key, value in result.items() if value}
    if failures:
        raise RuntimeError(f"invalid source integrity: {failures}")
    return result


def load_source_sessions(con: sqlite3.Connection, session_ids: set[str] | None = None) -> list[SourceSession]:
    clause, params = _selected_clause(session_ids, "s.id")
    rows = con.execute(
        f"""
        SELECT s.id, s.title, s.time_updated,
          (SELECT COUNT(*) FROM session_message m WHERE m.session_id=s.id) AS message_count,
          (SELECT COUNT(*) FROM session_part p WHERE p.session_id=s.id) AS source_part_count,
          (SELECT MAX(m.time_updated) FROM session_message m WHERE m.session_id=s.id) AS message_updated,
          (SELECT MAX(p.time_updated) FROM session_part p WHERE p.session_id=s.id) AS part_updated
        FROM session_v2 s
        WHERE 1=1 {clause}
        ORDER BY s.id
        """,
        params,
    )
    return [
        SourceSession(
            id=row["id"],
            title=row["title"],
            time_updated=row["time_updated"],
            message_count=int(row["message_count"]),
            source_part_count=int(row["source_part_count"]),
            message_updated=row["message_updated"],
            part_updated=row["part_updated"],
        )
        for row in rows
    ]


def _target_sessions(con: sqlite3.Connection, session_ids: set[str] | None = None) -> dict[str, sqlite3.Row]:
    required = {"session", "message", "part", "redaction_log", "ingest_state", "workspace"}
    missing = sorted(required - _tables(con))
    if missing:
        raise RuntimeError(f"incomplete target; run phase 1 first. Missing: {', '.join(missing)}")
    clause, params = _selected_clause(session_ids)
    rows = con.execute(
        f"SELECT id,workspace_id,title,content_hash,msg_count,part_count,source FROM session WHERE 1=1 {clause}",
        params,
    ).fetchall()
    return {row["id"]: row for row in rows}


def _can_skip(target: sqlite3.Connection, session: SourceSession, stored: sqlite3.Row, fingerprint: str) -> bool:
    if not stored["content_hash"] or stored["source"] != "v2":
        return False
    key = f"{SOURCE_STATE_PREFIX}{session.id}"
    state = target.execute("SELECT value FROM ingest_state WHERE key=?", (key,)).fetchone()
    if state is None or state["value"] != fingerprint:
        return False
    actual = target.execute(
        "SELECT (SELECT COUNT(*) FROM message WHERE session_id=?), (SELECT COUNT(*) FROM part WHERE session_id=?)",
        (session.id, session.id),
    ).fetchone()
    return (
        int(actual[0]) == session.message_count
        and int(stored["msg_count"] or 0) == int(actual[0])
        and int(stored["part_count"] or 0) == int(actual[1])
    )


def _unique_redactions(extraction: SessionExtraction, source_updated: int | None) -> list[tuple[str, str, str, str, int]]:
    times = {message.id: message.time_created or source_updated or 0 for message in extraction.messages}
    unique = {
        (message_id, event.pattern, event.sha256)
        for message_id, event in extraction.redactions
    }
    return [
        (
            extraction.session_id,
            message_id,
            pattern,
            sha256,
            times.get(message_id, source_updated or 0) if message_id is not None else source_updated or 0,
        )
        for message_id, pattern, sha256 in sorted(unique, key=lambda item: (item[0] or "", item[1], item[2]))
    ]


def persist_session(
    target: sqlite3.Connection,
    extraction: SessionExtraction,
    *,
    workspace_id: str,
    fingerprint: str,
    source_updated: int | None,
) -> int:
    """Replace one session atomically; return the unique inserted logs."""

    message_rows = [
        (m.id, m.session_id, m.seq, m.role, m.time_created, m.text)
        for m in extraction.messages
    ]
    part_rows = [
        (p.id, p.message_id, p.session_id, p.ordinal, p.kind, p.call_id, p.text, canonical_json(p.meta))
        for p in extraction.parts
    ]
    redaction_rows = _unique_redactions(extraction, source_updated)
    state_updated = source_updated or 0
    with target:
        target.execute("DELETE FROM message WHERE session_id=?", (extraction.session_id,))
        target.execute("DELETE FROM redaction_log WHERE session_id=?", (extraction.session_id,))
        target.execute("DELETE FROM ingest_state WHERE key LIKE ?", (f"{MESSAGE_META_PREFIX}{extraction.session_id}:%",))
        target.execute("DELETE FROM ingest_state WHERE key=?", (f"{SOURCE_STATE_PREFIX}{extraction.session_id}",))
        target.executemany(
            "INSERT INTO message(id,session_id,seq,role,time_created,text) VALUES (?,?,?,?,?,?)",
            message_rows,
        )
        target.executemany(
            "INSERT INTO part(id,message_id,session_id,ordinal,kind,call_id,text,meta) VALUES (?,?,?,?,?,?,?,?)",
            part_rows,
        )
        target.executemany(
            "INSERT INTO redaction_log(session_id,message_id,pattern,sha256,created_at) VALUES (?,?,?,?,?)",
            redaction_rows,
        )
        target.executemany(
            "INSERT INTO ingest_state(key,value,updated_at) VALUES (?,?,?)",
            extraction.message_meta_items,
        )
        target.execute(
            "INSERT INTO ingest_state(key,value,updated_at) VALUES (?,?,?)",
            (f"{SOURCE_STATE_PREFIX}{extraction.session_id}", fingerprint, state_updated),
        )
        updated = target.execute(
            """UPDATE session SET title=?,msg_count=?,part_count=?,content_hash=?
               WHERE id=? AND workspace_id=?""",
            (
                extraction.title,
                len(extraction.messages),
                len(extraction.parts),
                extraction.content_hash,
                extraction.session_id,
                workspace_id,
            ),
        )
        if updated.rowcount != 1:
            raise RuntimeError(f"workspace/session changed during extraction: {extraction.session_id}")
    return len(redaction_rows)


def _counts_for_skipped(target: sqlite3.Connection, session_id: str) -> tuple[int, int]:
    row = target.execute(
        "SELECT (SELECT COUNT(*) FROM message WHERE session_id=?), (SELECT COUNT(*) FROM part WHERE session_id=?)",
        (session_id, session_id),
    ).fetchone()
    return int(row[0]), int(row[1])


def run_extraction(
    *,
    source_path: pathlib.Path,
    target_path: pathlib.Path,
    rebuild: bool = False,
    dry_run: bool = False,
    session_ids: Iterable[str] | None = None,
    expect_sessions: int | None = None,
    check_secrets: bool = False,
    progress: bool = True,
) -> RunStats:
    """Run the ETL; in ``dry_run`` the target is never opened for writing."""

    started = time.monotonic()
    source_path = source_path.resolve()
    target_path = target_path.resolve()
    if source_path == target_path:
        raise ValueError("origen y destino deben ser archivos distintos")
    if not source_path.is_file():
        raise FileNotFoundError(f"no existe origen: {source_path}")
    if not target_path.is_file():
        raise FileNotFoundError(f"target not found (use a phase-1 copy): {target_path}")
    selected = set(session_ids) if session_ids else None
    stats = RunStats(dry_run=dry_run, rebuild=rebuild)
    source = readonly_connection(source_path)
    target = readonly_connection(target_path) if dry_run else writable_connection(target_path)
    try:
        preflight_source(source, selected)
        sources = load_source_sessions(source, selected)
        targets = _target_sessions(target, selected)
        stats.source_sessions = len(sources)
        stats.target_sessions = len(targets)
        if expect_sessions is not None and len(sources) != expect_sessions:
            raise RuntimeError(f"se esperaban {expect_sessions} sesiones V2, hay {len(sources)}")
        if selected is not None:
            missing_requested = selected - {session.id for session in sources}
            if missing_requested:
                raise RuntimeError(f"solicitudes ausentes en origen: {len(missing_requested)}")
        missing_target = [session.id for session in sources if session.id not in targets]
        if missing_target:
            raise RuntimeError(
                f"{len(missing_target)} source sessions are not classified in the target; "
                f"run the inventory first (first: {missing_target[0]})"
            )
        if selected is None:
            extras = set(targets) - {session.id for session in sources}
            if extras:
                stats.warnings.append(f"{len(extras)} sesiones de destino no existen en origen; no se borraron")

        redactor = Redactor()
        for index, session in enumerate(sources, 1):
            stats.source_messages += session.message_count
            stats.source_parts += session.source_part_count
            stored = targets[session.id]
            fingerprint = _source_fingerprint(session)
            if not rebuild and not dry_run and _can_skip(target, session, stored, fingerprint):
                stats.skipped_sessions += 1
                messages, parts = _counts_for_skipped(target, session.id)
                stats.messages += messages
                stats.parts += parts
                continue

            source_messages = source.execute(
                """SELECT id,session_id,type,seq,time_created,time_updated,data
                   FROM session_message WHERE session_id=? ORDER BY seq,id""",
                (session.id,),
            ).fetchall()
            source_parts = source.execute(
                """SELECT message_id,session_id,ordinal,type,call_id,time_created,time_updated,data
                   FROM session_part WHERE session_id=? ORDER BY message_id,ordinal""",
                (session.id,),
            ).fetchall()
            extraction = extract_session(
                session_id=session.id,
                title=session.title,
                source_messages=source_messages,
                source_parts=source_parts,
                redactor=redactor,
            )
            if len(extraction.messages) != session.message_count:
                raise RuntimeError(f"conteo de mensajes inconsistente en {session.id}")
            stats.extracted_sessions += 1
            stats.embedded_parts += extraction.embedded_parts
            if stored["content_hash"] != extraction.content_hash or not stored["content_hash"]:
                stats.changed_sessions += 1
            stats.messages += len(extraction.messages)
            stats.parts += len(extraction.parts)
            if not dry_run:
                stats.redactions += persist_session(
                    target,
                    extraction,
                    workspace_id=stored["workspace_id"],
                    fingerprint=fingerprint,
                    source_updated=session.time_updated,
                )
            else:
                stats.redactions += len({(mid, e.pattern, e.sha256) for mid, e in extraction.redactions})
            if progress and (index % 25 == 0 or index == len(sources)):
                print(f"progreso: {index}/{len(sources)} sesiones", flush=True)

        stats.validation = validate_target(
            target,
            session_ids=selected,
            check_secrets=check_secrets,
            redactor=redactor,
            dry_run=dry_run,
        )
        if stats.validation["errors"]:
            raise RuntimeError(f"target validation failed: {stats.validation['errors']}")
    finally:
        target.close()
        source.close()
    stats.elapsed_seconds = round(time.monotonic() - started, 3)
    return stats


def validate_target(
    target: sqlite3.Connection,
    *,
    session_ids: set[str] | None = None,
    check_secrets: bool = False,
    redactor: Redactor | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Validate foreign keys, counts, workspace inheritance and optional residue."""

    clause, params = _selected_clause(session_ids, "session_id")
    integrity = target.execute(
        f"""
        SELECT
          (SELECT COUNT(*) FROM message m WHERE 1=1 {clause}
             AND NOT EXISTS (SELECT 1 FROM session s WHERE s.id=m.session_id)) AS orphan_messages,
          (SELECT COUNT(*) FROM part p WHERE 1=1 {clause.replace('session_id', 'session_id')}
             AND NOT EXISTS (SELECT 1 FROM session s WHERE s.id=p.session_id)) AS orphan_parts_session,
          (SELECT COUNT(*) FROM part p WHERE 1=1 {clause.replace('session_id', 'session_id')}
             AND NOT EXISTS (SELECT 1 FROM message m WHERE m.id=p.message_id)) AS orphan_parts_message,
          (SELECT COUNT(*) FROM part p JOIN message m ON m.id=p.message_id
             WHERE 1=1 {clause.replace('session_id', 'p.session_id')} AND p.session_id<>m.session_id) AS mismatched_part_sessions,
          (SELECT COUNT(*) FROM part p
             JOIN session ps ON ps.id=p.session_id
             JOIN message m ON m.id=p.message_id
             JOIN session ms ON ms.id=m.session_id
             WHERE 1=1 {clause.replace('session_id', 'p.session_id')} AND ps.workspace_id<>ms.workspace_id) AS workspace_mismatches
        """,
        params * 5,
    ).fetchone()
    result: dict[str, Any] = {key: int(integrity[key] or 0) for key in integrity.keys()}
    fk_errors = target.execute("PRAGMA foreign_key_check").fetchall()
    result["foreign_key_errors"] = len(fk_errors)
    count_clause, count_params = _selected_clause(session_ids, "id")
    count_rows = target.execute(
        f"""
        SELECT COUNT(*) AS sessions,
          SUM(CASE WHEN content_hash IS NULL OR length(content_hash)<>64 THEN 1 ELSE 0 END) AS invalid_hashes,
          SUM(CASE WHEN workspace_id IS NULL OR workspace_id='' THEN 1 ELSE 0 END) AS missing_workspaces,
          SUM(CASE WHEN source<>'v2' THEN 1 ELSE 0 END) AS non_v2
        FROM session WHERE 1=1 {count_clause}
        """,
        count_params,
    ).fetchone()
    result.update({key: int(count_rows[key] or 0) for key in count_rows.keys()})
    if dry_run:
        result["invalid_hashes"] = 0
    session_count_clause, session_count_params = _selected_clause(session_ids, "s.id")
    bad_counts = target.execute(
        f"""
        SELECT COUNT(*) FROM session s
        WHERE 1=1 {session_count_clause}
          AND (s.msg_count<>(SELECT COUNT(*) FROM message m WHERE m.session_id=s.id)
            OR s.part_count<>(SELECT COUNT(*) FROM part p WHERE p.session_id=s.id))
        """,
        session_count_params,
    ).fetchone()[0]
    result["count_mismatches"] = int(bad_counts)
    if dry_run:
        result["count_mismatches"] = 0
    result["residual_secret_rows"] = 0
    residual_examples: list[str] = []
    if check_secrets:
        redactor = redactor or Redactor()
        # Solo columnas de texto crudo usuario/LLM; meta/ingest_state ya se
        # were redacted during extraction and contain stable placeholders.
        queries = (
            ("session", "SELECT id,title FROM session WHERE title IS NOT NULL" + clause.replace("session_id", "id"), params),
            ("message", "SELECT id,text FROM message WHERE text IS NOT NULL" + clause, params),
            ("part", "SELECT id,text FROM part WHERE text IS NOT NULL" + clause, params),
        )
        for label, sql, query_params in queries:
            cursor = target.execute(sql, query_params)
            while rows := cursor.fetchmany(200):
                for row in rows:
                    cleaned = redactor.redact_text(row[1])
                    if cleaned.events or cleaned.text != row[1]:
                        result["residual_secret_rows"] += 1
                        if len(residual_examples) < 10:
                            residual_examples.append(f"{label}:{row[0]}")
    result["residual_secret_examples"] = residual_examples
    zero_keys = (
        "orphan_messages",
        "orphan_parts_session",
        "orphan_parts_message",
        "mismatched_part_sessions",
        "workspace_mismatches",
        "foreign_key_errors",
        "invalid_hashes",
        "missing_workspaces",
        "non_v2",
        "count_mismatches",
        "residual_secret_rows",
    )
    result["errors"] = [key for key in zero_keys if result[key] != 0]
    return result
