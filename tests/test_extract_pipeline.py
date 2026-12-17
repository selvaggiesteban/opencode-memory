from __future__ import annotations

import json
import pathlib
import sqlite3
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from ocmem.extract import run_extraction
from ocmem.redact import Redactor


class ExtractionPipelineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(self.tmp.name)
        self.source = base / "source.db"
        self.target = base / "memory.db"
        src = sqlite3.connect(self.source)
        src.executescript(
            """
            CREATE TABLE project(id TEXT PRIMARY KEY);
            CREATE TABLE session_v2(id TEXT PRIMARY KEY,project_id TEXT,title TEXT,time_updated INTEGER);
            CREATE TABLE session_message(id TEXT PRIMARY KEY,session_id TEXT,type TEXT,seq INTEGER,
                                         time_created INTEGER,time_updated INTEGER,data TEXT);
            CREATE TABLE session_part(message_id TEXT,session_id TEXT,ordinal INTEGER,type TEXT,call_id TEXT,
                                      time_created INTEGER,time_updated INTEGER,data TEXT);
            INSERT INTO project VALUES ('p1'),('p2');
            INSERT INTO session_v2 VALUES
              ('ses_p','p1','Personal session',10),('ses_c','p2','Client session',20);
            """
        )
        secret = "sk-abcdefghijklmnopqrstuvwxyz1234"
        assistant = {
            "time": {"created": 2, "completed": 3}, "agent": "build",
            "model": {"id": "mock", "providerID": "test"},
            "content": [
                {"type": "text", "text": "Solution"},
                {"type": "reasoning", "text": "Razonamiento"},
                {"type": "tool", "id": "call-1", "name": "shell", "executed": True,
                 "state": {"status": "completed", "input": {"command": "echo password=abc123"},
                           "content": [{"type": "text", "text": "ok"}]}},
            ],
            "tokens": {"input": 1, "output": 2, "reasoning": 0, "cache": {"read": 0, "write": 0}},
        }
        src.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
                    ("msg_p", "ses_p", "user", 1, 1, 1, json.dumps({"text": f"clave {secret}", "type": "user"})))
        src.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
                    ("msg_a", "ses_p", "assistant", 2, 2, 3, json.dumps(assistant)))
        src.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
                    ("msg_c", "ses_c", "user", 1, 1, 1, json.dumps({"text": "texto cliente", "type": "user"})))
        src.execute("INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
                    ("msg_c", "ses_c", 0, "text", None, 1, 1, json.dumps({"type": "text", "text": "texto cliente"})))
        src.commit()
        src.close()

        dst = sqlite3.connect(self.target)
        dst.executescript((ROOT / "sql" / "01_esquema.sql").read_text(encoding="utf-8"))
        dst.executescript(
            """
            INSERT INTO workspace VALUES
              ('personal','personal','Personal','isolated'),('client:demo','client','Cliente','isolated');
            INSERT INTO project VALUES
              ('p1','personal','C:/p1','P1',NULL,1,NULL),('p2','client:demo','C:/p2','P2',NULL,1,NULL);
            INSERT INTO session(id,project_id,workspace_id,title,source,visibility) VALUES
              ('ses_p','p1','personal','Personal session','v2','active'),
              ('ses_c','p2','client:demo','Client session','v2','active');
            """
        )
        dst.commit()
        dst.close()
        self.secret = secret

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_redactor_covers_common_secrets_without_exposing_them(self) -> None:
        redactor = Redactor()
        result = redactor.redact_text(
            f"OPENAI_API_KEY={self.secret}\n"
            "Authorization: Bearer abcdefghi.jklmnopqr\n"
            "https://user:pass@example.com/db"
        )
        self.assertNotIn(self.secret, result.text)
        self.assertNotIn("abcdefghi.jklmnopqr", result.text)
        self.assertNotIn("user:pass", result.text)
        self.assertGreaterEqual(len(result.events), 3)
        self.assertTrue(redactor.is_clean(result.text))
        self.assertFalse(any(self.secret in str(event) for event in result.events))

    def test_embedded_extraction_redacts_and_is_idempotent(self) -> None:
        stats = run_extraction(
            source_path=self.source, target_path=self.target,
            session_ids={"ses_p"}, check_secrets=True, progress=False,
        )
        self.assertEqual(stats.messages, 2)
        self.assertEqual(stats.parts, 3)
        self.assertGreater(stats.redactions, 0)
        self.assertFalse(stats.validation["errors"], stats.validation)
        con = sqlite3.connect(self.target)
        raw = "\n".join(
            str(row[0]) for row in con.execute(
                """SELECT text FROM message UNION ALL SELECT text FROM part
                   UNION ALL SELECT meta FROM part UNION ALL SELECT value FROM ingest_state"""
            )
        )
        self.assertNotIn(self.secret, raw)
        self.assertNotIn("password=abc123", raw)
        first_hash = con.execute("SELECT content_hash FROM session WHERE id='ses_p'").fetchone()[0]
        self.assertEqual(con.execute("SELECT COUNT(*) FROM part WHERE session_id='ses_p'").fetchone()[0], 3)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM message WHERE session_id='ses_c'").fetchone()[0], 0)
        con.close()

        second = run_extraction(
            source_path=self.source, target_path=self.target,
            session_ids={"ses_p"}, check_secrets=True, progress=False,
        )
        self.assertEqual(second.skipped_sessions, 1)
        self.assertEqual(second.extracted_sessions, 0)
        con = sqlite3.connect(self.target)
        self.assertEqual(con.execute("SELECT content_hash FROM session WHERE id='ses_p'").fetchone()[0], first_hash)
        con.close()

    def test_source_parts_without_embedded_content_are_preserved(self) -> None:
        stats = run_extraction(
            source_path=self.source, target_path=self.target,
            session_ids={"ses_c"}, check_secrets=True, progress=False,
        )
        self.assertEqual(stats.messages, 1)
        self.assertEqual(stats.parts, 1)
        con = sqlite3.connect(self.target)
        row = con.execute("SELECT id,kind,text FROM part WHERE session_id='ses_c'").fetchone()
        self.assertEqual(row, ("msg_c:part:0", "text", "texto cliente"))
        con.close()

    def test_dry_run_does_not_write(self) -> None:
        stats = run_extraction(
            source_path=self.source, target_path=self.target,
            session_ids={"ses_p"}, dry_run=True, progress=False,
        )
        self.assertEqual(stats.messages, 2)
        con = sqlite3.connect(self.target)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM message").fetchone()[0], 0)
        self.assertIsNone(con.execute("SELECT content_hash FROM session WHERE id='ses_p'").fetchone()[0])
        con.close()


if __name__ == "__main__":
    unittest.main()
