from __future__ import annotations

import pathlib
import sqlite3
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from ocmem import semantic


class SpyProvider(semantic.HashProvider):
    def __init__(self):
        super().__init__(64)
        self.calls = []

    def embed(self, texts):
        self.calls.append(list(texts))
        return super().embed(texts)


class SemanticTest(unittest.TestCase):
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
              ('ses_p','personal','Variation gallery','v2','active'),
              ('ses_c','client:demo','Client gallery','v2','active');
            INSERT INTO message VALUES
              ('msg_p','ses_p',1,'user',1,'How I solved the variation gallery with Playwright'),
              ('msg_c','ses_c',1,'user',1,'Gallery CLIENT-SECRET-TEXT');
            INSERT INTO search_fts VALUES
              ('ses_p','personal','message','gallery variations Playwright'),
              ('ses_c','client:demo','message','gallery CLIENT-SECRET-TEXT');
            """
        )

    def tearDown(self) -> None:
        self.con.close()
        self.tmp.cleanup()

    def test_chunks_are_bounded_and_deterministic(self) -> None:
        text = " ".join(f"word{i}" for i in range(500))
        first = semantic.chunks(text, size=500, overlap=50)
        self.assertEqual(first, semantic.chunks(text, size=500, overlap=50))
        self.assertGreater(len(first), 1)
        self.assertTrue(all(len(part) <= 500 for part in first))

    def test_index_is_idempotent_and_removes_stale_chunks(self) -> None:
        provider = SpyProvider()
        count = semantic.index_session(self.con, "personal", "ses_p", provider)
        self.con.commit()
        self.assertGreaterEqual(count, 2)
        first = self.con.execute("SELECT chunk_id,vec FROM embedding ORDER BY chunk_id").fetchall()
        semantic.index_session(self.con, "personal", "ses_p", provider)
        second = self.con.execute("SELECT chunk_id,vec FROM embedding ORDER BY chunk_id").fetchall()
        self.assertEqual(first, second)
        self.con.execute("UPDATE message SET text='' WHERE id='msg_p'")
        semantic.index_session(self.con, "personal", "ses_p", provider)
        remaining = self.con.execute("SELECT COUNT(*) FROM embedding WHERE session_id='ses_p'").fetchone()[0]
        self.assertEqual(remaining, 1)  # only the title remains

    def test_search_never_crosses_tenant(self) -> None:
        provider = SpyProvider()
        semantic.index_session(self.con, "personal", "ses_p", provider)
        semantic.index_session(self.con, "client:demo", "ses_c", provider)
        result = semantic.semantic_search(self.con, "personal", "gallery variations", provider)
        self.assertTrue(result)
        self.assertNotIn("CLIENT-SECRET-TEXT", str(result))
        self.assertTrue(all(row["session_id"] == "ses_p" for row in result))

    def test_secret_is_not_sent_to_provider(self) -> None:
        provider = SpyProvider()
        self.con.execute("UPDATE message SET text='sk-abcdefghijklmnopqrstuvwxyz1234' WHERE id='msg_p'")
        calls_before = len(provider.calls)
        with self.assertRaises(ValueError):
            semantic.index_session(self.con, "personal", "ses_p", provider)
        self.assertEqual(len(provider.calls), calls_before)

    def test_hybrid_rrf_and_lexical_filter(self) -> None:
        lexical = semantic.lexical_sessions(self.con, "personal", "gallery")
        self.assertEqual(lexical, ["ses_p"])
        fused = semantic.rrf(["ses_p"], ["ses_c", "ses_p"], k=2)
        self.assertEqual(fused[0]["session_id"], "ses_p")
        self.assertEqual({row["session_id"] for row in fused}, {"ses_p", "ses_c"})
        # The real filter is applied before RRF: only IDs from the workspace enter.
        fused_filtered = semantic.rrf(lexical, ["ses_p"], k=2)
        self.assertNotIn("ses_c", {row["session_id"] for row in fused_filtered})


if __name__ == "__main__":
    unittest.main()
