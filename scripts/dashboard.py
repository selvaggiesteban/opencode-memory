"""Generate static dashboards and documentation, isolated per workspace.

No server and no external dependencies required. Reads ``memory.db`` in
read-only mode; the live source database is never queried.

Examples::

    python scripts/dashboard.py --workspace personal
    python scripts/dashboard.py --all
    python scripts/dashboard.py --workspace client:acme --output reports/clients/acme

With ``--workspace`` it writes ``dashboard.html`` and the documentation into the
given directory. With ``--all`` it creates one subdirectory per workspace plus an
``index.html`` containing only names and counts, with no cross-tenant details.

Environment:
    OCMEM_DB  Canonical database path, used when --db is not provided.
"""
from __future__ import annotations

import argparse
import html
import os
import pathlib
import re
import sqlite3
import time
from collections import Counter
from datetime import datetime

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_DB = pathlib.Path(os.environ.get("OCMEM_DB", str(ROOT / "data" / "memory.db")))
DEFAULT_OUT = ROOT / "reports"


def esc(value: object) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def slug(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9._-]+", "-", value).strip("-.")
    return value or "workspace"


def fmt_int(value: object) -> str:
    return f"{int(value or 0):,}".replace(",", ".")


def fmt_date(ms: object) -> str:
    if not ms:
        return "—"
    return datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d")


def table_exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?", (name,)
    ).fetchone() is not None


