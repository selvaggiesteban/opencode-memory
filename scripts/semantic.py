"""Index embeddings and run semantic/hybrid search per workspace.

Offline (deterministic, lexical)::

    python scripts/semantic.py index --workspace personal --provider hash --apply
    python scripts/semantic.py search --workspace personal --query "deploy error"
    python scripts/semantic.py hybrid --workspace personal --query "deploy error"

Real embeddings provider (any Chat Completions-compatible endpoint; requires an
explicit opt-in and an explicit endpoint/model)::

    set OCMEM_LLM_API_KEY=...
    set OCMEM_LLM_BASE_URL=https://your-endpoint.example.com/v1
    set OCMEM_LLM_MODEL=your-embedding-model
    python scripts/semantic.py index --workspace personal --provider chat-completions --allow-network --apply

Without ``--apply``, index only computes and reports the pending work.

Environment:
    OCMEM_DB             Canonical database path, used when --db is not provided.
    OCMEM_LLM_BASE_URL   Embeddings endpoint (legacy OCMEM_OPENAI_BASE_URL).
    OCMEM_LLM_API_KEY    Credential (legacy OCMEM_OPENAI_API_KEY, OCMEM_EMBEDDING_KEY).
    OCMEM_LLM_MODEL      Embedding model (legacy OCMEM_OPENAI_MODEL).
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from ocmem.semantic import (  # noqa: E402
    ChatCompletionsProvider,
    HashProvider,
    lexical_sessions,
    rrf,
    semantic_search,
    session_chunks,
    index_session,
)

DEFAULT_DB = pathlib.Path(os.environ.get("OCMEM_DB", str(ROOT / "data" / "memory.db")))


def _env(*names: str) -> str:
    for name in names:
        value = os.environ.get(name, "")
        if value:
            return value
    return ""


def provider_for(args: argparse.Namespace):
    if args.provider == "hash":
        return HashProvider(args.dim)
    if not args.allow_network:
        raise ValueError("a remote embeddings provider requires --allow-network")
    key = _env("OCMEM_LLM_API_KEY", "OCMEM_OPENAI_API_KEY", "OCMEM_EMBEDDING_KEY")
    if not key:
        raise ValueError("missing credential: set OCMEM_LLM_API_KEY")
    base_url = args.base_url or _env("OCMEM_LLM_BASE_URL", "OCMEM_OPENAI_BASE_URL")
    if not base_url:
        raise ValueError("missing endpoint: pass --base-url or set OCMEM_LLM_BASE_URL")
    model = args.model or _env("OCMEM_LLM_MODEL", "OCMEM_OPENAI_MODEL")
    if not model:
        raise ValueError("missing model: pass --model or set OCMEM_LLM_MODEL")
    return ChatCompletionsProvider(base_url, key, model)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("index", "search", "hybrid"))
    parser.add_argument("--db", type=pathlib.Path, default=DEFAULT_DB)
    parser.add_argument("--workspace", required=True)
    parser.add_argument(
        "--provider",
        choices=("hash", "openai", "chat-completions"),
        default="hash",
        help="hash is offline; openai/chat-completions mean any Chat Completions-compatible endpoint",
    )
    parser.add_argument("--dim", type=int, default=256)
    parser.add_argument("--model", default="", help="embedding model; defaults to OCMEM_LLM_MODEL")
    parser.add_argument("--base-url", default="", help="endpoint base URL; defaults to OCMEM_LLM_BASE_URL")
    parser.add_argument("--allow-network", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--query", default="")
    parser.add_argument("--only", default="")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("-k", type=int, default=10)
    args = parser.parse_args()
    if not 1 <= args.k <= 50:
        parser.error("k must be between 1 and 50")
    if not args.db.exists():
        parser.error(f"database not found: {args.db}")
    provider = provider_for(args)
    con = sqlite3.connect(str(args.db) if args.command == "index" and args.apply else f"file:{args.db.resolve().as_posix()}?mode=ro", uri=args.command != "index" or not args.apply)
    con.row_factory = sqlite3.Row
    try:
        if not con.execute("SELECT 1 FROM workspace WHERE id=?", (args.workspace,)).fetchone():
            parser.error("workspace does not exist")
        if args.command == "index":
            sql = "SELECT id,title FROM session WHERE workspace_id=?"
            params: list = [args.workspace]
            if args.only:
                sql += " AND id=?"
                params.append(args.only)
            sql += " ORDER BY time_updated"
            if args.limit:
                sql += " LIMIT ?"
                params.append(args.limit)
            sessions = list(con.execute(sql, params))
            total_chunks = 0
            indexed = 0
            for row in sessions:
                if args.apply:
                    count = index_session(con, args.workspace, row["id"], provider)
                    indexed += count
                else:
                    count = len(session_chunks(con, args.workspace, row["id"]))
                total_chunks += count
                print(f"{row['id']} chunks={count} {row['title'] or ''}", file=sys.stderr)
            if args.apply:
                con.commit()
                print(json.dumps({"ok": True, "sessions": len(sessions), "chunks": indexed, "model": provider.model}, ensure_ascii=False))
            else:
                print(json.dumps({"ok": True, "dry_run": True, "sessions": len(sessions), "chunks": total_chunks, "model": provider.model}, ensure_ascii=False))
            return 0
        if not args.query.strip():
            parser.error("search/hybrid requires --query")
        semantic = semantic_search(con, args.workspace, args.query, provider, max(args.k, 20))
        if args.command == "search":
            result = {"workspace": args.workspace, "results": semantic[:args.k]}
        else:
            lexical = lexical_sessions(con, args.workspace, args.query, max(args.k, 20))
            seen = set()
            semantic_ids = []
            for item in semantic:
                if item["session_id"] not in seen:
                    seen.add(item["session_id"])
                    semantic_ids.append(item["session_id"])
            fused = rrf(lexical, semantic_ids, args.k)
            titles = {item["session_id"]: item["session_title"] for item in semantic}
            for row in fused:
                row["session_title"] = titles.get(row["session_id"]) or con.execute(
                    "SELECT title FROM session WHERE id=? AND workspace_id=?", (row["session_id"], args.workspace)
                ).fetchone()[0]
            result = {"workspace": args.workspace, "lexical": lexical, "semantic": semantic_ids, "results": fused}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2)
