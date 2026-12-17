"""Incremental indexing of sessions, messages and parts into the canonical FTS5."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Iterable

from .entities import Occurrence, evidence_json, extract_document, parse_meta, _meta_items


INDEX_VERSION = "ocmem-phase3-v1"
MIGRATION_PATH = Path(__file__).resolve().parents[3] / "sql" / "03_fts_entidades.sql"
DOCUMENT_KINDS = ("title", "message", "part")


@dataclass(slots=True)
class IndexStats:
    sessions_seen: int = 0
    sessions_indexed: int = 0
    sessions_skipped: int = 0
    documents_written: int = 0
    entity_links_written: int = 0
    orphan_fts_removed: int = 0
    documents_total: int = 0
    entity_links_total: int = 0

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


class IndexValidationError(RuntimeError):
    pass


def apply_migration(con: sqlite3.Connection) -> None:
    required = {"schema_version", "workspace", "session", "message", "part", "entity", "session_entity", "search_fts"}
    existing = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
    missing = sorted(required - existing)
    if missing:
        raise RuntimeError("faltan tablas del esquema 01: " + ", ".join(missing))
    con.executescript(MIGRATION_PATH.read_text(encoding="utf-8"))


def source_orphans(con: sqlite3.Connection) -> dict[str, int]:
    return {
        "blank_or_missing_session_workspace": con.execute(
            """SELECT COUNT(*) FROM session s LEFT JOIN workspace w ON w.id=s.workspace_id
               WHERE s.workspace_id IS NULL OR s.workspace_id='' OR w.id IS NULL"""
        ).fetchone()[0],
        "messages_without_session": con.execute(
            "SELECT COUNT(*) FROM message m LEFT JOIN session s ON s.id=m.session_id WHERE s.id IS NULL"
        ).fetchone()[0],
        "parts_without_session": con.execute(
            "SELECT COUNT(*) FROM part p LEFT JOIN session s ON s.id=p.session_id WHERE s.id IS NULL"
        ).fetchone()[0],
        "parts_without_message": con.execute(
            "SELECT COUNT(*) FROM part p LEFT JOIN message m ON m.id=p.message_id WHERE m.id IS NULL"
        ).fetchone()[0],
        "part_message_session_mismatch": con.execute(
            """SELECT COUNT(*) FROM part p JOIN message m ON m.id=p.message_id
               WHERE p.session_id<>m.session_id"""
        ).fetchone()[0],
    }


def _has_table(con: sqlite3.Connection, name: str) -> bool:
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?", (name,)
    ).fetchone() is not None


def validate_index(con: sqlite3.Connection, workspace_id: str | None = None) -> dict:
    """Return counts and problems; never writes and does not require non-empty data.
    If the index tables do not exist, it reports an empty index.
    """
    params: tuple[str, ...] = ()
    scope = ""
    if workspace_id is not None:
        if not workspace_id.strip():
            raise ValueError("workspace_id cannot be empty")
        scope = " WHERE workspace_id=?"
        params = (workspace_id,)

    # If search_document does not exist, the index is empty → validation passes
    if not _has_table(con, "search_document"):
        scoped_sessions = con.execute("SELECT COUNT(*) FROM session" + scope, params).fetchone()[0]
        return {
            "ok": True,
            "counts": {"sessions": scoped_sessions, "documents": 0, "entity_links": 0, "entities": 0},
            "checks": {"index_empty": True},
            "problems": [],
        }

    orphans = source_orphans(con)
    checks = {
        **orphans,
        "fts_without_metadata": con.execute(
            """SELECT COUNT(*) FROM search_fts f LEFT JOIN search_document d ON d.fts_rowid=f.rowid
               WHERE d.fts_rowid IS NULL AND f.kind IN ('title','message','part')"""
        ).fetchone()[0],
        "metadata_without_fts": con.execute(
            """SELECT COUNT(*) FROM search_document d LEFT JOIN search_fts f ON f.rowid=d.fts_rowid
               WHERE f.rowid IS NULL"""
        ).fetchone()[0],
        "document_workspace_or_id_mismatch": con.execute(
            """SELECT COUNT(*) FROM search_document d
               JOIN session s ON s.id=d.session_id JOIN search_fts f ON f.rowid=d.fts_rowid
               WHERE d.workspace_id<>s.workspace_id OR f.workspace_id<>d.workspace_id
                  OR f.session_id<>d.session_id OR f.kind<>d.kind"""
        ).fetchone()[0],
        "document_source_mismatch": con.execute(
            """SELECT COUNT(*) FROM search_document d
               LEFT JOIN message m ON m.id=d.message_id
               LEFT JOIN part p ON p.id=d.part_id
               WHERE (d.kind='message' AND (m.id IS NULL OR m.session_id<>d.session_id))
                  OR (d.kind='part' AND (m.id IS NULL OR p.id IS NULL OR m.session_id<>d.session_id
                                         OR p.session_id<>d.session_id OR p.message_id<>d.message_id))"""
        ).fetchone()[0],
        "state_workspace_mismatch": con.execute(
            """SELECT COUNT(*) FROM search_state st JOIN session s ON s.id=st.session_id
               WHERE st.workspace_id<>s.workspace_id"""
        ).fetchone()[0],
        "state_document_count_mismatch": con.execute(
            """SELECT COUNT(*) FROM search_state st
               WHERE st.document_count<>(SELECT COUNT(*) FROM search_document d WHERE d.session_id=st.session_id)"""
        ).fetchone()[0],
        "state_entity_count_mismatch": con.execute(
            """SELECT COUNT(*) FROM search_state st
               WHERE st.entity_count<>(SELECT COUNT(*) FROM session_entity se WHERE se.session_id=st.session_id)"""
        ).fetchone()[0],
        "entity_orphans": con.execute(
            """SELECT COUNT(*) FROM session_entity se
               LEFT JOIN session s ON s.id=se.session_id LEFT JOIN entity e ON e.id=se.entity_id
               WHERE s.id IS NULL OR e.id IS NULL"""
        ).fetchone()[0],
        "entity_workspace_mismatch": con.execute(
            """SELECT COUNT(*) FROM session_entity se JOIN session s ON s.id=se.session_id
               WHERE se.workspace_id<>s.workspace_id"""
        ).fetchone()[0],
    }
    scoped_state = con.execute(
        "SELECT COUNT(*) FROM search_state" + scope, params
    ).fetchone()[0]
    scoped_sessions = con.execute("SELECT COUNT(*) FROM session" + scope, params).fetchone()[0]
    checks["sessions_without_state"] = scoped_sessions - scoped_state
    problems = sorted(key for key, value in checks.items() if value)
    counts = {
        "sessions": scoped_sessions,
        "documents": con.execute("SELECT COUNT(*) FROM search_document" + scope, params).fetchone()[0],
        "entity_links": con.execute("SELECT COUNT(*) FROM session_entity" + scope, params).fetchone()[0],
        "entities": con.execute("SELECT COUNT(*) FROM entity").fetchone()[0],
    }
    return {"ok": not problems, "counts": counts, "checks": checks, "problems": problems}


def _dict_rows(cursor: sqlite3.Cursor) -> list[dict]:
    columns = [item[0] for item in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _hash_field(digest, value: object) -> None:
    if value is None:
        payload = b"<NULL>"
    elif isinstance(value, bytes):
        payload = value
    else:
        payload = str(value).encode("utf-8", "surrogatepass")
    digest.update(len(payload).to_bytes(8, "big"))
    digest.update(payload)


def _bundle_hash(session: dict, messages: list[dict], parts: list[dict]) -> str:
    digest = hashlib.sha256()
    _hash_field(digest, INDEX_VERSION)
    for key in (
        "id", "workspace_id", "project_id", "title", "directory", "time_created",
        "time_updated", "content_hash", "project_canonical",
    ):
        _hash_field(digest, session.get(key))
    for row in messages:
        for key in ("id", "session_id", "seq", "role", "time_created", "text"):
            _hash_field(digest, row.get(key))
    for row in parts:
        for key in ("id", "message_id", "session_id", "ordinal", "kind", "call_id", "text", "meta"):
            _hash_field(digest, row.get(key))
    return digest.hexdigest()


def _load_bundle(con: sqlite3.Connection, session: dict) -> tuple[list[dict], list[dict]]:
    messages = _dict_rows(con.execute(
        """SELECT id,session_id,seq,role,time_created,text FROM message
           WHERE session_id=? ORDER BY seq,id""", (session["id"],)
    ))
    parts = _dict_rows(con.execute(
        """SELECT id,message_id,session_id,ordinal,kind,call_id,text,meta FROM part
           WHERE session_id=? ORDER BY ordinal,id""", (session["id"],)
    ))
    return messages, parts


def _clean_text(value: object) -> str:
    return ("" if value is None else str(value)).replace("\x00", "").strip()


def _part_text(row: dict) -> str:
    pieces: list[str] = []
    text = _clean_text(row.get("text"))
    if text:
        pieces.append(text)
    for key, value in _meta_items(parse_meta(row.get("meta"))):
        normalized_key = key.casefold().replace("-", "_")
        if normalized_key in ("tool", "tool_name", "toolname", "path", "filepath", "file_path", "command", "cmd"):
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                rendered = f"{key}: {value}"
                if rendered not in text:
                    pieces.append(rendered)
    # Mantiene orden y elimina repeticiones exactas de metadatos anidados.
    return "\n".join(dict.fromkeys(pieces)).strip()


def _delete_fts_rows(con: sqlite3.Connection, rowids: Iterable[int]) -> None:
    con.executemany("DELETE FROM search_fts WHERE rowid=?", ((rowid,) for rowid in rowids))


def _remove_orphan_fts(con: sqlite3.Connection) -> int:
    rowids = [
        row[0]
        for row in con.execute(
            """SELECT f.rowid FROM search_fts f LEFT JOIN search_document d ON d.fts_rowid=f.rowid
               WHERE d.fts_rowid IS NULL AND f.kind IN ('title','message','part')"""
        )
    ]
    _delete_fts_rows(con, rowids)
    return len(rowids)


def _delete_session_index(con: sqlite3.Connection, session_id: str) -> None:
    rowids = [row[0] for row in con.execute("SELECT fts_rowid FROM search_document WHERE session_id=?", (session_id,))]
    _delete_fts_rows(con, rowids)
    con.execute("DELETE FROM search_document WHERE session_id=?", (session_id,))
    con.execute("DELETE FROM session_entity WHERE session_id=?", (session_id,))
    con.execute("DELETE FROM search_state WHERE session_id=?", (session_id,))


def _insert_document(
    con: sqlite3.Connection, *, session: dict, kind: str, key: str, text: str,
    message_id: str | None = None, part_id: str | None = None,
    role: str | None = None, part_kind: str | None = None, time_created: int | None = None,
) -> None:
    cur = con.execute(
        "INSERT INTO search_fts(session_id,workspace_id,kind,text) VALUES (?,?,?,?)",
        (session["id"], session["workspace_id"], kind, text),
    )
    rowid = cur.lastrowid
    if rowid is None:
        raise RuntimeError("SQLite did not return a rowid for search_fts")
    content_hash = hashlib.sha256(
        "\0".join((kind, key, session["workspace_id"], text)).encode("utf-8", "surrogatepass")
    ).hexdigest()
    con.execute(
        """INSERT INTO search_document(
               fts_rowid,document_key,session_id,workspace_id,message_id,part_id,kind,
               role,part_kind,time_created,content_hash
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            rowid, key, session["id"], session["workspace_id"], message_id, part_id, kind,
            role, part_kind, time_created, content_hash,
        ),
    )


