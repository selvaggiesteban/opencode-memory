# Architecture

> ocmem turns the session history of a coding agent into a **queryable, interlinked technical memory**, with strict separation between personal and client projects.

- **Goal**: one searchable corpus instead of hundreds of isolated conversations.
- **Scope**: every project, isolated by tenant (`personal` | `client:<slug>`).
- **Hard constraint**: the source database is **read-only**. The system never writes to the live source.

---

## 1. Design principles

1. **Read-only source.** Work on a copy (`data/<source>-YYYYMMDD.db`) or open the source with `?mode=ro`. Zero risk for the application that produced the data.
2. **Local-first and portable.** SQLite is the canonical store (one file). No services to operate. A client-server database only becomes relevant well beyond the scale of a personal corpus.
3. **Full traceability.** Every insight, artifact or relationship stores `session_id` + `message_id` + a literal quote. Nothing without provenance.
4. **Tenant isolation in the schema, not only in the UI.** Every row carries `workspace_id`; the query layer forces the filter; vectors are separated per tenant.
5. **Idempotence and incrementality.** Reprocessing a session never duplicates data (`content_hash`); only what changed is re-enriched (`time_updated > enriched_at`).
6. **Redaction before any model.** Secrets, tokens, credentials and connection strings are detected, replaced by placeholders and recorded in `redaction_log`.
7. **Graceful degradation.** With no model available the system stays useful (FTS5 + entities + statistics). Enrichment is an optional layer.
8. **Source independence.** Extraction, normalization, indexing and querying are separate stages; the source-specific reader is confined to ingestion.

---

## 2. Layers

```
                    ┌──────────────────────────────┐
                    │   source DB [READ-ONLY]      │
                    └───────────────┬──────────────┘
                                    │  ETL (Python, stdlib)
              ┌─────────────────────┼─────────────────────┐
              │                     │                     │
        ┌─────▼─────┐         ┌─────▼─────┐         ┌─────▼─────┐
        │ project   │         │ messages  │         │ technical │
        │ context   │         │ + parts   │         │ tools     │
        └─────┬─────┘         └─────┬─────┘         └─────┬─────┘
              └───────────────┬─────┴─────────────┬───────┘
                              ▼
                 ┌──────────────────────────┐
                 │ Normalizer + Redactor    │
                 │ domains, paths, commands,│
                 │ secrets → placeholders   │
                 └──────────────┬───────────┘
                                ▼
                 ┌──────────────────────────┐
                 │  CANONICAL STORE (SQLite)│
                 │  memory.db               │
                 │  ├─ sessions / messages  │
                 │  ├─ entities + links     │
                 │  ├─ insights / artifacts │
                 │  └─ edges (graph)        │
                 └───────┬──────────────┬───┘
                         │              │
          ┌──────────────▼───┐   ┌──────▼────────────────┐
          │ FTS5 (lexical)   │   │ Model enrichment      │
          │ + optional vec   │   │ (validated JSON cards)│
          └──────────────┬───┘   └──────┬────────────────┘
                         └───────┬───────┘
                                 ▼
                 ┌──────────────────────────────┐
                 │  Services                    │
                 │  ├─ MCP server (read-only)   │
                 │  ├─ query CLIs               │
                 │  └─ dashboard / reports      │
                 └──────────────────────────────┘
```

### Components

