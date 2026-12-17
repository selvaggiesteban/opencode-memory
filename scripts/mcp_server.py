"""Read-only MCP server (stdio) for the technical memory.

Every tool requires ``workspace`` and filters by that tenant in SQL. Each call is
audited in ``mcp_audit`` with a hash of the query, never with its text. The
database is only modified in that audit table.

Run::

    python scripts/mcp_server.py --db data/memory.db

Generic MCP client configuration (stdio JSON-RPC)::

    {
      "mcpServers": {
        "ocmem": {
          "command": "python",
          "args": ["C:/path/to/repo/scripts/mcp_server.py", "--db", "C:/path/to/repo/data/memory.db"]
        }
      }
    }

The process speaks JSON-RPC 2.0 over stdio, one message per line. Logs go to
stderr so they never contaminate the protocol.

Environment:
    OCMEM_DB  Canonical database path, used when --db is not provided.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import sqlite3
import sys
import time
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_DB = pathlib.Path(os.environ.get("OCMEM_DB", str(ROOT / "data" / "memory.db")))
MAX_LIMIT = 50
PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "memory_search",
        "description": "Search the memory of ONE workspace and return session_id/message_id citations.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string"},
                "query": {"type": "string", "minLength": 1},
                "kind": {"type": "string", "enum": ["message", "part", "session", "insight"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT},
            },
            "required": ["workspace", "query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_session",
        "description": "Return metadata, insights and optionally messages for one session in the workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string"},
                "session_id": {"type": "string"},
                "include_messages": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT},
            },
            "required": ["workspace", "session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_related",
        "description": "Explain how one session relates to others in the SAME workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string"},
                "session_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT},
            },
            "required": ["workspace", "session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_pending",
        "description": "List pending items with evidence inside one workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string"},
                "project_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT},
            },
            "required": ["workspace"],
            "additionalProperties": False,
        },
    },
    {
        "name": "memory_stats",
        "description": "Aggregated metrics for a single workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": {"type": "string"}},
            "required": ["workspace"],
            "additionalProperties": False,
        },
    },
]


class ToolError(ValueError):
    pass


class Memory:
    def __init__(self, db: pathlib.Path):
        self.con = sqlite3.connect(str(db))
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA foreign_keys=ON")
        self.con.execute("PRAGMA busy_timeout=5000")

    def close(self) -> None:
        self.con.close()

    def workspace(self, value: Any) -> str:
        if not isinstance(value, str) or not value:
            raise ToolError("workspace is required")
        if not self.con.execute("SELECT 1 FROM workspace WHERE id=?", (value,)).fetchone():
            raise ToolError(f"workspace does not exist: {value}")
        return value

    @staticmethod
    def limit(value: Any) -> int:
        if value is None:
            return 10
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_LIMIT:
            raise ToolError(f"limit must be an integer between 1 and {MAX_LIMIT}")
        return value

    def owns_session(self, ws: str, session_id: Any) -> str:
        if not isinstance(session_id, str) or not session_id:
            raise ToolError("session_id is required")
        if not self.con.execute(
            "SELECT 1 FROM session WHERE id=? AND workspace_id=?", (session_id, ws)
        ).fetchone():
            # Deliberately indistinguishable answer: it does not reveal whether
            # the session exists in another tenant.
            raise ToolError("session not found in this workspace")
        return session_id

    @staticmethod
    def digest(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]

    def audit(self, tool: str, ws: str, query: str, count: int) -> None:
        self.con.execute(
            "INSERT INTO mcp_audit(ts,tool,workspace_id,query_hash,rows) VALUES (?,?,?,?,?)",
            (int(time.time() * 1000), tool, ws, self.digest(query), count),
        )
        self.con.commit()

    @staticmethod
    def excerpt(text: str | None, query: str, width: int = 420) -> str:
        text = text or ""
        pos = text.casefold().find(query.casefold())
        if pos < 0:
            return text[:width]
        start = max(0, pos - width // 3)
        end = min(len(text), start + width)
        return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")

    def search(self, args: dict) -> dict:
        ws = self.workspace(args.get("workspace"))
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ToolError("query is required")
        query = query.strip()[:1000]
        limit = self.limit(args.get("limit"))
        kind = args.get("kind")
        results = []
        # FTS is the primary path. The LIKE fallback lets an agent work before
        # the first indexing run, without ever relaxing the workspace filter.
        try:
            sql = (
                "SELECT f.session_id,f.kind,snippet(search_fts,3,'','','…',20) excerpt "
                "FROM search_fts f WHERE search_fts MATCH ? AND f.workspace_id=?"
            )
            params: list[Any] = ['"' + query.replace('"', '""') + '"', ws]
            if kind:
                sql += " AND f.kind=?"
                params.append(kind)
            sql += " ORDER BY rank LIMIT ?"
            params.append(limit)
            for row in self.con.execute(sql, params):
                title = self.con.execute(
                    "SELECT title FROM session WHERE id=? AND workspace_id=?", (row["session_id"], ws)
                ).fetchone()
                if title:  # defense in depth against a badly populated index
                    results.append({
                        "session_id": row["session_id"], "session_title": title[0],
                        "kind": row["kind"], "excerpt": row["excerpt"], "source": "fts",
                    })
        except sqlite3.Error:
            results = []
        if not results and kind in (None, "message"):
            like = "%" + query.replace("%", "\\%").replace("_", "\\_") + "%"
            for row in self.con.execute(
                """SELECT m.id message_id,m.session_id,m.role,m.text,s.title
                   FROM message m JOIN session s ON s.id=m.session_id
                   WHERE s.workspace_id=? AND m.text LIKE ? ESCAPE '\\'
                   ORDER BY m.time_created DESC LIMIT ?""",
                (ws, like, limit),
            ):
                results.append({
                    "session_id": row["session_id"], "session_title": row["title"],
                    "message_id": row["message_id"], "kind": "message", "role": row["role"],
                    "excerpt": self.excerpt(row["text"], query), "source": "like",
                })
        self.audit("memory_search", ws, query + "\0" + str(kind), len(results))
        return {"workspace": ws, "query": query, "results": results}

    def session(self, args: dict) -> dict:
        ws = self.workspace(args.get("workspace"))
        sid = self.owns_session(ws, args.get("session_id"))
        limit = self.limit(args.get("limit"))
        row = self.con.execute("SELECT * FROM session WHERE id=? AND workspace_id=?", (sid, ws)).fetchone()
        data = dict(row)
        data.pop("content_hash", None)
        result = {"workspace": ws, "session": data}
        result["insights"] = [dict(r) for r in self.con.execute(
            """SELECT i.id,i.kind,i.title,i.body,i.status,i.confidence,i.origin,
                      si.message_id,si.quote
               FROM insight i JOIN session_insight si ON si.insight_id=i.id
               JOIN session s ON s.id=si.session_id AND s.workspace_id=i.workspace_id
               WHERE si.session_id=? AND i.workspace_id=? ORDER BY i.id LIMIT ?""",
            (sid, ws, limit),
        )]
        if args.get("include_messages") is True:
            result["messages"] = [dict(r) for r in self.con.execute(
                """SELECT m.id,m.seq,m.role,m.time_created,m.text
                   FROM message m JOIN session s ON s.id=m.session_id
                   WHERE m.session_id=? AND s.workspace_id=? ORDER BY m.seq LIMIT ?""",
                (sid, ws, limit),
            )]
        count = 1 + len(result["insights"]) + len(result.get("messages", []))
        self.audit("memory_session", ws, sid, count)
        return result

    def related(self, args: dict) -> dict:
        ws = self.workspace(args.get("workspace"))
        sid = self.owns_session(ws, args.get("session_id"))
        limit = self.limit(args.get("limit"))
        result = []
        for row in self.con.execute(
            """SELECT e.src_session,e.dst_session,e.kind,e.weight,e.evidence,
                      s.id related_id,s.title related_title,s.project_id
               FROM edge e
               JOIN session src ON src.id=e.src_session AND src.workspace_id=?
               JOIN session s ON s.id=e.dst_session AND s.workspace_id=?
               WHERE e.src_session=?
               UNION ALL
               SELECT e.src_session,e.dst_session,e.kind,e.weight,e.evidence,
                      src.id,src.title,src.project_id
               FROM edge e
               JOIN session src ON src.id=e.src_session AND src.workspace_id=?
               JOIN session dst ON dst.id=e.dst_session AND dst.workspace_id=?
               WHERE e.dst_session=?
               ORDER BY weight DESC LIMIT ?""",
            (ws, ws, sid, ws, ws, sid, limit),
        ):
            result.append(dict(row))
        self.audit("memory_related", ws, sid, len(result))
        return {"workspace": ws, "session_id": sid, "related": result}

    def pending(self, args: dict) -> dict:
        ws = self.workspace(args.get("workspace"))
        limit = self.limit(args.get("limit"))
        project_id = args.get("project_id")
        params: list[Any] = [ws]
        project_filter = ""
        if project_id is not None:
            if not isinstance(project_id, str):
                raise ToolError("project_id must be a string")
            project_filter = " AND s.project_id=?"
            params.append(project_id)
        params.append(limit)
        items = [dict(r) for r in self.con.execute(
            f"""SELECT i.id,i.title,i.body,i.status,i.confidence,
                       s.id session_id,s.title session_title,s.project_id,si.message_id
                FROM insight i
                LEFT JOIN session_insight si ON si.insight_id=i.id
                LEFT JOIN session s ON s.id=si.session_id AND s.workspace_id=i.workspace_id
                WHERE i.workspace_id=? AND i.kind='pending' {project_filter}
                ORDER BY CASE i.status WHEN 'open' THEN 0 ELSE 1 END,i.id DESC LIMIT ?""",
            params,
        )]
        self.audit("memory_pending", ws, str(project_id or ""), len(items))
        return {"workspace": ws, "pending": items}

    def stats(self, args: dict) -> dict:
        ws = self.workspace(args.get("workspace"))
        row = self.con.execute(
            """SELECT COUNT(*) sessions,
                      SUM(CASE WHEN visibility='active' THEN 1 ELSE 0 END) active,
                      COALESCE(SUM(msg_count),0) messages,
                      COALESCE(SUM(tokens_in),0) tokens_in,
                      COALESCE(SUM(tokens_out),0) tokens_out
               FROM session WHERE workspace_id=?""",
            (ws,),
        ).fetchone()
        result = dict(row)
        result["insights"] = self.con.execute(
            "SELECT COUNT(*) FROM insight WHERE workspace_id=?", (ws,)
        ).fetchone()[0]
        self.audit("memory_stats", ws, "", 1)
        return {"workspace": ws, **result}

    def call(self, name: str, args: dict) -> dict:
        if not isinstance(args, dict):
            raise ToolError("arguments must be an object")
        handlers = {
            "memory_search": self.search,
            "memory_session": self.session,
            "memory_related": self.related,
            "memory_pending": self.pending,
            "memory_stats": self.stats,
        }
        if name not in handlers:
            raise ToolError(f"unknown tool: {name}")
        return handlers[name](args)


class Server:
    def __init__(self, memory: Memory):
        self.memory = memory

    def handle(self, request: dict) -> dict | None:
        method = request.get("method")
        request_id = request.get("id")
        if method and method.startswith("notifications/"):
            return None
        if request_id is None:
            return None
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "ocmem", "version": "0.1.0"},
                    "instructions": "Toda herramienta exige workspace. Cita session_id/message_id; nunca mezcles tenants.",
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                params = request.get("params") or {}
                try:
                    value = self.memory.call(params.get("name"), params.get("arguments") or {})
                    result = {
                        "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
                        "structuredContent": value,
                        "isError": False,
                    }
                except (ToolError, sqlite3.Error) as exc:
                    result = {
                        "content": [{"type": "text", "text": str(exc)}],
                        "isError": True,
                    }
            else:
                return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found"}}
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except Exception as exc:  # the MCP process must not die on a single request
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": str(exc)}}

    def run(self) -> None:
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                request = json.loads(line)
                response = self.handle(request)
                if response is not None:
                    sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
                    sys.stdout.flush()
            except Exception as exc:
                print(f"request descartada: {exc}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=pathlib.Path, default=DEFAULT_DB)
    args = parser.parse_args()
    if not args.db.exists():
        parser.error(f"database not found: {args.db}")
    memory = Memory(args.db)
    try:
        Server(memory).run()
    finally:
        memory.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