def _index_entities(
    con: sqlite3.Connection, session: dict, messages: list[dict], parts: list[dict]
) -> int:
    roots = tuple(value for value in (session.get("directory"), session.get("project_canonical")) if value)
    occurrences: list[Occurrence] = []
    for row in messages:
        occurrences.extend(extract_document(row.get("text"), message_id=row["id"], roots=roots))
    for row in parts:
        occurrences.extend(
            extract_document(
                row.get("text"), message_id=row["message_id"], part_id=row["id"],
                meta=row.get("meta"), roots=roots,
            )
        )

    grouped: dict[tuple[str, str], list[Occurrence]] = {}
    for occurrence in set(occurrences):
        grouped.setdefault((occurrence.type, occurrence.key), []).append(occurrence)

    for (type_, key), items in sorted(grouped.items()):
        items.sort(key=lambda item: (item.message_id, item.part_id or "", item.category, item.quote))
        label = sorted({item.label for item in items}, key=lambda value: (value.casefold(), value))[0]
        con.execute(
            "INSERT INTO entity(type,key,label) VALUES (?,?,?) ON CONFLICT(type,key) DO NOTHING",
            (type_, key, label),
        )
        entity_id = con.execute("SELECT id FROM entity WHERE type=? AND key=?", (type_, key)).fetchone()[0]
        con.execute(
            """INSERT INTO session_entity(session_id,entity_id,workspace_id,weight,evidence)
               VALUES (?,?,?,?,?)""",
            (session["id"], entity_id, session["workspace_id"], float(len(items)), evidence_json(items)),
        )
    return len(grouped)


