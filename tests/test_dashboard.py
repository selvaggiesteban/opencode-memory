from __future__ import annotations

import importlib.util
import pathlib
import sqlite3
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("dashboard", ROOT / "scripts" / "dashboard.py")
dashboard = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
SPEC.loader.exec_module(dashboard)


class DashboardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = pathlib.Path(self.tmp.name) / "memory.db"
        self.con = sqlite3.connect(self.db)
        self.con.row_factory = sqlite3.Row
        self.con.executescript((ROOT / "sql" / "01_esquema.sql").read_text(encoding="utf-8"))
        self.con.executescript(
            """
            CREATE TABLE st_counts(id TEXT, mensajes INTEGER, partes INTEGER, todos INTEGER);
            INSERT INTO workspace VALUES
              ('personal','personal','Personal','isolated'),
              ('client:demo','client','Demo Client','isolated');
            INSERT INTO project VALUES
              ('p1','personal','C:/personal','Personal',NULL,1,NULL),
              ('p2','client:demo','C:/client','Client',NULL,1,NULL);
            INSERT INTO session(id,project_id,workspace_id,title,source,visibility,
                                tenant_metodo,time_created,time_updated,msg_count,tokens_in,tokens_out)
            VALUES
              ('ses_personal','p1','personal','Private project','v2','active','proyecto',1704067200000,1704153600000,12,100,20),
              ('ses_cliente','p2','client:demo','Client project','v2','active','proyecto',1704067200000,1704153600000,9,200,30);
            INSERT INTO st_counts VALUES ('ses_personal',12,5,2),('ses_cliente',9,4,1);
            INSERT INTO message VALUES
              ('msg_personal','ses_personal',1,'user',1704067200000,'hello'),
              ('msg_cliente','ses_cliente',1,'user',1704067200000,'hello client');
            INSERT INTO insight(id,workspace_id,kind,title,body,status,confidence,origin)
            VALUES
              (1,'personal','decision','Personal secret decision','PERSONAL-ONLY text','done',1,'manual'),
              (2,'client:demo','decision','Client decision','CLIENT-ONLY text','done',1,'llm');
            INSERT INTO session_insight VALUES
              (1,'ses_personal','msg_personal',''),(2,'ses_cliente','msg_cliente','');
            """
        )
        self.con.commit()

    def tearDown(self) -> None:
        self.con.close()
        self.tmp.cleanup()

    def test_workspace_dashboard_never_contains_other_tenant(self) -> None:
        out = pathlib.Path(self.tmp.name) / "personal"
        dashboard.generate(self.con, "personal", out, 1704153600000)
        page = (out / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("Private project", page)
        self.assertIn("Personal secret decision", page)
        self.assertNotIn("Client project", page)
        self.assertNotIn("CLIENT-ONLY", page)
        decisions = (out / "decisions.md").read_text(encoding="utf-8")
        self.assertIn("PERSONAL-ONLY", decisions)
        self.assertNotIn("CLIENT-ONLY", decisions)
        project_doc = (out / "proyectos" / "p1.md").read_text(encoding="utf-8")
        self.assertIn("ses_personal", project_doc)
        self.assertNotIn("ses_cliente", project_doc)

    def test_all_writes_separate_files(self) -> None:
        base = pathlib.Path(self.tmp.name) / "reports"
        for ws in ("personal", "client:demo"):
            dashboard.generate(self.con, ws, base / "workspaces" / dashboard.slug(ws), 1704153600000)
        personal = (base / "workspaces" / "personal" / "dashboard.html").read_text(encoding="utf-8")
        client = (base / "workspaces" / "client-demo" / "dashboard.html").read_text(encoding="utf-8")
        self.assertNotIn("CLIENT-ONLY", personal)
        self.assertNotIn("PERSONAL-ONLY", client)

    def test_metrics_do_not_sum_other_workspace(self) -> None:
        result = dashboard.metrics(self.con, "personal")
        self.assertEqual(result["sessions"], 1)
        self.assertEqual(result["messages"], 12)
        self.assertEqual(result["tokens_in"], 100)
        self.assertEqual(result["todos"], 2)
        self.assertEqual(result["extracted_messages"], 1)

    def test_unknown_workspace_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            dashboard.generate(self.con, "client:otro", pathlib.Path(self.tmp.name) / "x", 1)


if __name__ == "__main__":
    unittest.main()
