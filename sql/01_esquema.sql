-- =====================================================================
-- 01_esquema.sql — canonical schema of the technical memory (memory.db)
-- SQLite 3.35+ (FTS5). Run: sqlite3 data/memory.db < sql/01_esquema.sql
-- =====================================================================

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_version (
  version   INTEGER PRIMARY KEY,
  applied_at INTEGER NOT NULL
);

-- ---------------------------------------------------------------- TENANTS
CREATE TABLE IF NOT EXISTS workspace (
  id     TEXT PRIMARY KEY,                -- 'personal' | 'client:<slug>'
  kind   TEXT NOT NULL CHECK (kind IN ('personal','client')),
  name   TEXT NOT NULL,
  policy TEXT NOT NULL DEFAULT 'isolated' -- 'isolated' | 'shareable'
);

CREATE TABLE IF NOT EXISTS client_domain (
  workspace_id TEXT NOT NULL REFERENCES workspace(id) ON DELETE CASCADE,
  domain       TEXT NOT NULL,
  PRIMARY KEY (workspace_id, domain)
);

-- --------------------------------------------------------------- CONTEXT
CREATE TABLE IF NOT EXISTS project (
  id            TEXT PRIMARY KEY,
  workspace_id  TEXT NOT NULL REFERENCES workspace(id),
  canonical     TEXT NOT NULL,
  name          TEXT,
  vcs           TEXT,
  time_created  INTEGER,
  time_archived INTEGER
);

CREATE TABLE IF NOT EXISTS session (
  id            TEXT PRIMARY KEY,
  project_id    TEXT REFERENCES project(id),
  workspace_id  TEXT NOT NULL REFERENCES workspace(id),
  parent_id     TEXT,
  title         TEXT,
  source        TEXT NOT NULL CHECK (source IN ('v2','legacy')),
  visibility    TEXT NOT NULL CHECK (visibility IN ('active','archived')),
  tenant_metodo TEXT,                     -- 'señal' | 'proyecto' | 'revision'
  directory     TEXT,
  model         TEXT,
  agent         TEXT,
  cost          REAL DEFAULT 0,
  tokens_in     INTEGER DEFAULT 0,
  tokens_out    INTEGER DEFAULT 0,
  time_created  INTEGER,
  time_updated  INTEGER,
  msg_count     INTEGER DEFAULT 0,
  part_count    INTEGER DEFAULT 0,
  content_hash  TEXT,
  enriched_at   INTEGER,
  enrich_model  TEXT,
  enrich_version INTEGER
);
CREATE INDEX IF NOT EXISTS idx_session_ws   ON session(workspace_id, visibility, time_updated DESC);
CREATE INDEX IF NOT EXISTS idx_session_proj ON session(project_id);
CREATE INDEX IF NOT EXISTS idx_session_hash ON session(content_hash);

-- ----------------------------------------------------------- CONVERSATION
CREATE TABLE IF NOT EXISTS message (
  id           TEXT PRIMARY KEY,
  session_id   TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE,
  seq          INTEGER,
  role         TEXT,                      -- user | assistant | system | synthetic | tool
  time_created INTEGER,
  text         TEXT
);
CREATE INDEX IF NOT EXISTS idx_message_session ON message(session_id, seq);

CREATE TABLE IF NOT EXISTS part (
  id         TEXT PRIMARY KEY,
  message_id TEXT NOT NULL REFERENCES message(id) ON DELETE CASCADE,
  session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE,
  ordinal    INTEGER,
  kind       TEXT,                        -- text | reasoning | tool | file | patch
  call_id    TEXT,
  text       TEXT,
  meta       TEXT                         -- JSON: tool, input, path, status
);
CREATE INDEX IF NOT EXISTS idx_part_session ON part(session_id, ordinal);

-- -------------------------------------------------------------- ENTITIES
CREATE TABLE IF NOT EXISTS entity (
  id    INTEGER PRIMARY KEY,
  type  TEXT NOT NULL CHECK (type IN
        ('domain','client','tech','library','file','command','error','service','person','topic')),
  key   TEXT NOT NULL,
  label TEXT,
  UNIQUE (type, key)
);