def _counts_match_state(con: sqlite3.Connection, session_id: str, state: sqlite3.Row | tuple) -> bool:
    documents = con.execute("SELECT COUNT(*) FROM search_document WHERE session_id=?", (session_id,)).fetchone()[0]
    entities = con.execute("SELECT COUNT(*) FROM session_entity WHERE session_id=?", (session_id,)).fetchone()[0]
    return documents == state[3] and entities == state[4]


def index_database(
    con: sqlite3.Connection, *, workspace_id: str | None = None, full: bool = False,
    validate: bool = True,
) -> IndexStats:
    """Index only changed sessions; one transaction covers FTS and metadata.

    ``session.content_hash`` is included in the hash but is not required: real
    texts and IDs always participate, so phase 2 may be empty or compute its hash
    with a different implementation.
    """
    if workspace_id is not None and not workspace_id.strip():
        raise ValueError("workspace_id cannot be empty")
    con.execute("PRAGMA foreign_keys=ON")
    apply_migration(con)
    source_checks = source_orphans(con)
    if any(source_checks.values()):
        raise IndexValidationError("inconsistent canonical tables: " + json.dumps(source_checks, sort_keys=True))

    stats = IndexStats()
    params: tuple[str, ...] = ()
    where = ""
    if workspace_id is not None:
        where = "WHERE s.workspace_id=?"
        params = (workspace_id,)
    sessions = _dict_rows(con.execute(
        f"""SELECT s.id,s.project_id,s.workspace_id,s.title,s.directory,s.time_created,
                   s.time_updated,s.content_hash,p.canonical AS project_canonical
            FROM session s LEFT JOIN project p ON p.id=s.project_id
            {where} ORDER BY s.id""",
        params,
    ))
    stats.sessions_seen = len(sessions)

    with con:
        stats.orphan_fts_removed = _remove_orphan_fts(con)
        for session in sessions:
            messages, parts = _load_bundle(con, session)
            content_hash = _bundle_hash(session, messages, parts)
            state = con.execute(
                """SELECT session_id,workspace_id,content_hash,document_count,entity_count,indexed_at
                   FROM search_state WHERE session_id=?""", (session["id"],)
            ).fetchone()
            if (
                not full and state is not None and state[1] == session["workspace_id"]
                and state[2] == content_hash and _counts_match_state(con, session["id"], state)
            ):
                stats.sessions_skipped += 1
                continue

            _delete_session_index(con, session["id"])
            document_count = 0
            title = _clean_text(session.get("title"))
            if title:
                _insert_document(
                    con, session=session, kind="title", key="title:" + session["id"],
                    text=title, time_created=session.get("time_created"),
                )
                document_count += 1
            for row in messages:
                text = _clean_text(row.get("text"))
                if not text:
                    continue
                _insert_document(
                    con, session=session, kind="message", key="message:" + row["id"], text=text,
                    message_id=row["id"], role=row.get("role"), time_created=row.get("time_created"),
                )
                document_count += 1
            roles = {row["id"]: row.get("role") for row in messages}
            for row in parts:
                text = _part_text(row)
                if not text:
                    continue
                _insert_document(
                    con, session=session, kind="part", key="part:" + row["id"], text=text,
                    message_id=row["message_id"], part_id=row["id"], role=roles.get(row["message_id"]),
                    part_kind=row.get("kind"), time_created=None,
                )
                document_count += 1
            entity_count = _index_entities(con, session, messages, parts)
            con.execute(
                """INSERT INTO search_state(
                       session_id,workspace_id,content_hash,document_count,entity_count,indexed_at
                   ) VALUES (?,?,?,?,?,?)""",
                (
                    session["id"], session["workspace_id"], content_hash, document_count,
                    entity_count, int(time.time() * 1000),
                ),
            )
            stats.sessions_indexed += 1
            stats.documents_written += document_count
            stats.entity_links_written += entity_count

    scope = " WHERE workspace_id=?" if workspace_id is not None else ""
    totals_params = (workspace_id,) if workspace_id is not None else ()
    stats.documents_total = con.execute("SELECT COUNT(*) FROM search_document" + scope, totals_params).fetchone()[0]
    stats.entity_links_total = con.execute("SELECT COUNT(*) FROM session_entity" + scope, totals_params).fetchone()[0]
    if validate:
        report = validate_index(con, workspace_id)
        if not report["ok"]:
            raise IndexValidationError("inconsistent index: " + ", ".join(report["problems"]))
    return stats