| # | Component | Responsibility | Output |
|---|---|---|---|
| 1 | `scripts/inventario.py` | Snapshot, staging, tenant classification, inventory | `memory.db` staging + inventory report |
| 2 | `ocmem.redact` | Deterministic secret redaction with hashing | clean text + `redaction_log` |
| 3 | `ocmem.index.entities` | Domains, paths, commands, libraries, errors, technologies | `entity`, `session_entity` |
| 4 | `ocmem.enrich.digest` | Per-session digest under a token budget | compact JSON |
| 5 | `ocmem.enrich.ficha` | Model → structured card (problem/solution/decisions/errors/pending/reusable) | `insight`, `artifact` |
| 6 | `ocmem.index.fts` | FTS5 (`unicode61 remove_diacritics 2`) + trigram for names | `search_fts` |
| 7 | `ocmem.semantic` | Per-chunk vectors with tenant metadata | `embedding` |
| 8 | graph edges | Same entity, same file, fork, temporal sequence | `edge` |
| 9 | `scripts/mcp_server.py` | MCP tools with mandatory tenant filter | agent-facing API |
| 10 | `scripts/dashboard.py` | Static HTML dashboard per workspace | `reports/` (local only) |

---

## 3. Tenant isolation

Isolation is enforced mechanically, not by convention:

- `workspace_id` is present on every canonical row.
- Queries require a workspace; there is no cross-tenant search path.
- Sessions matching several tenants are quarantined with `tenant_metodo='revision'` and excluded from search.
- `session_overrides` in the workspace configuration lets a human decision override any automatic rule.

### Classification signals

Raw mention counting misassigns management sessions (one session naming five clients would land inside one of them), so signals are weighted:

| Signal | Weight |
|---|---|
| client domain/label in the session title | +5 |
| domain in a user message | +1 |
| domain in tool/assistant content | +0.2 |

- `best < 3` → the project workspace.
- two or more clients above `max(2, 0.10 × best)` → **review**, assigned to none.
- otherwise → the winning client.
- explicit overrides → manual decision, highest priority.

---

## 4. Redaction model

The redactor is deterministic (regex + classification, no model involved) and deliberately conservative to avoid false positives:

- keys with a known prefix shape, personal access tokens, JWTs, `Bearer`/`Basic` credentials;
- JSON/YAML/.env/CLI assignments whose *name* is actually sensitive (`password`, `secret`, `token`, `api_key`, …);
- credentials embedded in URLs and therefore database connection strings;
- PEM private key blocks.

Each secret becomes `«SECRETO:xxxxxxxx»`, where `xxxxxxxx` is the first eight hex characters of the SHA-256 of the original value. The original value never appears in `RedactionEvent`, in logs or in exceptions. Already-redacted placeholders are recognized and never reprocessed.

`RedactingProvider` is the final barrier: it redacts every outbound message, re-validates the serialized payload and aborts if anything remains. Network egress additionally requires an explicit environment opt-in.

---

## 5. Data model

Canonical entities (see `sql/01_esquema.sql` for the authoritative definition):

| Table | Contents |
|---|---|
| `session` | id, project, title, tenant, visibility, timestamps, model, tokens, cost |
| `message` / `part` | canonical conversation content with role and ordering |
| `entity` / `session_entity` | normalized domains, paths, commands, technologies, errors |
| `insight` / `artifact` | structured knowledge with provenance and confidence |
| `edge` | relationships between sessions |
| `redaction_log` | audited substitutions (hashes only) |
| `mcp_audit` | audited MCP queries (hashes only) |
| `search_fts` / `embedding` | lexical and vector indexes, per tenant |

Staging tables (`st_session`, `st_project`, `st_counts`) are materialized rather than implemented as views because SQLite views cannot reference an attached database.

---

## 6. Operational guarantees

| Guarantee | Mechanism |
|---|---|
| No duplicate sessions | `content_hash` per session |
| No duplicate enrichment | enrichment state + `time_updated` comparison |
| No accidental spend | offline mock by default, network opt-in, per-batch cost ceiling |
| No residue in the store | `extraer.py --check-secrets` and `verificar.py` rescan and fail |
| Recoverable at any point | every phase leaves a usable artifact |

---

## 7. What this repository deliberately does not contain

Real transcripts, generated reports, databases, client names, private domains, credentials and screenshots are excluded. The repository is the **engine**, not anyone's memory. See [SECURITY.md](SECURITY.md).
