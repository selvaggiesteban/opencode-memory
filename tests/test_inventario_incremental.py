from __future__ import annotations

import importlib.util
import pathlib
import sqlite3
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("inventario", ROOT / "scripts" / "inventario.py")
inventario = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
SPEC.loader.exec_module(inventario)


class InventarioIncrementalTest(unittest.TestCase):
    def test_persist_preserves_derived_memory_and_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            con = sqlite3.connect(pathlib.Path(tmp) / "memory.db")
            con.row_factory = sqlite3.Row
            con.executescript((ROOT / "sql" / "01_esquema.sql").read_text(encoding="utf-8"))
            con.executescript(
                """
                INSERT INTO workspace VALUES ('personal','personal','Personal','isolated');
                INSERT INTO project VALUES ('p1','personal','C:/p1','P1',NULL,1,NULL);
                INSERT INTO session(id,project_id,workspace_id,title,source,visibility,
                                    msg_count,content_hash,enriched_at,enrich_model)
                VALUES ('ses_1','p1','personal','Viejo','v2','active',1,'hash-estable',123,'mock');
                INSERT INTO message VALUES ('msg_1','ses_1',1,'user',1,'memoria que no debe perderse');
                INSERT INTO insight VALUES (1,'personal','decision','Conservar','','done',1,'manual');
                INSERT INTO session_insight VALUES (1,'ses_1','msg_1','');
                CREATE VIEW v_project AS
                  SELECT id project_id,canonical,name,vcs,time_created,time_archived FROM project;
                """
            )
            session = {
                "id": "ses_1", "project_id": "p1", "parent_id": None, "title": "New title",
                "source": "v2", "visibility": "active", "directory": "C:/p1", "model": None,
                "agent": None, "cost": 0, "tokens_input": 10, "tokens_output": 2,
                "time_created": 1, "time_updated": 2, "mensajes": 2, "partes": 0,
            }
            cfg = {
                "workspaces": [{"id": "personal", "kind": "personal", "name": "Personal"}],
                "client_domains": {}, "project_defaults": {},
            }
            inventario.persist(con, [session], {"ses_1": ("personal", "manual")}, cfg)
            row = con.execute(
                "SELECT title,msg_count,content_hash,enriched_at,enrich_model,tenant_metodo FROM session"
            ).fetchone()
            self.assertEqual(tuple(row), ("New title", 2, "hash-estable", 123, "mock", "manual"))
            self.assertEqual(con.execute("SELECT text FROM message").fetchone()[0], "memoria que no debe perderse")
            self.assertEqual(con.execute("SELECT COUNT(*) FROM insight").fetchone()[0], 1)
            con.close()


if __name__ == "__main__":
    unittest.main()
