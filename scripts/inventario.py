"""Phase 1 — Full inventory of coding-agent sessions.

What it does
------------
1. Creates (or reuses) a **snapshot** of the source database in
   `data/opencode-YYYYMMDD.db`. The live database is never written: it is opened
   with `mode=ro` and copied through SQLite's backup API.
2. Builds `data/memory.db` by applying `sql/01_esquema.sql` and
   `sql/02_vistas_inventario.sql`.
3. Classifies every session into a **workspace** (`personal` | `client:<slug>`):
   - scans message text for domains declared in `config/workspaces.json`;
   - requires `min_domain_mentions` mentions;
   - if two or more clients conflict, the session stays in the project workspace
     and is flagged as `revision`.
4. Loads projects, sessions and client domains into `memory.db`.
5. Exports `reports/inventario.csv` and `reports/inventario.md` (local only).

Usage
-----
    python scripts/inventario.py                # new snapshot + everything
    python scripts/inventario.py --no-snapshot  # reuse the latest snapshot
    python scripts/inventario.py --rebuild      # recreate memory.db from scratch
    python scripts/inventario.py --live         # read the live DB (read-only, no snapshot)

Environment
-----------
    OCMEM_SOURCE_DB  Source database path. Defaults to the platform location of
                     your coding agent's database.
    OCMEM_DB         Canonical database path, defaults to `data/memory.db`.

Exit code is 0 when every validation passes.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import pathlib
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
REPORTS = ROOT / "reports"
CONFIG = ROOT / "config" / "workspaces.json"
LIVE_DB = pathlib.Path(
    os.environ.get(
        "OCMEM_SOURCE_DB",
        str(pathlib.Path.home() / ".local" / "share" / "opencode" / "opencode.db"),
    )
)

DOMAIN_RE = re.compile(
    r"\b(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"(?:com\.ar|com|net|org|dev|io|app|ar|ai|co|xyz|online|site|store|cloud|workers\.dev|pages\.dev)\b",
    re.IGNORECASE,
)
NOISE = {
    "github.com", "gitlab.com", "npmjs.com", "nodejs.org", "python.org",
    "microsoft.com", "stackoverflow.com", "google.com", "youtube.com",
    "cloudflare.com", "developers.cloudflare.com", "openai.com", "anthropic.com",
    "localhost", "example.com", "schema.org", "w3.org", "json-schema.org",
    "sqlite.org", "mozilla.org", "wikipedia.org", "x.com", "twitter.com",
}


# --------------------------------------------------------------------------- utils
def log(msg: str) -> None:
    print(msg, flush=True)


def ensure_dirs() -> None:
    DATA.mkdir(exist_ok=True)
    REPORTS.mkdir(exist_ok=True)


def load_config() -> dict:
    # Fresh clones only ship the documented example tenant configuration.
    source = CONFIG if CONFIG.exists() else CONFIG.with_name("workspaces.example.json")
    return json.loads(source.read_text(encoding="utf-8"))


# ------------------------------------------------------------------------- snapshot
def make_snapshot(force: bool = False) -> pathlib.Path:
    """Consistent copy of the live DB (WAL included) through SQLite's backup API."""
    stamp = time.strftime("%Y%m%d")
    dest = DATA / f"opencode-{stamp}.db"
    if dest.exists() and not force:
        log(f"snapshot ya existe: {dest.name}")
        return dest
    if dest.exists():
        for path in (dest, pathlib.Path(str(dest) + "-wal"), pathlib.Path(str(dest) + "-shm")):
            path.unlink(missing_ok=True)
        log(f"snapshot regenerado: {dest.name}")
    if not LIVE_DB.exists():
        raise SystemExit(f"source database not found: {LIVE_DB} (set OCMEM_SOURCE_DB)")

    log(f"creando snapshot de {LIVE_DB} -> {dest.name}")
    src = sqlite3.connect(f"file:{LIVE_DB.as_posix()}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst, pages=2000)
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
    finally:
        src.close()
    log(f"snapshot OK ({dest.stat().st_size / 1e6:.0f} MB)")
    return dest


def latest_snapshot() -> pathlib.Path | None:
    snaps = sorted(DATA.glob("opencode-*.db"))
    return snaps[-1] if snaps else None


# ---------------------------------------------------------------------- memory.db
def build_memory_db(source: pathlib.Path, rebuild: bool) -> sqlite3.Connection:
    db_path = DATA / "memory.db"
    if rebuild:
        db_path.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            pathlib.Path(str(db_path) + suffix).unlink(missing_ok=True)

    con = sqlite3.connect(db_path)
    con.executescript((ROOT / "sql" / "01_esquema.sql").read_text(encoding="utf-8"))

    # minimal migration for databases created before tenant_metodo existed
    cols = {row[1] for row in con.execute("PRAGMA table_info(session)")}
    if "tenant_metodo" not in cols:
        con.execute("ALTER TABLE session ADD COLUMN tenant_metodo TEXT")

    # staging + views, with the real source path injected
    views = (ROOT / "sql" / "02_vistas_inventario.sql").read_text(encoding="utf-8")
    views = re.sub(
        r"ATTACH DATABASE '[^']*' AS oc;",
        f"ATTACH DATABASE '{source.as_posix()}' AS oc;",
        views,
    )
    con.executescript(views)
    return con


# ------------------------------------------------------------------- classification
def scan_signals(source: pathlib.Path, sessions: list[dict], cfg: dict) -> dict[str, Counter]:
    """Score every session against each client workspace.

    Signals (so a passing mention is not confused with real work):
      - client domain in the **title** ................ +5
      - client domain in a **user** message ........... +1
      - client domain in any other text ............... +0.2
    """
    domain_to_ws = {
        d.lower(): ws
        for ws, domains in cfg.get("client_domains", {}).items()
        for d in domains
    }
    label_to_ws = {
        d.split(".")[0].lower(): ws
        for ws, domains in cfg.get("client_domains", {}).items()
        for d in domains
    }

    scores: dict[str, Counter] = defaultdict(Counter)

    # 1) titles
    for s in sessions:
        title = (s.get("title") or "").lower()
        if not title:
            continue
        for dom in DOMAIN_RE.findall(title):
            ws = domain_to_ws.get(dom.lower())
            if ws:
                scores[s["id"]][ws] += 5
        for label, ws in label_to_ws.items():
            if len(label) >= 5 and re.search(rf"\b{re.escape(label)}\b", title):
                scores[s["id"]][ws] += 5

    # 2) messages (single pass)
    con = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
    con.execute("PRAGMA query_only = ON")
    try:
        cur = con.execute("SELECT session_id, type, data FROM session_message")
        while True:
            rows = cur.fetchmany(500)
            if not rows:
                break
            for sid, mtype, data in rows:
                if not data:
                    continue
                w = 1.0 if mtype == "user" else 0.2
                for dom in DOMAIN_RE.findall(data):
                    ws = domain_to_ws.get(dom.lower())
                    if ws:
                        scores[sid][ws] += w

        cur = con.execute(
            """SELECT m.session_id, m.data FROM message m
               WHERE NOT EXISTS (SELECT 1 FROM session_v2 v WHERE v.id = m.session_id)"""
        )
        while True:
            rows = cur.fetchmany(500)
            if not rows:
                break
            for sid, data in rows:
                if not data:
                    continue
                try:
                    role = json.loads(data).get("role")
                except (ValueError, AttributeError):
                    role = None
                w = 1.0 if role == "user" else 0.2
                for dom in DOMAIN_RE.findall(data):
                    ws = domain_to_ws.get(dom.lower())
                    if ws:
                        scores[sid][ws] += w
    finally:
        con.close()
    return scores


def classify(sessions: list[dict], scores: dict[str, Counter], cfg: dict) -> dict[str, tuple[str, str]]:
    defaults = cfg.get("project_defaults", {})
    min_score = 3.0
    result: dict[str, tuple[str, str]] = {}

    for s in sessions:
        default_ws = defaults.get(s["project_id"] or "", "personal")
        counter = scores.get(s["id"])
        if not counter:
            result[s["id"]] = (default_ws, "proyecto")
            continue

        ranked = counter.most_common(2)
        best_ws, best = ranked[0]
        if best < min_score:
            result[s["id"]] = (default_ws, "proyecto")
            continue

        # how many clients have a real presence in this session?
        floor = max(2.0, best * 0.10)
        present = [ws for ws, score in counter.items() if score >= floor]
        if len(present) > 1:
            # mixed session (e.g. work for several clients, or management):
            # it is assigned to none of them to avoid cross-tenant leakage
            result[s["id"]] = (default_ws, "revision")
        else:
            result[s["id"]] = (best_ws, "señal")

    # manual decisions override every automatic rule
    for sid, ws in cfg.get("session_overrides", {}).items():
        if sid.startswith("_") or sid not in result:
            continue
        result[sid] = (ws, "manual")

    return result


# ----------------------------------------------------------------------- loading
def load_sessions(con: sqlite3.Connection) -> list[dict]:
    con.row_factory = sqlite3.Row
    rows = con.execute(
        """
        SELECT s.*, p.canonical AS proyecto, c.mensajes, c.partes, c.todos
        FROM v_session s
        LEFT JOIN v_project p       ON p.project_id = s.project_id
        LEFT JOIN v_session_counts c ON c.id = s.id
        ORDER BY s.time_updated DESC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def persist(con: sqlite3.Connection, sessions: list[dict], tenant: dict[str, tuple[str, str]], cfg: dict) -> None:
    """Update the inventory without destroying derived memory.

    A DELETE on ``session`` would trigger the message/part/insight cascades.
    Upserts preserve ``content_hash``, enrichment, FTS, embeddings and the graph;
    a destructive rebuild only happens with an explicit ``--rebuild``.
    """
    con.executemany(
        """INSERT INTO workspace(id, kind, name, policy) VALUES (?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, name=excluded.name""",
        [
            (w["id"], w["kind"], w["name"], "isolated")
            for w in cfg["workspaces"]
        ],
    )
    con.executemany(
        """INSERT INTO client_domain(workspace_id, domain) VALUES (?,?)
           ON CONFLICT(workspace_id, domain) DO NOTHING""",
        [(ws, d.lower()) for ws, doms in cfg.get("client_domains", {}).items() for d in doms],
    )

    projects = con.execute("SELECT * FROM v_project").fetchall()
    con.executemany(
        """INSERT INTO project(id, workspace_id, canonical, name, vcs, time_created, time_archived)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET
             workspace_id=excluded.workspace_id, canonical=excluded.canonical,
             name=excluded.name, vcs=excluded.vcs, time_created=excluded.time_created,
             time_archived=excluded.time_archived""",
        [
            (
                p["project_id"],
                cfg.get("project_defaults", {}).get(p["project_id"], "personal"),
                p["canonical"],
                p["name"],
                p["vcs"],
                p["time_created"],
                p["time_archived"],
            )
            for p in projects
        ],
    )

    con.executemany(
        """INSERT INTO session(id, project_id, workspace_id, parent_id, title, source, visibility,
                               tenant_metodo, directory, model, agent, cost, tokens_in, tokens_out,
                               time_created, time_updated, msg_count, part_count)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET
             project_id=excluded.project_id, workspace_id=excluded.workspace_id,
             parent_id=excluded.parent_id, title=excluded.title, source=excluded.source,
             visibility=excluded.visibility, tenant_metodo=excluded.tenant_metodo,
             directory=excluded.directory, model=excluded.model, agent=excluded.agent,
             cost=excluded.cost, tokens_in=excluded.tokens_in, tokens_out=excluded.tokens_out,
             time_created=excluded.time_created, time_updated=excluded.time_updated,
             msg_count=excluded.msg_count, part_count=excluded.part_count""",
        [
            (
                s["id"], s["project_id"], tenant[s["id"]][0], s["parent_id"], s["title"],
                s["source"], s["visibility"], tenant[s["id"]][1],
                s["directory"], s["model"], s["agent"],
                s["cost"] or 0, s["tokens_input"] or 0, s["tokens_output"] or 0,
                s["time_created"], s["time_updated"], s["mensajes"] or 0, s["partes"] or 0,
            )
            for s in sessions
        ],
    )
    con.commit()


# ----------------------------------------------------------------------- salidas
def write_reports(con: sqlite3.Connection, sessions: list[dict], tenant: dict[str, tuple[str, str]]) -> None:
    projects = {
        r["id"]: _project_label(r["name"], r["canonical"])
        for r in con.execute("SELECT id, name, canonical FROM project")
    }
    csv_path = REPORTS / "inventario.csv"
    cols = [
        "session_id", "proyecto", "titulo", "workspace", "tenant_metodo", "tipo",
        "source", "visibility", "creada", "actualizada", "model", "cost",
        "tokens_input", "tokens_output", "mensajes", "partes", "todos",
    ]
    with csv_path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(cols)
        for s in sessions:
            ws, method = tenant[s["id"]]
            w.writerow([
                s["id"], projects.get(s["project_id"], "(sin proyecto)"), s["title"] or "", ws, method,
                "subagente" if s["parent_id"] else "principal",
                s["source"], s["visibility"],
                _dt(s["time_created"]), _dt(s["time_updated"]),
                _model(s["model"]), f"{s['cost'] or 0:.4f}",
                s["tokens_input"] or 0, s["tokens_output"] or 0,
                s["mensajes"] or 0, s["partes"] or 0, s["todos"] or 0,
            ])

    by_ws = Counter(tenant[s["id"]][0] for s in sessions)
    by_src = Counter(s["source"] for s in sessions)
    by_vis = Counter(s["visibility"] for s in sessions)
    review = [s for s in sessions if tenant[s["id"]][1] == "revision"]
    total_msgs = sum(s["mensajes"] or 0 for s in sessions)
    total_todos = sum(s["todos"] or 0 for s in sessions)
    total_cost = sum(s["cost"] or 0 for s in sessions)

    lines = [
        "# Session inventory",
        "",
        f"Generated: {time.strftime('%Y-%m-%d %H:%M')} | source: `data/memory.db`",
        "",
        "## Totals",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Sessions | {len(sessions)} |",
        f"| Messages | {total_msgs:,} |",
        f"| TODOs | {total_todos} |",
        f"| Accumulated cost | {total_cost:.2f} |",
        f"| Source | {dict(by_src)} |",
        f"| Visibility | {dict(by_vis)} |",
        "",
        "## By workspace",
        "",
        "| Workspace | Sessions |",
        "|---|---|",
        *[f"| {ws} | {n} |" for ws, n in by_ws.most_common()],
        "",
        "## By project",
        "",
        "| Project | Sessions |",
        "|---|---|",
        *[
            f"| {projects.get(pid, pid)} | {n} |"
            for pid, n in Counter(s["project_id"] for s in sessions).most_common()
        ],
        "",
    ]
    if total_cost == 0:
        lines += [
            "> The `cost` field is empty in this database. Tokens are available",
            "> (`tokens_input` / `tokens_output`); cost cannot be computed without prices.",
            "",
        ]
    if review:
        lines += [
            f"## Needs review ({len(review)})",
            "",
            "Sessions with enough signal from two or more clients. They were not",
            "assigned automatically, to preserve tenant isolation.",
            "",
            *[f"- `{s['id']}` — {s['title'] or '(untitled)'}" for s in review[:50]],
            "",
        ]

    (REPORTS / "inventario.md").write_text("\n".join(lines), encoding="utf-8")
    log(f"escrito {csv_path.relative_to(ROOT)} y reports/inventario.md")


def _project_label(name: str | None, canonical: str | None) -> str:
    if name:
        return name
    if not canonical or canonical.strip() in ("", "/", "\\"):
        return "global"
    return pathlib.PurePath(canonical.replace("\\", "/")).name or canonical


def _model(raw: str | None) -> str:
    """`{"id":"...","providerID":"..."}` -> `provider/id`."""
    if not raw:
        return ""
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
            mid = data.get("id") or data.get("modelID") or ""
            prov = data.get("providerID") or ""
            return f"{prov}/{mid}" if prov else mid
        except ValueError:
            return raw
    return raw


def _dt(ms: int | None) -> str:
    if not ms:
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ms / 1000))


# -------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-snapshot", action="store_true", help="reuse the most recent snapshot")
    ap.add_argument("--rebuild", action="store_true", help="recreate memory.db")
    ap.add_argument("--live", action="store_true", help="read the live DB (read-only)")
    ap.add_argument("--refresh", action="store_true", help="regenerate today's snapshot")
    args = ap.parse_args()

    ensure_dirs()
    cfg = load_config()

    if args.live:
        source = LIVE_DB
    elif args.no_snapshot:
        source = latest_snapshot()
        if source is None:
            raise SystemExit("no snapshots found in data/; run without --no-snapshot")
    else:
        source = make_snapshot(force=args.refresh)

    log(f"source: {source}")
    con = build_memory_db(source, rebuild=args.rebuild or args.live)

    sessions = load_sessions(con)
    log(f"sessions read: {len(sessions)}")

    hits = scan_signals(source, sessions, cfg)
    log(f"sessions with client signals: {len(hits)}")

    tenant = classify(sessions, hits, cfg)
    persist(con, sessions, tenant, cfg)
    write_reports(con, sessions, tenant)

    # validations
    n = con.execute("SELECT COUNT(*) FROM session").fetchone()[0]
    v2 = con.execute("SELECT COUNT(*) FROM session WHERE source='v2'").fetchone()[0]
    legacy = con.execute("SELECT COUNT(*) FROM session WHERE source='legacy'").fetchone()[0]
    orphans = con.execute("SELECT COUNT(*) FROM session WHERE project_id NOT IN (SELECT id FROM project)").fetchone()[0]
    con.close()

    # Optional minimum size, for corpora with a known expected session count.
    expected = int(os.environ.get("OCMEM_EXPECT_SESSIONS", "0"))
    log("")
    log(f"validation: sessions={n} (v2={v2}, legacy={legacy}) | orphaned projects={orphans}")
    ok = n == len(sessions) and n >= expected and orphans == 0
    log("RESULT: " + ("OK" if ok else "REVIEW"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
