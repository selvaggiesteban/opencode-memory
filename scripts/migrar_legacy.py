"""Migrate legacy (V1) sessions that are missing from `session_v2`.

Strategy
--------
No rows are inserted by hand: the official endpoint
`POST /api/experimental/session/import` is used, which expects the same format
as `GET /api/experimental/session/{id}/export` (projected transcript). This way
the service applies its own projections and validations.

For each legacy-only session:
  1. `info`     <- row from `session` (id, projectID, parentID, title, model, tokens, time)
  2. `messages` <- rows from `message` + `part`, converted to the V2 format:
       - user      -> {id, time, text, type:"user"}   (text = `text` parts)
       - assistant -> {id, time, type, agent, model, content:[text|reasoning|tool]}
     `step-start`, `step-finish`, `patch`, `file` and `compaction` are discarded
     (V2 does not store them as parts).

Usage
-----
    python scripts/migrar_legacy.py                 # dry-run: validate and show plan
    python scripts/migrar_legacy.py --limit 1 --apply
    python scripts/migrar_legacy.py --apply
    python scripts/migrar_legacy.py --only ses_example --apply --dump

Outputs
-------
    data/migration/manifest.json       result per session
    data/migration/ids-migrados.json   imported ids (for rollback)
    data/migration/payloads/           only with --dump

Environment
-----------
    OCMEM_SOURCE_DB        Source database path (default: the agent's platform location).
    OCMEM_SOURCE_SERVICE   Optional local service descriptor (JSON with url/password).
    OCMEM_SOURCE_URL       Optional service base URL, defaults to http://127.0.0.1:28894.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import pathlib
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB = pathlib.Path(
    os.environ.get(
        "OCMEM_SOURCE_DB",
        str(pathlib.Path.home() / ".local" / "share" / "opencode" / "opencode.db"),
    )
)
SERVICE = pathlib.Path(
    os.environ.get(
        "OCMEM_SOURCE_SERVICE",
        str(pathlib.Path.home() / ".local" / "state" / "opencode" / "service.json"),
    )
)
OUT = ROOT / "data" / "migration"
DEFAULT_SERVER = os.environ.get("OCMEM_SOURCE_URL", "http://127.0.0.1:28894")


def service_auth() -> tuple[str, dict]:
    """Service base URL and Basic header built from the local service descriptor.

    The credential is read from the local service file and is never logged.
    """
    if SERVICE.exists():
        data = json.loads(SERVICE.read_text(encoding="utf-8"))
        token = base64.b64encode(f"opencode:{data['password']}".encode()).decode()
        return data.get("url", DEFAULT_SERVER), {"Authorization": f"Basic {token}"}
    return DEFAULT_SERVER, {}

SKIP_PART_TYPES = {"step-start", "step-finish", "patch", "file", "compaction", "snapshot"}


def parse_json(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def model_ref(raw) -> dict | None:
    data = parse_json(raw) if isinstance(raw, str) else (raw or {})
    mid = data.get("id") or data.get("modelID")
    prov = data.get("providerID")
    if not mid or not prov:
        return None
    ref = {"id": mid, "providerID": prov}
    if data.get("variant"):
        ref["variant"] = data["variant"]
    return ref


def tokens_info(raw) -> dict:
    data = parse_json(raw) if isinstance(raw, str) else (raw or {})
    cache = data.get("cache") or {}
    return {
        "input": int(data.get("input") or 0),
        "output": int(data.get("output") or 0),
        "reasoning": int(data.get("reasoning") or 0),
        "cache": {
            "read": int(cache.get("read") or 0),
            "write": int(cache.get("write") or 0),
        },
    }


def structured_error(raw) -> dict | None:
    if not raw:
        return None
    data = parse_json(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict):
        return {"type": "unknown", "message": str(raw)}
    msg = data.get("message") or data.get("name") or "error"
    return {"type": str(data.get("name") or data.get("type") or "unknown"), "message": str(msg)}


def tool_part(part_id: str, created: int, data: dict) -> dict:
    state = data.get("state") or {}
    status = state.get("status")
    tool_input = state.get("input") or {}
    metadata = state.get("metadata") or {}
    output = state.get("output")

    if isinstance(output, str):
        content = [{"type": "text", "text": output}]
    elif output is None:
        content = [{"type": "text", "text": ""}]
    else:
        content = [{"type": "text", "text": json.dumps(output, ensure_ascii=False)}]

    if status == "completed":
        st = {"status": "completed", "input": tool_input, "content": content}
        if metadata:
            st["metadata"] = metadata
    elif status == "error":
        st = {
            "status": "error",
            "input": tool_input,
            "error": {"type": "unknown", "message": output if isinstance(output, str) else "error"},
            "content": content,
        }
        if metadata:
            st["metadata"] = metadata
    else:  # running / pending
        st = {"status": "running", "input": tool_input, "metadata": metadata}

    return {
        "type": "tool",
        "id": data.get("callID") or part_id,
        "name": data.get("tool") or data.get("name") or "tool",
        "executed": status in ("completed", "error"),
        "state": st,
        "time": {"created": created},
    }


def build_payload(session: dict, messages: list[dict], parts_by_msg: dict[str, list[dict]]) -> dict:
    info = {
        "id": session["id"],
        "projectID": session["project_id"],
        "cost": float(session["cost"] or 0),
        "tokens": {
            "input": int(session["tokens_input"] or 0),
            "output": int(session["tokens_output"] or 0),
            "reasoning": int(session["tokens_reasoning"] or 0),
            "cache": {
                "read": int(session["tokens_cache_read"] or 0),
                "write": int(session["tokens_cache_write"] or 0),
            },
        },
        "time": {"created": session["time_created"], "updated": session["time_updated"]},
        "title": session["title"] or "(untitled)",
        "location": {"directory": session["directory"]},
    }
    if session["parent_id"]:
        info["parentID"] = session["parent_id"]
    if session["agent"]:
        info["agent"] = session["agent"]
    ref = model_ref(session["model"])
    if ref:
        info["model"] = ref
    if session["time_archived"]:
        info["time"]["archived"] = session["time_archived"]

    out_messages: list[dict] = []
    for msg in messages:
        data = parse_json(msg["data"])
        role = data.get("role")
        parts = parts_by_msg.get(msg["id"], [])

        if role == "user":
            texts = []
            for p in parts:
                pd = parse_json(p["data"])
                if pd.get("type") == "text" and pd.get("text"):
                    texts.append(pd["text"])
            out_messages.append({
                "id": msg["id"],
                "time": {"created": msg["time_created"]},
                "text": "\n\n".join(texts),
                "type": "user",
            })
            continue

        if role == "assistant":
            content = []
            for p in parts:
                pd = parse_json(p["data"])
                ptype = pd.get("type")
                if ptype == "text" and pd.get("text"):
                    content.append({"type": "text", "text": pd["text"]})
                elif ptype == "reasoning" and pd.get("text"):
                    content.append({"type": "reasoning", "text": pd["text"]})
                elif ptype == "tool":
                    content.append(tool_part(p["id"], p["time_created"], pd))
                elif ptype not in SKIP_PART_TYPES and ptype:
                    # unknown type: kept as text so no information is lost
                    content.append({"type": "text", "text": f"[{ptype}]"})

            time_info = {"created": msg["time_created"]}
            if data.get("time", {}).get("completed"):
                time_info["completed"] = data["time"]["completed"]

            msg_out = {
                "id": msg["id"],
                "time": time_info,
                "type": "assistant",
                "agent": data.get("agent") or session["agent"] or "build",
                "model": model_ref(data.get("model"))
                or model_ref({"id": data.get("modelID"), "providerID": data.get("providerID")})
                or model_ref(session["model"])
                or {"id": "unknown", "providerID": "unknown"},
                "content": content,
            }
            if data.get("finish"):
                msg_out["finish"] = data["finish"]
            if data.get("rawFinish"):
                msg_out["rawFinish"] = data["rawFinish"]
            if data.get("cost") is not None:
                msg_out["cost"] = float(data["cost"])
            if data.get("tokens"):
                msg_out["tokens"] = tokens_info(data["tokens"])
            err = structured_error(data.get("error"))
            if err:
                msg_out["error"] = err
            out_messages.append(msg_out)
            continue

        if role == "system":
            texts = [parse_json(p["data"]).get("text", "") for p in parts]
            out_messages.append({
                "id": msg["id"],
                "time": {"created": msg["time_created"]},
                "type": "system",
                "text": "\n\n".join(t for t in texts if t),
            })

    return {"info": info, "messages": out_messages, "location": {"directory": session["directory"]}}


def load_legacy(con: sqlite3.Connection) -> list[dict]:
    con.row_factory = sqlite3.Row
    sessions = [dict(r) for r in con.execute(
        """
        SELECT l.* FROM session l
        WHERE NOT EXISTS (SELECT 1 FROM session_v2 v WHERE v.id = l.id)
        ORDER BY l.time_created
        """
    )]
    by_id = {s["id"]: s for s in sessions}
    messages: dict[str, list[dict]] = defaultdict(list)
    parts: dict[str, list[dict]] = defaultdict(list)

    for sid in by_id:
        messages[sid] = [dict(r) for r in con.execute(
            "SELECT id, time_created, data FROM message WHERE session_id=? ORDER BY time_created, id", (sid,)
        )]
        parts[sid] = [dict(r) for r in con.execute(
            "SELECT id, message_id, time_created, data FROM part WHERE session_id=? ORDER BY time_created, id", (sid,)
        )]

    parts_by_msg: dict[str, list[dict]] = defaultdict(list)
    for sid, rows in parts.items():
        for r in rows:
            parts_by_msg[r["message_id"]].append(r)

    return sessions, messages, parts_by_msg


def topo_order(sessions: list[dict]) -> list[dict]:
    ids = {s["id"] for s in sessions}
    by_id = {s["id"]: s for s in sessions}
    ordered: list[dict] = []
    visiting: set[str] = set()
    done: set[str] = set()

    def visit(sid: str) -> None:
        if sid in done or sid not in ids:
            return
        if sid in visiting:
            return  # cycle detected: stop here
        visiting.add(sid)
        parent = by_id[sid]["parent_id"]
        if parent and parent in ids:
            visit(parent)
        visiting.discard(sid)
        done.add(sid)
        ordered.append(by_id[sid])

    for s in sorted(sessions, key=lambda x: x["time_created"]):
        visit(s["id"])
    return ordered


def post(payload: dict, timeout: int = 300) -> tuple[int, str]:
    server, headers = service_auth()
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{server}/api/experimental/session/import", data=body, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8", **headers},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(500).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(1000).decode("utf-8", "replace")
    except Exception as exc:  # network, timeout, etc.
        return 0, f"{type(exc).__name__}: {exc}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="importar de verdad (sin esto es dry-run)")
    ap.add_argument("--limit", type=int, default=0, help="maximum number of sessions to process")
    ap.add_argument("--only", default="", help="id of a single session")
    ap.add_argument("--dump", action="store_true", help="guardar cada payload en data/migration/payloads/")
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    con.execute("PRAGMA query_only = ON")
    sessions, messages, parts_by_msg = load_legacy(con)
    con.close()

    if args.only:
        sessions = [s for s in sessions if s["id"] == args.only]
    sessions = topo_order(sessions)
    if args.limit:
        sessions = sessions[: args.limit]

    print(f"legacy-only sessions to migrate: {len(sessions)} | mode: {'APPLY' if args.apply else 'DRY-RUN'}")
    manifest = []
    migrated = []

    for i, s in enumerate(sessions, 1):
        payload = build_payload(s, messages[s["id"]], parts_by_msg)
        n_msgs = len(payload["messages"])
        n_tools = sum(1 for m in payload["messages"] for c in m.get("content", []) if c.get("type") == "tool")
        size = len(json.dumps(payload, ensure_ascii=False))

        if args.dump:
            (OUT / "payloads").mkdir(exist_ok=True)
            (OUT / "payloads" / f"{s['id']}.json").write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )

        status, detail = "dry-run", ""
        if args.apply:
            status_code, body = post(payload)
            if status_code == 200:
                status, detail = "imported", body[:200]
                migrated.append(s["id"])
            elif status_code == 409:
                status, detail = "exists", body[:200]
            else:
                status, detail = f"error {status_code}", body[:300]

        print(f"[{i:3}/{len(sessions)}] {status:12} msgs={n_msgs:4} tools={n_tools:4} {size/1e6:6.1f}MB  {s['title'][:55]}")
        if detail and status not in ("imported", "exists", "dry-run"):
            print(f"        -> {detail}")

        manifest.append({
            "id": s["id"], "title": s["title"], "project_id": s["project_id"],
            "messages": n_msgs, "tools": n_tools, "bytes": size,
            "archived": bool(s["time_archived"]), "status": status, "detail": detail,
        })

        if args.apply:
            (OUT / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
            prev_path = OUT / "ids-migrados.json"
            prev = json.loads(prev_path.read_text(encoding="utf-8")) if prev_path.exists() else []
            all_ids = list(dict.fromkeys(prev + migrated))
            prev_path.write_text(json.dumps(all_ids, ensure_ascii=False, indent=1), encoding="utf-8")

    if not args.apply:
        (OUT / "manifest-dryrun.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        print("\nDRY-RUN: nothing was imported. Review data/migration/manifest-dryrun.json")
        return 0

    ok = sum(1 for m in manifest if m["status"] in ("imported", "exists"))
    errors = [m for m in manifest if m["status"] not in ("imported", "exists")]
    print(f"\nresult: {ok} OK / {len(manifest)} | errors: {len(errors)}")
    for m in errors[:10]:
        print(f"  - {m['id']} {m['title'][:50]}: {m['status']} {m['detail'][:120]}")
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
