PRAGMA foreign_keys = ON;
CREATE TABLE workspace (id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, policy TEXT NOT NULL DEFAULT 'isolated');
CREATE TABLE project (id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspace(id), canonical TEXT NOT NULL, name TEXT, vcs TEXT, time_created INTEGER, time_archived INTEGER);
CREATE TABLE session (
 id TEXT PRIMARY KEY, project_id TEXT REFERENCES project(id), workspace_id TEXT NOT NULL REFERENCES workspace(id), parent_id TEXT,
 title TEXT, source TEXT NOT NULL, visibility TEXT NOT NULL, tenant_metodo TEXT, directory TEXT, model TEXT, agent TEXT,
 cost REAL DEFAULT 0, tokens_in INTEGER DEFAULT 0, tokens_out INTEGER DEFAULT 0, time_created INTEGER, time_updated INTEGER,
 msg_count INTEGER DEFAULT 0, part_count INTEGER DEFAULT 0, content_hash TEXT, enriched_at INTEGER, enrich_model TEXT, enrich_version INTEGER
);
CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE, seq INTEGER, role TEXT, time_created INTEGER, text TEXT);
CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT NOT NULL REFERENCES message(id) ON DELETE CASCADE, session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE, ordinal INTEGER, kind TEXT, call_id TEXT, text TEXT, meta TEXT);
CREATE TABLE insight (id INTEGER PRIMARY KEY, workspace_id TEXT NOT NULL REFERENCES workspace(id), kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT, status TEXT, confidence REAL, origin TEXT NOT NULL DEFAULT 'llm');
CREATE TABLE session_insight (insight_id INTEGER NOT NULL REFERENCES insight(id) ON DELETE CASCADE, session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE, message_id TEXT, quote TEXT, PRIMARY KEY (insight_id, session_id));
CREATE TABLE artifact (id INTEGER PRIMARY KEY, workspace_id TEXT NOT NULL, kind TEXT, language TEXT, title TEXT, body TEXT, hash TEXT UNIQUE);
CREATE TABLE session_artifact (artifact_id INTEGER NOT NULL REFERENCES artifact(id) ON DELETE CASCADE, session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE, message_id TEXT, PRIMARY KEY (artifact_id, session_id));
CREATE TABLE ingest_state (key TEXT PRIMARY KEY, value TEXT, updated_at INTEGER);
CREATE TABLE redaction_log (id INTEGER PRIMARY KEY, session_id TEXT, message_id TEXT, pattern TEXT, sha256 TEXT, created_at INTEGER);
