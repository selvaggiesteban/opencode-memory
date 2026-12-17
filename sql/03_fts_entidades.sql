-- =====================================================================
-- 03_fts_entidades.sql — metadata and incrementality for phase 3
--
-- Does not modify search_fts or the canonical tables from 01_esquema.sql.
-- search_fts keeps exactly its four original columns; the rowid mapping adds
-- IDs, role, dates and hashes without requiring an FTS5 index rebuild.
-- =====================================================================

CREATE TABLE IF NOT EXISTS search_document (
  fts_rowid     INTEGER PRIMARY KEY,
  document_key  TEXT NOT NULL UNIQUE,       -- title:<sid> | message:<mid> | part:<pid>
  session_id    TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE,
  workspace_id  TEXT NOT NULL REFERENCES workspace(id),
  message_id    TEXT REFERENCES message(id) ON DELETE CASCADE,
  part_id       TEXT REFERENCES part(id) ON DELETE CASCADE,
  kind          TEXT NOT NULL CHECK (kind IN ('title','message','part')),
  role          TEXT,
  part_kind     TEXT,
  time_created  INTEGER,
  content_hash  TEXT NOT NULL,
  CHECK (workspace_id <> ''),
  CHECK (
    (kind = 'title'   AND message_id IS NULL AND part_id IS NULL) OR
    (kind = 'message' AND message_id IS NOT NULL AND part_id IS NULL) OR
    (kind = 'part'    AND message_id IS NOT NULL AND part_id IS NOT NULL)
  )
);

CREATE INDEX IF NOT EXISTS idx_search_document_ws
  ON search_document(workspace_id, session_id, kind);
CREATE INDEX IF NOT EXISTS idx_search_document_session
  ON search_document(session_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_search_document_message
  ON search_document(message_id) WHERE message_id IS NOT NULL AND kind = 'message';
CREATE UNIQUE INDEX IF NOT EXISTS idx_search_document_part
  ON search_document(part_id) WHERE part_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS search_state (
  session_id     TEXT PRIMARY KEY REFERENCES session(id) ON DELETE CASCADE,
  workspace_id   TEXT NOT NULL REFERENCES workspace(id),
  content_hash   TEXT NOT NULL,          -- hash calculado sobre contenido + metadatos
  document_count INTEGER NOT NULL DEFAULT 0 CHECK (document_count >= 0),
  entity_count   INTEGER NOT NULL DEFAULT 0 CHECK (entity_count >= 0),
  indexed_at     INTEGER NOT NULL,
  CHECK (workspace_id <> '')
);

CREATE INDEX IF NOT EXISTS idx_search_state_ws
  ON search_state(workspace_id, indexed_at);

INSERT OR IGNORE INTO schema_version(version, applied_at)
VALUES (3, CAST(strftime('%s','now') AS INTEGER) * 1000);