CREATE TABLE IF NOT EXISTS session_entity (
  session_id   TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE,
  entity_id    INTEGER NOT NULL REFERENCES entity(id) ON DELETE CASCADE,
  workspace_id TEXT NOT NULL,
  weight       REAL DEFAULT 1.0,
  evidence     TEXT,
  PRIMARY KEY (session_id, entity_id)
);
CREATE INDEX IF NOT EXISTS idx_se_entity ON session_entity(entity_id);

-- ---------------------------------------------------------- KNOWLEDGE
CREATE TABLE IF NOT EXISTS insight (
  id           INTEGER PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspace(id),
  kind         TEXT NOT NULL CHECK (kind IN
               ('problem','solution','decision','rejected_decision','error',
                'pending','reusable','config','prompt','pattern')),
  title        TEXT NOT NULL,
  body         TEXT,
  status       TEXT,                      -- open | done | abandoned | unknown
  confidence   REAL,
  origin       TEXT NOT NULL DEFAULT 'llm' -- llm | rule | manual
);

CREATE TABLE IF NOT EXISTS session_insight (
  insight_id INTEGER NOT NULL REFERENCES insight(id) ON DELETE CASCADE,
  session_id TEXT    NOT NULL REFERENCES session(id) ON DELETE CASCADE,
  message_id TEXT,
  quote      TEXT,
  PRIMARY KEY (insight_id, session_id)
);

CREATE TABLE IF NOT EXISTS artifact (
  id           INTEGER PRIMARY KEY,
  workspace_id TEXT NOT NULL,
  kind         TEXT CHECK (kind IN ('snippet','command','config','sql','prompt','procedure')),
  language     TEXT,
  title        TEXT,
  body         TEXT,
  hash         TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS session_artifact (
  artifact_id INTEGER NOT NULL REFERENCES artifact(id) ON DELETE CASCADE,
  session_id  TEXT    NOT NULL REFERENCES session(id) ON DELETE CASCADE,
  message_id  TEXT,
  PRIMARY KEY (artifact_id, session_id)
);

-- ------------------------------------------------------------------ GRAPH
CREATE TABLE IF NOT EXISTS edge (
  src_session TEXT NOT NULL,
  dst_session TEXT NOT NULL,
  kind        TEXT NOT NULL CHECK (kind IN
              ('same_domain','same_file','same_tech','fork','temporal','shared_error','same_client')),
  weight      REAL DEFAULT 1.0,
  evidence    TEXT,
  PRIMARY KEY (src_session, dst_session, kind)
);

-- --------------------------------------------------------------- SEARCH
CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
  session_id   UNINDEXED,
  workspace_id UNINDEXED,
  kind,
  text,
  tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS embedding (
  chunk_id     TEXT PRIMARY KEY,
  session_id   TEXT NOT NULL,
  workspace_id TEXT NOT NULL,
  kind         TEXT,
  text         TEXT,
  vec          BLOB,
  dim          INTEGER,
  model        TEXT
);
CREATE INDEX IF NOT EXISTS idx_emb_ws ON embedding(workspace_id);

-- ------------------------------------------------------------- OPERATIONS
CREATE TABLE IF NOT EXISTS ingest_state (
  key        TEXT PRIMARY KEY,
  value      TEXT,
  updated_at INTEGER
);

CREATE TABLE IF NOT EXISTS redaction_log (
  id         INTEGER PRIMARY KEY,
  session_id TEXT,
  message_id TEXT,
  pattern    TEXT,
  sha256     TEXT,
  created_at INTEGER
);

CREATE TABLE IF NOT EXISTS mcp_audit (
  id           INTEGER PRIMARY KEY,
  ts           INTEGER NOT NULL,
  tool         TEXT NOT NULL,
  workspace_id TEXT NOT NULL,
  query_hash   TEXT,
  rows         INTEGER
);

INSERT OR IGNORE INTO schema_version(version, applied_at)
VALUES (1, CAST(strftime('%s','now') AS INTEGER) * 1000);
