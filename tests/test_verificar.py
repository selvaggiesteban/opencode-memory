from __future__ import annotations

import importlib.util
import pathlib
import sqlite3
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("verificar", ROOT / "scripts" / "verificar.py")
verificar = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
SPEC.loader.exec_module(verificar)


class VerificarTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.con = sqlite3.connect(pathlib.Path(self.tmp.name) / "memory.db")
        self.con.executescript((ROOT / "sql" / "01_esquema.sql").read_text(encoding="utf-8"))
        self.con.executescript(
            """
            INSERT INTO workspace VALUES
              ('personal','personal','Personal','isolated'),
              ('client:demo','client','Client','isolated');
            INSERT INTO session(id,workspace_id,title,source,visibility) VALUES
              ('ses_p','personal','Personal','v2','active'),
              ('ses_c','client:demo','Client','v2','active');
            INSERT INTO message VALUES
              ('msg_p','ses_p',1,'user',1,'clean text'),
              ('msg_c','ses_c',1,'user',1,'client text');
            """
        )

    def tearDown(self) -> None:
        self.con.close()
        self.tmp.cleanup()

    def names(self, report: dict) -> set[str]:
        return {v["check"] for v in report["violations"]}

    def test_clean_database(self) -> None:
        report = verificar.verify(self.con, set())
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["counts"]["message"], 2)
        self.assertIn("search_fts is empty", report["warnings"])

    def test_detects_cross_tenant_links_and_edges(self) -> None:
        self.con.executescript(
            """
            INSERT INTO insight VALUES (1,'personal','problem','x','','open',1,'manual');
            INSERT INTO session_insight VALUES (1,'ses_c','msg_c','');
            INSERT INTO entity VALUES (1,'tech','x','X');
            INSERT INTO session_entity VALUES ('ses_c',1,'personal',1,'');
            """
        )
        self.con.execute("INSERT INTO edge VALUES ('ses_p','ses_c','same_tech',1,'')")
        self.con.execute("INSERT INTO search_fts VALUES ('ses_c','personal','message','client text')")
        report = verificar.verify(self.con, set())
        self.assertFalse(report["ok"])
        self.assertLessEqual({
            "session_insight_workspace", "session_entity_workspace",
            "edge_cruza_tenant", "fts_workspace",
        }, self.names(report))
        self.assertIn("edge", report["cross_tenant_samples"])

    def test_detects_secret_and_requires_phase(self) -> None:
        self.con.execute("UPDATE message SET text='token sk-abcdefghijklmnopqrstuvwxyz1234' WHERE id='msg_p'")
        report = verificar.verify(self.con, {"indexed", "insights"})
        self.assertIn("secretos_sin_redactar", self.names(report))
        self.assertIn("require_indexed", self.names(report))
        self.assertIn("require_insights", self.names(report))

    def test_detects_duplicate_sequence(self) -> None:
        self.con.execute("INSERT INTO message VALUES ('msg_p2','ses_p',1,'assistant',2,'other')")
        report = verificar.verify(self.con, set())
        self.assertIn("message_seq_duplicado", self.names(report))


if __name__ == "__main__":
    unittest.main()
