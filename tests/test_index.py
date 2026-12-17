from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests" / "fixtures" / "index"))

from make_fixture import build_fixture  # noqa: E402
from ocmem.index import IndexValidationError, extract_document, index_database, validate_index  # noqa: E402
from ocmem.search import search  # noqa: E402


class IndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="ocmem-index-")
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / "fixture.db"
        self.con = build_fixture(self.db_path)
        self.addCleanup(self.con.close)

    def snapshot(self) -> dict:
        return {
            "fts": self.con.execute("SELECT rowid,session_id,workspace_id,kind,text FROM search_fts ORDER BY rowid").fetchall(),
            "documents": self.con.execute("SELECT * FROM search_document ORDER BY fts_rowid").fetchall(),
            "state": self.con.execute("SELECT * FROM search_state ORDER BY session_id").fetchall(),
            "entities": self.con.execute("SELECT * FROM entity ORDER BY id").fetchall(),
            "links": self.con.execute("SELECT * FROM session_entity ORDER BY session_id,entity_id").fetchall(),
        }

    def test_indexes_titles_messages_parts_and_empty_session(self) -> None:
        stats = index_database(self.con)
        self.assertEqual(stats.sessions_seen, 5)
        self.assertEqual(stats.sessions_indexed, 5)
        self.assertEqual(stats.documents_written, 17)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM search_state WHERE session_id='ses-empty' AND document_count=0").fetchone()[0], 1)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM search_document WHERE kind='part' AND part_id='pa3'").fetchone()[0], 1)
        self.assertTrue(validate_index(self.con)["ok"])

    def test_empty_database_is_valid(self) -> None:
        empty_path = Path(self.temp.name) / "empty.db"
        empty = build_fixture(empty_path, empty=True)
        self.addCleanup(empty.close)
        stats = index_database(empty)
        self.assertEqual(stats.sessions_seen, 0)
        self.assertEqual(stats.documents_total, 0)
        self.assertTrue(validate_index(empty)["ok"])
        self.assertEqual(search(empty, "gallery", "personal"), [])

    def test_second_run_is_byte_for_byte_idempotent(self) -> None:
        index_database(self.con)
        before = self.snapshot()
        stats = index_database(self.con)
        self.assertEqual(stats.sessions_indexed, 0)
        self.assertEqual(stats.sessions_skipped, 5)
        self.assertEqual(self.snapshot(), before)

    def test_content_change_reindexes_one_session_without_session_hash(self) -> None:
        index_database(self.con)
        self.con.execute("UPDATE message SET text='Platform replaced by renewed text' WHERE id='ma1'")
        self.con.commit()
        stats = index_database(self.con)
        self.assertEqual(stats.sessions_indexed, 1)
        self.assertEqual(stats.sessions_skipped, 4)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM search_document").fetchone()[0], 17)
        self.assertEqual(search(self.con, "WooCommerce", "client:alpha", kinds="message"), [])
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM session_entity se JOIN entity e ON e.id=se.entity_id WHERE se.session_id='ses-alpha' AND e.key='woocommerce'").fetchone()[0], 0)

    def test_workspace_move_removes_old_tenant_rows(self) -> None:
        index_database(self.con)
        self.con.execute("UPDATE session SET workspace_id='personal',project_id='project-personal' WHERE id='ses-beta'")
        self.con.commit()
        index_database(self.con)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM search_document WHERE session_id='ses-beta' AND workspace_id<>'personal'").fetchone()[0], 0)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM session_entity WHERE session_id='ses-beta' AND workspace_id<>'personal'").fetchone()[0], 0)
        self.assertEqual(search(self.con, "confidential", "client:beta"), [])
        self.assertTrue(all(row["session_id"] != "ses-beta" for row in search(self.con, "confidential", "client:beta")))
        self.assertTrue(validate_index(self.con)["ok"])

    def test_orphan_fts_is_detected_and_repaired(self) -> None:
        index_database(self.con)
        self.con.execute("INSERT INTO search_fts(session_id,workspace_id,kind,text) VALUES ('ses-beta','client:beta','message','residual')")
        self.con.commit()
        report = validate_index(self.con)
        self.assertFalse(report["ok"])
        self.assertEqual(report["checks"]["fts_without_metadata"], 1)
        stats = index_database(self.con)
        self.assertEqual(stats.orphan_fts_removed, 1)
        self.assertTrue(validate_index(self.con)["ok"])

    def test_source_orphans_and_cross_session_parts_fail(self) -> None:
        index_database(self.con)
        self.con.execute("PRAGMA foreign_keys=OFF")
        self.con.execute("INSERT INTO message(id,session_id,text) VALUES ('orphan','missing','secret')")
        self.con.commit()
        self.con.execute("PRAGMA foreign_keys=ON")
        report = validate_index(self.con)
        self.assertEqual(report["checks"]["messages_without_session"], 1)
        with self.assertRaises(IndexValidationError):
            index_database(self.con)
        self.con.execute("DELETE FROM message WHERE id='orphan'")
        self.con.execute("UPDATE part SET session_id='ses-beta' WHERE id='pa1'")
        self.con.commit()
        self.assertEqual(validate_index(self.con)["checks"]["part_message_session_mismatch"], 1)

    def test_entities_are_deterministic_normalized_and_evidenced(self) -> None:
        index_database(self.con)
        rows = self.con.execute(
            """SELECT e.type,e.key,se.workspace_id,se.weight,se.evidence,se.session_id
               FROM entity e JOIN session_entity se ON se.entity_id=e.id"""
        ).fetchall()
        keys = {(row[0], row[1]) for row in rows}
        self.assertIn(("domain", "alpha-shop.com.ar"), keys)
        self.assertIn(("file", "src/components/gallery.jsx"), keys)
        self.assertIn(("command", "npm run"), keys)
        self.assertIn(("command", "git status"), keys)
        self.assertIn(("command", "wrangler deploy"), keys)
        self.assertIn(("tech", "tool:edit"), keys)
        self.assertIn(("tech", "tool:bash"), keys)
        self.assertNotIn(("domain", "github.com"), keys)
        self.assertFalse(any(type_ == "error" and "error handling" in key for type_, key, *_rest in rows))

        valid_messages = {row[0]: row[1] for row in self.con.execute("SELECT id,session_id FROM message")}
        for type_, key, workspace, weight, raw_evidence, session_id in rows:
            self.assertGreaterEqual(weight, 1)
            self.assertEqual(workspace, self.con.execute("SELECT workspace_id FROM session WHERE id=?", (session_id,)).fetchone()[0])
            evidence = json.loads(raw_evidence)
            self.assertTrue(evidence)
            self.assertLessEqual(len(evidence), 5)
            for item in evidence:
                self.assertEqual(valid_messages[item["message_id"]], session_id)
                self.assertIn("quote", item)
                if type_ in ("domain", "file", "command", "error"):
                    self.assertEqual(key, key.lower())

    def test_entity_extractor_avoids_obvious_false_positives(self) -> None:
        found = extract_document(
            "See https://github.com/acme/repo and README. Version 1.2.3. No errors. Error handling.",
            message_id="m1",
        )
        self.assertFalse(any(item.type in ("domain", "file", "error") for item in found))


if __name__ == "__main__":
    unittest.main()
