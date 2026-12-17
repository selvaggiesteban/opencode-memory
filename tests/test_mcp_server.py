from __future__ import annotations

import importlib.util
import pathlib
import sqlite3
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("mcp_server", ROOT / "scripts" / "mcp_server.py")
mcp = importlib.util.module_from_spec(SPEC)
assert SPEC.loader
SPEC.loader.exec_module(mcp)


class MemoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        db = pathlib.Path(self.tmp.name) / "memory.db"
        con = sqlite3.connect(db)
        con.executescript((ROOT / "sql" / "01_esquema.sql").read_text(encoding="utf-8"))
        con.executescript(
            """
            INSERT INTO workspace VALUES
              ('personal','personal','Personal','isolated'),
              ('client:demo','client','Client','isolated');
            INSERT INTO session(id,workspace_id,title,source,visibility,msg_count,tokens_in,tokens_out)
            VALUES
              ('ses_p1','personal','Personal one','v2','active',1,10,2),
              ('ses_p2','personal','Personal two','v2','active',0,0,0),
              ('ses_c1','client:demo','Confidential client','v2','active',1,20,3);
            INSERT INTO message VALUES
              ('msg_p1','ses_p1',1,'user',1,'variation gallery PERSONAL-MARKER'),
              ('msg_c1','ses_c1',1,'user',1,'gallery CLIENT-SECRET-MARKER');
            INSERT INTO search_fts(session_id,workspace_id,kind,text) VALUES
              ('ses_p1','personal','message','gallery variations PERSONAL-MARKER'),
              ('ses_c1','client:demo','message','gallery CLIENT-SECRET-MARKER');
            INSERT INTO insight VALUES
              (1,'personal','pending','Personal pending','','open',1,'manual'),
              (2,'client:demo','pending','Client pending','CLIENT-SECRET-MARKER','open',1,'manual');
            INSERT INTO session_insight VALUES
              (1,'ses_p1','msg_p1',''),(2,'ses_c1','msg_c1','');
            INSERT INTO edge VALUES
              ('ses_p1','ses_p2','same_tech',2.0,'tech x'),
              ('ses_p1','ses_c1','same_tech',99.0,'malicious edge');
            """
        )
        con.commit()
        con.close()
        self.db = db
        self.memory = mcp.Memory(db)

    def tearDown(self) -> None:
        self.memory.close()
        self.tmp.cleanup()

    def test_workspace_is_mandatory(self) -> None:
        with self.assertRaises(mcp.ToolError):
            self.memory.search({"query": "gallery"})

    def test_fts_and_fallback_do_not_cross_tenant(self) -> None:
        result = self.memory.search({"workspace": "personal", "query": "gallery"})
        self.assertTrue(result["results"])
        self.assertNotIn("CLIENT-SECRET-MARKER", str(result))
        # LIKE fallback: forced by emptying the index.
        self.memory.con.execute("DELETE FROM search_fts")
        self.memory.con.commit()
        result = self.memory.search({"workspace": "personal", "query": "gallery"})
        self.assertEqual(result["results"][0]["message_id"], "msg_p1")
        self.assertNotIn("CLIENT-SECRET-MARKER", str(result))

    def test_session_and_pending_are_isolated(self) -> None:
        with self.assertRaises(mcp.ToolError):
            self.memory.session({"workspace": "personal", "session_id": "ses_c1"})
        result = self.memory.pending({"workspace": "personal"})
        self.assertEqual(len(result["pending"]), 1)
        self.assertNotIn("CLIENT-SECRET-MARKER", str(result))

    def test_malicious_cross_tenant_edge_is_not_returned(self) -> None:
        result = self.memory.related({"workspace": "personal", "session_id": "ses_p1"})
        self.assertEqual([r["related_id"] for r in result["related"]], ["ses_p2"])
        self.assertNotIn("malicious edge", str(result))

    def test_audit_hashes_query(self) -> None:
        secret_query = "text that must not be audited"
        self.memory.search({"workspace": "personal", "query": secret_query})
        row = self.memory.con.execute("SELECT * FROM mcp_audit").fetchone()
        self.assertEqual(row["workspace_id"], "personal")
        self.assertNotIn(secret_query, row["query_hash"])

    def test_protocol(self) -> None:
        server = mcp.Server(self.memory)
        init = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "ocmem")
        tools = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(len(tools["result"]["tools"]), 5)
        call = server.handle({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "memory_stats", "arguments": {"workspace": "personal"}},
        })
        self.assertEqual(call["result"]["structuredContent"]["sessions"], 2)
        self.assertIsNone(server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))


if __name__ == "__main__":
    unittest.main()
