-- =====================================================================
-- 02_vistas_inventario.sql — staging + local views (phase 1)
--
-- SQLite does not allow CREATE VIEW referencing tables from another attached
-- database, so tables are MATERIALIZED into memory.db first and the local
-- views are created afterwards.
--
-- Usage:
--   1) snapshot (NEVER against the live database). The source path comes from
--      the OCMEM_SOURCE_DB environment variable, for example:
--        python -c "import os,sqlite3; s=sqlite3.connect(os.environ['OCMEM_SOURCE_DB'], uri=True); d=sqlite3.connect(r'data\source-snapshot.db'); s.backup(d); d.close(); s.close()"
--   2) staging + views:
--        sqlite3 data\memory.db < sql\02_vistas_inventario.sql
--   3) query:
--        sqlite3 -header -column data\memory.db "SELECT * FROM v_inventario ORDER BY actualizada DESC LIMIT 5;"
-- =====================================================================

-- Adjust this path to your actual snapshot:
ATTACH DATABASE 'data/source-snapshot.db' AS oc;

-- ---------------------------------------------------------------- PROJECTS
DROP TABLE IF EXISTS st_project;
CREATE TABLE st_project AS
SELECT
  p.id                                    AS project_id,
  p.worktree                              AS canonical,
  p.name,
  p.vcs,
  p.time_created,
  p.time_updated,
  p.time_archived,
  COALESCE(p.time_archived,0) > 0         AS archivado
FROM oc.project p;

-- ------------------------------------------------- UNIFIED V1+V2 SESSIONS
-- Dedupe: when the id exists in session_v2, V2 wins; the rest are legacy.
DROP TABLE IF EXISTS st_session;
CREATE TABLE st_session AS
SELECT
  v.id, v.project_id, v.parent_id, v.title, v.directory,
  'v2' AS source,
  CASE WHEN COALESCE(v.time_archived,0) > 0 THEN 'archived' ELSE 'active' END AS visibility,
  v.time_created, v.time_updated,
  COALESCE(v.cost,0)         AS cost,
  COALESCE(v.tokens_input,0) AS tokens_input,
  COALESCE(v.tokens_output,0) AS tokens_output,
  v.model, v.agent
FROM oc.session_v2 v
UNION ALL
SELECT
  l.id, l.project_id, l.parent_id, l.title, l.directory,
  'legacy',
  CASE WHEN COALESCE(l.time_archived,0) > 0 THEN 'archived' ELSE 'active' END,
  l.time_created, l.time_updated,
  COALESCE(l.cost,0), COALESCE(l.tokens_input,0), COALESCE(l.tokens_output,0),
  l.model, l.agent
FROM oc.session l
WHERE NOT EXISTS (SELECT 1 FROM oc.session_v2 v2 WHERE v2.id = l.id);

-- --------------------------------------------------- PER-SESSION METRICS
DROP TABLE IF EXISTS st_counts;
CREATE TABLE st_counts AS
SELECT
  s.id,
  CASE s.source
    WHEN 'v2' THEN (SELECT COUNT(*) FROM oc.session_message m WHERE m.session_id = s.id)
    ELSE           (SELECT COUNT(*) FROM oc.message        m WHERE m.session_id = s.id)
  END AS mensajes,
  CASE s.source
    WHEN 'v2' THEN (SELECT COUNT(*) FROM oc.session_part p WHERE p.session_id = s.id)
    ELSE           (SELECT COUNT(*) FROM oc.part        p WHERE p.session_id = s.id)
  END AS partes,
  (SELECT COUNT(*) FROM oc.todo t WHERE t.session_id = s.id) AS todos
FROM st_session s;

-- ------------------------------------------------------------------ VIEWS
DROP VIEW IF EXISTS v_project;
CREATE VIEW v_project AS
SELECT project_id, canonical, name, vcs,
       time_created, time_updated, time_archived,
       datetime(time_created/1000,'unixepoch','localtime') AS creado,
       datetime(time_updated/1000,'unixepoch','localtime') AS actualizado,
       archivado
FROM st_project;

DROP VIEW IF EXISTS v_session;
CREATE VIEW v_session AS
SELECT id, project_id, parent_id, title, directory, source, visibility,
       time_created, time_updated, cost, tokens_input, tokens_output, model, agent
FROM st_session;

DROP VIEW IF EXISTS v_session_counts;
CREATE VIEW v_session_counts AS
SELECT id, mensajes, partes, todos FROM st_counts;

DROP VIEW IF EXISTS v_inventario;
CREATE VIEW v_inventario AS
SELECT
  s.id                                    AS session_id,
  s.project_id,
  p.canonical                             AS proyecto,
  s.title                                 AS titulo,
  s.source,
  s.visibility,
  CASE WHEN s.parent_id IS NULL OR s.parent_id = '' THEN 'principal' ELSE 'subagente' END AS tipo,
  datetime(s.time_created/1000,'unixepoch','localtime') AS creada,
  datetime(s.time_updated/1000,'unixepoch','localtime') AS actualizada,
  s.model, s.agent,
  s.cost, s.tokens_input, s.tokens_output,
  c.mensajes, c.partes, c.todos
FROM st_session s
LEFT JOIN st_project p        ON p.project_id = s.project_id
LEFT JOIN st_counts  c        ON c.id = s.id;

-- ---------------------------------------------------------------- CHECKS
-- Reconcile these against your own source database:
--   SELECT COUNT(*) FROM v_session;                                 -- total sessions
--   SELECT source, COUNT(*) FROM v_session GROUP BY source;         -- v2 vs legacy split
--   SELECT visibility, COUNT(*) FROM v_session GROUP BY visibility; -- active vs archived
--   SELECT SUM(mensajes) FROM v_session_counts;                     -- total messages
--   SELECT SUM(todos)    FROM v_session_counts;                     -- total pending todos

DETACH DATABASE oc;
