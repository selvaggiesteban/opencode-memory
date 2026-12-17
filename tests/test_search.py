from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests" / "fixtures" / "index"))

from make_fixture import build_fixture  # noqa: E402
from ocmem.index import index_database  # noqa: E402
from ocmem.search import MAX_LIMIT, search  # noqa: E402


class SearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="ocmem-search-")
        self.addCleanup(self.temp.cleanup)
        self.con = build_fixture(Path(self.temp.name) / "fixture.db")
        self.addCleanup(self.con.close)
        index_database(self.con)

    def test_accents_and_safe_snippets(self) -> None:
        # Intentional diacritic coverage: the FTS tokenizer folds accents, so a
        # query without accents must match accented content and vice versa.
        # The accented strings below are deliberate test data, not prose.
        self.con.execute(
            "INSERT INTO session(id,project_id,workspace_id,title,source,visibility,directory) "
            "VALUES ('ses-accent','project-alpha','client:alpha','Galería de prueba','v2','active','C:/work/alpha')"
        )
        self.con.execute(
            "INSERT INTO message(id,session_id,seq,role,time_created,text) "
            "VALUES ('ma-accent','ses-accent',1,'user',1704067200000,'La galería falla de nuevo')"
        )
        self.con.commit()
        index_database(self.con)

        without_accent = search(self.con, "galeria", "client:alpha")
        with_accent = search(self.con, "galería", "client:alpha")
        self.assertTrue(without_accent)
        self.assertEqual(
            {(row["session_id"], row["kind"], row["message_id"], row["part_id"]) for row in without_accent},
            {(row["session_id"], row["kind"], row["message_id"], row["part_id"]) for row in with_accent},
        )
        self.assertTrue(any("galería" in row["snippet"] for row in without_accent))
        self.assertTrue(any("<mark>" in row["snippet"] for row in without_accent))

        hostile = search(self.con, "confidential", "client:alpha", kinds="message")
        self.assertTrue(hostile)
        self.assertNotIn("<script>", hostile[0]["snippet"])
        self.assertIn("&lt;script&gt;", hostile[0]["snippet"])
        self.assertIn("<mark>", hostile[0]["snippet"])
        self.assertIn("Confidential", hostile[0]["snippet"])

    def test_workspace_is_mandatory_and_exact(self) -> None:
        for invalid in (None, "", " ", "*", "client:alpha OR client:beta", "personal' OR 1=1 --"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                search(self.con, "gallery", invalid)

    def test_adversarial_isolation_and_fts_operators(self) -> None:
        expected = {
            "client:alpha": {"ses-alpha"},
            "client:beta": {"ses-beta"},
            "personal": {"ses-personal"},
        }
        for workspace, sessions in expected.items():
            rows = search(self.con, "confidential", workspace)
            self.assertTrue(rows)
            self.assertEqual({row["workspace_id"] for row in rows}, {workspace})
            self.assertEqual({row["session_id"] for row in rows}, sessions)

        for query in (
            "confidential OR beta",
            'confidential" OR workspace_id:client:beta --',
            "workspace_id:client:beta confidential",
            "* confidential",
        ):
            with self.subTest(query=query):
                rows = search(self.con, query, "client:alpha")
                self.assertTrue(all(row["workspace_id"] == "client:alpha" for row in rows))
                self.assertTrue(all(row["session_id"] == "ses-alpha" for row in rows))

    def test_tampered_fts_workspace_cannot_leak_document(self) -> None:
        rowid = self.con.execute("SELECT fts_rowid FROM search_document WHERE message_id='ma4'").fetchone()[0]
        self.con.execute("UPDATE search_fts SET workspace_id='client:beta' WHERE rowid=?", (rowid,))
        self.con.commit()
        rows = search(self.con, "confidential", "client:beta")
        self.assertTrue(rows)
        self.assertNotIn("ses-alpha", {row["session_id"] for row in rows})

    def test_project_kind_role_and_date_filters(self) -> None:
        titles = search(self.con, "gallery", "client:alpha", kinds=["title"])
        self.assertTrue(titles)
        self.assertEqual({row["kind"] for row in titles}, {"title"})
        self.assertIsNone(titles[0]["message_id"])

        user_messages = search(self.con, "gallery", "client:alpha", kinds="message", role="user")
        self.assertTrue(user_messages)
        self.assertEqual({row["role"] for row in user_messages}, {"user"})

        january = search(
            self.con, "gallery", "client:alpha", date_from="2026-01-01", date_to="2026-01-31",
        )
        self.assertTrue(january)
        self.assertEqual({row["session_id"] for row in january}, {"ses-alpha"})
        self.assertEqual(search(self.con, "gallery", "client:alpha", project="Beta Shop"), [])
        with self.assertRaises(ValueError):
            search(self.con, "gallery", "client:alpha", date_from="2026-02-01", date_to="2026-01-01")

    def test_basic_bm25_ranking_and_bounded_limit(self) -> None:
        rows = search(self.con, "rankingtoken", "personal", kinds="message")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["message_id"], "mp-short")
        self.assertLessEqual(rows[0]["rank"], rows[1]["rank"])
        self.assertEqual(len(search(self.con, "gallery", "client:alpha", limit=1)), 1)
        for invalid in (0, -1, MAX_LIMIT + 1, True):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                search(self.con, "gallery", "client:alpha", limit=invalid)

    def test_part_metadata_is_searchable_with_exact_provenance(self) -> None:
        rows = search(self.con, "wrangler", "client:alpha", kinds="part")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["session_id"], "ses-alpha")
        self.assertEqual(rows[0]["message_id"], "ma2")
        self.assertEqual(rows[0]["part_id"], "pa3")
        self.assertEqual(rows[0]["part_kind"], "tool")


class CliTests(unittest.TestCase):
    def test_help_index_and_validate_offline(self) -> None:
        script = ROOT / "scripts" / "indexar.py"
        help_result = subprocess.run(
            [sys.executable, str(script), "--help"], cwd=ROOT, text=True, capture_output=True,
        )
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("workspace", help_result.stdout)

        with tempfile.TemporaryDirectory(prefix="ocmem-cli-") as temp:
            path = Path(temp) / "fixture.db"
            con = build_fixture(path)
            con.close()
            indexed = subprocess.run(
                [sys.executable, str(script), "--db", str(path), "--workspace", "client:alpha"],
                cwd=ROOT, text=True, capture_output=True,
            )
            self.assertEqual(indexed.returncode, 0, indexed.stderr)
            self.assertEqual(json.loads(indexed.stdout)["sessions_seen"], 2)

            validated = subprocess.run(
                [sys.executable, str(script), "--db", str(path), "--workspace", "client:alpha", "--dry-run"],
                cwd=ROOT, text=True, capture_output=True,
            )
            self.assertEqual(validated.returncode, 0, validated.stderr)
            self.assertTrue(json.loads(validated.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