def rows(con: sqlite3.Connection, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    return list(con.execute(sql, args))


def scalar(con: sqlite3.Connection, sql: str, args: tuple = ()) -> object:
    row = con.execute(sql, args).fetchone()
    return row[0] if row else 0


def metrics(con: sqlite3.Connection, ws: str) -> dict:
    where = "workspace_id=?"
    data = {
        "sessions": scalar(con, f"SELECT COUNT(*) FROM session WHERE {where}", (ws,)),
        "active": scalar(con, f"SELECT COUNT(*) FROM session WHERE {where} AND visibility='active'", (ws,)),
        "archived": scalar(con, f"SELECT COUNT(*) FROM session WHERE {where} AND visibility='archived'", (ws,)),
        "main": scalar(con, f"SELECT COUNT(*) FROM session WHERE {where} AND parent_id IS NULL", (ws,)),
        "subagents": scalar(con, f"SELECT COUNT(*) FROM session WHERE {where} AND parent_id IS NOT NULL", (ws,)),
        "tokens_in": scalar(con, f"SELECT COALESCE(SUM(tokens_in),0) FROM session WHERE {where}", (ws,)),
        "tokens_out": scalar(con, f"SELECT COALESCE(SUM(tokens_out),0) FROM session WHERE {where}", (ws,)),
        "cost": scalar(con, f"SELECT COALESCE(SUM(cost),0) FROM session WHERE {where}", (ws,)),
        "messages": scalar(con, f"SELECT COALESCE(SUM(msg_count),0) FROM session WHERE {where}", (ws,)),
        "parts": scalar(con, f"SELECT COALESCE(SUM(part_count),0) FROM session WHERE {where}", (ws,)),
        "first": scalar(con, f"SELECT MIN(time_created) FROM session WHERE {where}", (ws,)),
        "last": scalar(con, f"SELECT MAX(time_updated) FROM session WHERE {where}", (ws,)),
    }
    if table_exists(con, "st_counts"):
        data["todos"] = scalar(
            con,
            "SELECT COALESCE(SUM(c.todos),0) FROM st_counts c "
            "JOIN session s ON s.id=c.id WHERE s.workspace_id=?",
            (ws,),
        )
    else:
        data["todos"] = 0
    if table_exists(con, "message"):
        data["extracted_messages"] = scalar(
            con,
            "SELECT COUNT(*) FROM message m JOIN session s ON s.id=m.session_id WHERE s.workspace_id=?",
            (ws,),
        )
    else:
        data["extracted_messages"] = 0
    return data


def activity(con: sqlite3.Connection, ws: str) -> list[tuple[str, int, int]]:
    result = rows(
        con,
        """SELECT strftime('%Y-%m', time_created/1000, 'unixepoch') month,
                  COUNT(*) sessions, COALESCE(SUM(tokens_in+tokens_out),0) tokens
           FROM session WHERE workspace_id=? AND time_created IS NOT NULL
           GROUP BY month ORDER BY month""",
        (ws,),
    )
    return [(r[0], r[1], r[2]) for r in result]


def projects(con: sqlite3.Connection, ws: str) -> list[sqlite3.Row]:
    return rows(
        con,
        """SELECT COALESCE(p.name, p.canonical, s.project_id, '(sin proyecto)') label,
                  COUNT(*) sessions, COALESCE(SUM(s.msg_count),0) messages,
                  COALESCE(SUM(s.tokens_in+s.tokens_out),0) tokens,
                  MAX(s.time_updated) updated
           FROM session s LEFT JOIN project p ON p.id=s.project_id
           WHERE s.workspace_id=?
           GROUP BY s.project_id ORDER BY sessions DESC, label""",
        (ws,),
    )


def models(con: sqlite3.Connection, ws: str) -> list[sqlite3.Row]:
    return rows(
        con,
        """SELECT COALESCE(NULLIF(model,''),'(sin modelo)') model, COUNT(*) n,
                  COALESCE(SUM(tokens_in+tokens_out),0) tokens
           FROM session WHERE workspace_id=? GROUP BY model ORDER BY n DESC LIMIT 12""",
        (ws,),
    )


def entity_counts(con: sqlite3.Connection, ws: str, kind: str, limit: int = 15) -> list[sqlite3.Row]:
    if not table_exists(con, "session_entity"):
        return []
    return rows(
        con,
        """SELECT e.label, e.key, COUNT(*) n
           FROM session_entity se
           JOIN session s ON s.id=se.session_id AND s.workspace_id=?
           JOIN entity e ON e.id=se.entity_id
           WHERE se.workspace_id=? AND e.type=?
           GROUP BY e.id ORDER BY n DESC, e.key LIMIT ?""",
        (ws, ws, kind, limit),
    )


def insights(con: sqlite3.Connection, ws: str, kinds: tuple[str, ...], limit: int = 30) -> list[sqlite3.Row]:
    if not table_exists(con, "insight"):
        return []
    marks = ",".join("?" * len(kinds))
    return rows(
        con,
        f"""SELECT i.id, i.kind, i.title, i.body, i.status, i.confidence,
                   s.id session_id, s.title session_title, si.message_id
            FROM insight i
            LEFT JOIN session_insight si ON si.insight_id=i.id
            LEFT JOIN session s ON s.id=si.session_id AND s.workspace_id=i.workspace_id
            WHERE i.workspace_id=? AND i.kind IN ({marks})
            ORDER BY COALESCE(s.time_updated,0) DESC, i.id DESC LIMIT ?""",
        (ws, *kinds, limit),
    )


def recent_sessions(con: sqlite3.Connection, ws: str, limit: int = 30) -> list[sqlite3.Row]:
    return rows(
        con,
        """SELECT id, title, parent_id, visibility, time_created, time_updated,
                  msg_count, tokens_in, tokens_out, model
           FROM session WHERE workspace_id=? ORDER BY time_updated DESC LIMIT ?""",
        (ws, limit),
    )


def simple_table(headers: list[str], body: list[list[object]]) -> str:
    head = "".join(f"<th>{esc(h)}</th>" for h in headers)
    trs = []
    for row in body:
        trs.append("<tr>" + "".join(f"<td>{esc(cell)}</td>" for cell in row) + "</tr>")
    if not trs:
        trs.append(f'<tr><td colspan="{len(headers)}" class="empty">No data yet</td></tr>')
    return f'<div class="table-wrap"><table><thead><tr>{head}</tr></thead><tbody>{"".join(trs)}</tbody></table></div>'


def insight_cards(items: list[sqlite3.Row], empty: str) -> str:
    if not items:
        return f'<p class="empty">{esc(empty)}</p>'
    cards = []
    for item in items:
        evidence = ""
        if item["session_id"]:
            evidence = (
                f'<div class="evidence">Evidence: <code>{esc(item["session_id"])}</code>'
                + (f' · <code>{esc(item["message_id"])}</code>' if item["message_id"] else "")
                + f' · {esc(item["session_title"])}</div>'
            )
        cards.append(
            '<article class="insight">'
            f'<div class="tag">{esc(item["kind"])} · {esc(item["status"] or "unknown")}</div>'
            f'<h3>{esc(item["title"])}</h3><p>{esc(item["body"] or "")}</p>{evidence}</article>'
        )
    return '<div class="cards">' + "".join(cards) + "</div>"


CSS = """
:root{color-scheme:dark;--bg:#0d1117;--panel:#161b22;--line:#30363d;--text:#e6edf3;--muted:#8b949e;--accent:#58a6ff;--green:#3fb950;--orange:#d29922}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.55 system-ui,-apple-system,Segoe UI,sans-serif}main{max-width:1280px;margin:auto;padding:32px}h1{font-size:30px;margin:0 0 6px}h2{margin-top:34px;border-bottom:1px solid var(--line);padding-bottom:8px}h3{font-size:15px;margin:5px 0}.muted,.empty{color:var(--muted)}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(155px,1fr));gap:12px;margin:24px 0}.metric,.panel,.insight{background:var(--panel);border:1px solid var(--line);border-radius:10px}.metric{padding:15px}.metric strong{display:block;font-size:23px;color:var(--accent)}.metric span{color:var(--muted)}.bars{display:flex;align-items:end;gap:5px;height:160px;padding:18px 8px 4px;overflow-x:auto}.bar{min-width:36px;flex:1;text-align:center;position:relative}.bar i{display:block;background:var(--accent);border-radius:4px 4px 0 0;min-height:2px;margin:0 5px}.bar small{display:block;color:var(--muted);margin-top:6px}.bar b{font-size:11px}.table-wrap{overflow-x:auto}table{width:100%;border-collapse:collapse;background:var(--panel)}th,td{text-align:left;padding:9px 11px;border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--muted);font-weight:600}code{color:#79c0ff;word-break:break-all}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:12px}.insight{padding:14px}.insight p{white-space:pre-wrap}.tag{font-size:11px;text-transform:uppercase;color:var(--orange)}.evidence{font-size:11px;color:var(--muted);border-top:1px solid var(--line);padding-top:7px}.two{display:grid;grid-template-columns:1fr 1fr;gap:24px}@media(max-width:800px){.two{grid-template-columns:1fr}main{padding:18px}}
"""


def render_dashboard(con: sqlite3.Connection, ws: str, generated: int) -> str:
    m = metrics(con, ws)
    acts = activity(con, ws)
    max_sessions = max((a[1] for a in acts), default=1)
    bars = "".join(
        f'<div class="bar"><b>{n}</b><i style="height:{max(2, round(105*n/max_sessions))}px"></i><small>{esc(month)}</small></div>'
        for month, n, _ in acts
    ) or '<p class="empty">No dated activity</p>'
    metric_html = "".join(
        f'<div class="metric"><strong>{value}</strong><span>{label}</span></div>'
        for value, label in [
            (fmt_int(m["sessions"]), "sessions"),
            (fmt_int(m["active"]), "active"),
            (fmt_int(m["messages"]), "messages"),
            (fmt_int(m["todos"]), "TODOs"),
            (fmt_int(m["tokens_in"]), "input tokens"),
            (fmt_int(m["tokens_out"]), "output tokens"),
            (fmt_int(m["main"]), "main sessions"),
            (fmt_int(m["subagents"]), "subagents"),
        ]
    )
    project_table = simple_table(
        ["Project", "Sessions", "Messages", "Tokens", "Updated"],
        [[p[0], fmt_int(p[1]), fmt_int(p[2]), fmt_int(p[3]), fmt_date(p[4])] for p in projects(con, ws)],
    )
    model_table = simple_table(
        ["Model", "Sessions", "Tokens"], [[r[0], fmt_int(r[1]), fmt_int(r[2])] for r in models(con, ws)]
    )
    tech_table = simple_table(
        ["Technology", "Sessions"], [[r[0] or r[1], fmt_int(r[2])] for r in entity_counts(con, ws, "tech")]
    )
    error_table = simple_table(
        ["Error", "Sessions"], [[r[0] or r[1], fmt_int(r[2])] for r in entity_counts(con, ws, "error")]
    )
    session_table = simple_table(
        ["Session", "Type", "Status", "Messages", "Tokens", "Updated"],
        [
            [
                f'{r["title"] or "(untitled)"} · {r["id"]}',
                "subagent" if r["parent_id"] else "main",
                r["visibility"],
                fmt_int(r["msg_count"]),
                fmt_int((r["tokens_in"] or 0) + (r["tokens_out"] or 0)),
                fmt_date(r["time_updated"]),
            ]
            for r in recent_sessions(con, ws)
        ],
    )
    decisions = insight_cards(insights(con, ws, ("decision", "rejected_decision")), "No enriched decisions yet.")
    errors = insight_cards(insights(con, ws, ("error", "problem")), "No enriched errors yet.")
    pending = insight_cards(insights(con, ws, ("pending",)), "No enriched pending items yet.")
    reusable = insight_cards(insights(con, ws, ("reusable", "pattern", "config", "prompt")), "No enriched reusable items yet.")
    generated_at = datetime.fromtimestamp(generated / 1000).strftime("%Y-%m-%d %H:%M")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Technical memory · {esc(ws)}</title><style>{CSS}</style></head><body><main>
<h1>Technical memory · {esc(ws)}</h1>
<p class="muted">Generated {generated_at} · {fmt_date(m['first'])} → {fmt_date(m['last'])} · static file isolated per tenant</p>
<div class="grid">{metric_html}</div>
<h2>Monthly activity</h2><div class="panel bars">{bars}</div>
<h2>Projects</h2>{project_table}
<div class="two"><section><h2>Models</h2>{model_table}</section><section><h2>Technologies</h2>{tech_table}</section></div>
<h2>Decisions</h2>{decisions}
<h2>Known errors</h2>{error_table}{errors}
<h2>Pending</h2>{pending}
<h2>Reusable</h2>{reusable}
<h2>Recent sessions</h2>{session_table}
<p class="muted">Extracted messages: {fmt_int(m['extracted_messages'])} · Recorded parts: {fmt_int(m['parts'])} · Stored cost: {float(m['cost']):.2f} USD (the original source has zeroed costs).</p>
</main></body></html>"""


def markdown_insights(items: list[sqlite3.Row], empty: str) -> list[str]:
    if not items:
        return [f"_No data: {empty}_", ""]
    out = []
    seen = set()
    for item in items:
        key = (item["id"], item["session_id"])
        if key in seen:
            continue
        seen.add(key)
        out.append(f"### {item['title']}")
        out.append("")
        out.append(f"- Type/status: `{item['kind']}` / `{item['status'] or 'unknown'}`")
        if item["session_id"]:
            evidence = f"`{item['session_id']}`"
            if item["message_id"]:
                evidence += f" · `{item['message_id']}`"
            out.append(f"- Evidence: {evidence} — {item['session_title'] or ''}")
        if item["body"]:
            out.extend(["", str(item["body"])])
        out.append("")
    return out


def write_markdown_reports(con: sqlite3.Connection, ws: str, out: pathlib.Path) -> None:
    groups = [
        ("decisions.md", "Decisions", ("decision", "rejected_decision")),
        ("known-errors.md", "Known errors", ("error", "problem")),
        ("reusable.md", "Reusable code and procedures", ("reusable", "pattern", "config", "prompt")),
    ]
    for filename, title, kinds in groups:
        lines = [f"# {title} — {ws}", "", "> Document generated from memory.db; every claim keeps its evidence.", ""]
        lines += markdown_insights(insights(con, ws, kinds, limit=1000), "the enrichment phase has not produced any records yet")
        (out / filename).write_text("\n".join(lines), encoding="utf-8")

    docs = out / "proyectos"
    docs.mkdir(exist_ok=True)
    project_rows = rows(con, "SELECT DISTINCT project_id FROM session WHERE workspace_id=?", (ws,))
    for project in project_rows:
        pid = project[0] or "no-project"
        sessions = rows(
            con,
            """SELECT id,title,time_created,time_updated,visibility,parent_id,msg_count
               FROM session WHERE workspace_id=? AND COALESCE(project_id,'no-project')=?
               ORDER BY time_created""",
            (ws, pid),
        )
        lines = [f"# Project {pid} — {ws}", "", "## Timeline", ""]
        for session in sessions:
            kind = "subagent" if session["parent_id"] else "main"
            lines.append(
                f"- {fmt_date(session['time_created'])} — **{session['title'] or '(untitled)'}** "
                f"(`{session['id']}`, {kind}, {session['visibility']}, {session['msg_count'] or 0} messages)"
            )
        for title, kinds in [("Decisions", ("decision", "rejected_decision")), ("Procedures and configuration", ("reusable", "config", "pattern"))]:
            lines.extend(["", f"## {title}", ""])
            items = rows(
                con,
                f"""SELECT i.id,i.kind,i.title,i.body,i.status,i.confidence,
                           s.id session_id,s.title session_title,si.message_id
                    FROM insight i JOIN session_insight si ON si.insight_id=i.id
                    JOIN session s ON s.id=si.session_id AND s.workspace_id=i.workspace_id
                    WHERE i.workspace_id=? AND COALESCE(s.project_id,'no-project')=?
                      AND i.kind IN ({','.join('?'*len(kinds))}) ORDER BY i.id""",
                (ws, pid, *kinds),
            )
            lines += markdown_insights(items, "no records in this project")
        (docs / f"{slug(pid)}.md").write_text("\n".join(lines), encoding="utf-8")


def generate(con: sqlite3.Connection, ws: str, out: pathlib.Path, generated: int) -> None:
    if not con.execute("SELECT 1 FROM workspace WHERE id=?", (ws,)).fetchone():
        raise ValueError(f"workspace does not exist: {ws}")
    out.mkdir(parents=True, exist_ok=True)
    (out / "dashboard.html").write_text(render_dashboard(con, ws, generated), encoding="utf-8")
    write_markdown_reports(con, ws, out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=pathlib.Path, default=DEFAULT_DB)
    parser.add_argument("--output", type=pathlib.Path, default=DEFAULT_OUT)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--workspace", default="personal", help="tenant to export (default: personal)")
    group.add_argument("--all", action="store_true", help="one separate directory per workspace")
    args = parser.parse_args()
    if not args.db.exists():
        parser.error(f"database not found: {args.db}")
    con = sqlite3.connect(f"file:{args.db.resolve().as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    generated = int(time.time() * 1000)
    try:
        if args.all:
            base = args.output / "workspaces"
            workspaces = [r[0] for r in con.execute("SELECT id FROM workspace ORDER BY kind,id")]
            for ws in workspaces:
                generate(con, ws, base / slug(ws), generated)
            links = []
            for ws in workspaces:
                count = scalar(con, "SELECT COUNT(*) FROM session WHERE workspace_id=?", (ws,))
                links.append(f'<li><a href="{slug(ws)}/dashboard.html">{esc(ws)}</a> — {count} sessions</li>')
            index = (
                "<!doctype html><html lang='en'><meta charset='utf-8'><title>Technical memory</title>"
                f"<body><h1>Workspaces</h1><ul>{''.join(links)}</ul>"
                "<p>Each link opens a file generated exclusively with data from that tenant.</p></body></html>"
            )
            (args.output / "index.html").write_text(index, encoding="utf-8")
            print(f"OK: {len(workspaces)} dashboards in {base}")
        else:
            generate(con, args.workspace, args.output, generated)
            print(f"OK: {args.output / 'dashboard.html'}")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
