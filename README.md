# ocmem — Local technical memory for coding agents

> Turn your coding agent's session history into a searchable knowledge base: decisions, errors, reusable solutions and project context — **all on your machine, with strict per-project isolation**.

[![CI](https://github.com/selvaggiesteban/opencode-memory/actions/workflows/ci.yml/badge.svg)](https://github.com/selvaggiesteban/opencode-memory/actions/workflows/ci.yml)
[![Secret Scan](https://github.com/selvaggiesteban/opencode-memory/actions/workflows/secret-scan.yml/badge.svg)](https://github.com/selvaggiesteban/opencode-memory/actions/workflows/secret-scan.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB.svg)](pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP-ready-purple.svg)](docs/MCP.md)

**ocmem** is a local, open-source system with no external services that indexes your working conversations with code and turns them into *technical memory* — searchable with lexical, hybrid and semantic queries, and reachable by any agent through an **MCP** server that returns prior context before you implement anything.

- **Local-first**: everything lives in a single SQLite file on disk. No cloud, no accounts, no telemetry.
- **Read-only source**: the original database is never modified; the pipeline works on snapshots.
- **Tenant isolation**: every personal or client project lives in its own workspace, and no query may cross them.
- **Deterministic redaction**: secrets, tokens, keys and connection strings are detected and replaced by placeholders **before** indexing and **before** anything reaches a model.
- **Zero required dependencies**: the core runs on the Python standard library plus SQLite with FTS5.
- **MCP**: five read-only query tools let your agent retrieve historical context with verifiable citations.
- **Full traceability**: every insight keeps its `session_id`, `message_id` and the exact source quote.

---

## Table of contents

- [Why it exists](#why-it-exists)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Installation](#installation)
- [Quick start](#quick-start)
- [Available commands](#available-commands)
- [Agent integration via MCP](#agent-integration-via-mcp)
- [Configuration](#configuration)
- [Workspace isolation](#workspace-isolation)
- [Security and privacy](#security-and-privacy)
- [Supported data sources](#supported-data-sources)
- [Repository layout](#repository-layout)
- [Development and tests](#development-and-tests)
- [Roadmap](#roadmap)
- [FAQ](#faq)
- [Contributing](#contributing)
- [License](#license)

---

## Why it exists

You work with a coding assistant every day. Six months later, that assistant already solved the auth bug, picked the date library, discovered that deploys break because of a submodule, and wrote three architectural decisions in a chat nobody will ever read again.

The result is productivity lost in plain sight:

| Symptom | Root cause | What ocmem does |
|---|---|---|
| "I've solved this before — where?" | Context is trapped in isolated chats | One index with full-text, entity and semantic search |
| The same mistakes get repeated | Nothing extracts *errors* as knowledge | Per-session cards with errors, root causes and fixes |
| Data leaks across projects | A single thread mixes everything | Tenant isolation in schema, index and queries |
| Secrets get shipped to a model | Raw text goes out verbatim | Deterministic redaction with a local barrier before any egress |
| The same code is reimplemented per repo | There is no graph of relationships | Edges by domain, file, technology, error and time sequence |

ocmem is not a chatbot and not a task manager: it is **a traceability-first memory layer** over the history that already exists on your disk.

---

## How it works

```
        original source (read-only)
                  │
                  ▼
        ┌───────────────────────┐
        │  snapshot + staging   │  inventory · tenant classification
        └───────────┬───────────┘
                    ▼
        ┌───────────────────────┐
        │ normalizer + REDACTOR │  secrets → «SECRETO:sha8»
        └───────────┬───────────┘
                    ▼
        ┌───────────────────────┐
        │   memory.db (SQLite)  │  sessions · messages · entities
        │   FTS5 · graph · cards│  insights · artifacts · edges
        └───────────┬───────────┘
          ┌─────────┼──────────┬──────────────┐
          ▼         ▼          ▼              ▼
      full-text  hybrid     dashboard     MCP server
       search     search      HTML        (read-only)
```

**Layers:**

1. **Ingestion** — snapshot of the source database plus materialized staging tables.
2. **Classification** — each session is assigned to a workspace using weighted signals (title `+5`, user message `+1`, everything else `+0.2`), with quarantine (`revision`) when several tenants appear.
3. **Normalization and redaction** — lowercase without diacritics, paths relative to the project, domains without `www`, and placeholders for every detected secret.
4. **Indexing** — Spanish-aware FTS5 (`unicode61 remove_diacritics 2`), a trigram index for names, and optional per-tenant vectors.
5. **Optional enrichment** — a model produces one structured card per session: objective, problems, solutions, decisions, errors, pending work and reusable material, always with a source citation.
6. **Outputs** — CLI queries, a static HTML dashboard and an MCP server for agents.

The whole pipeline is **idempotent**: reprocessing a session duplicates neither rows nor spend, because every session has a `content_hash` and its own enrichment state.

---

## Requirements

| Requirement | Details |
|---|---|
| Python | 3.11 or newer (tested on 3.11, 3.12 and 3.14) |
| SQLite | With FTS5 (already bundled with Python's `sqlite3`) |
| OS | Windows, Linux or macOS |
| Extras | `sqlite-vec` for native vectors (optional); a Chat Completions-compatible endpoint for enrichment (optional) |

The core needs **no installation at all**: `git clone` plus `python scripts/...` is enough to start.

---

## Installation

```bash
git clone https://github.com/selvaggiesteban/opencode-memory.git
cd opencode-memory

# Recommended: virtual environment with the package installed
python -m venv .venv
# Windows
.venv\Scripts\activate
# Linux / macOS
source .venv/bin/activate

pip install -e ".[dev]"      # includes pytest and quality tooling
```

Without installing anything, the scripts still run directly:

```bash
python scripts/inventario.py --help
```

---

## Quick start

```bash
# 1) Snapshot the source database (the live one is never touched)
python scripts/inventario.py

# 2) Extract and redact into the canonical database
python scripts/extraer.py --check-secrets

# 3) Index a workspace
python scripts/indexar.py --workspace personal --check

# 4) Enrich with a model (optional; defaults to the offline mock)
python scripts/enriquecer.py --provider mock --pilot --dry-run

# 5) Query
python scripts/semantic.py search --workspace personal --query "deploy error" -k 10
```

Read-only access to an existing database:

```bash
python scripts/mcp_server.py --db data/memory.db
```

---

## Available commands

| Command | What it does | Main flags |
|---|---|---|
| `scripts/inventario.py` | Source snapshot, staging, tenant classification and inventory | `--no-snapshot` `--rebuild` `--live` `--refresh` |
| `scripts/migrar_legacy.py` | Imports legacy sessions into the current format | `--apply` `--limit` `--only` `--dump` |
| `scripts/extraer.py` | Extracts messages and parts into the canonical database, with redaction | `--source` `--target` `--rebuild` `--dry-run` `--only` `--limit` `--expect-sessions` `--check-secrets` `--json` |
| `scripts/indexar.py` | Indexes FTS5 and entities per workspace | `--workspace` `--full` `--dry-run` `--check` `--expect-sessions` `--json` |
| `scripts/semantic.py` | Semantic and hybrid indexing and search | `index` `search` `hybrid` · `--provider` `--model` `--base-url` `--allow-network` `--apply` `-k` |
| `scripts/enriquecer.py` | Generates per-session cards with a model | `--provider` `--model` `--max-cost-usd` `--pilot` `--all` `--dry-run` `--only` |
| `scripts/verificar.py` | Verifies integrity and secret residue | `--require-extracted` `--require-indexed` `--require-insights` `--json` |
| `scripts/dashboard.py` | Static HTML dashboard per workspace | `--db` `--output` `--workspace` `--all` |
| `scripts/mcp_server.py` | Read-only MCP server over stdio | `--db` |
| `scripts/audit_public.py` | Audits publishable content for secrets, local paths and real data | `--json` `--strict` |

> Every script supports `--dry-run` where applicable: nothing is written unless you explicitly ask for it.

---

## Agent integration via MCP

The server exposes **five tools**, all of them requiring an explicit `workspace` and filtered by tenant in SQL. Every call is recorded in the `mcp_audit` table with a hash of the query — never with the query text itself.

| Tool | Returns |
|---|---|
| `memory_search` | Results with `session_id`, `message_id` and a source quote |
| `memory_session` | Metadata and insights for one session, optionally including messages |
| `memory_related` | Related sessions by entity, file or sequence |
| `memory_pending` | Detected pending work and open tasks |
| `memory_stats` | Workspace metrics: sessions, messages, tokens, coverage |

Generic configuration for any MCP client using `stdio` transport:

```json
{
  "mcpServers": {
    "ocmem": {
      "command": "python",
      "args": ["C:/path/to/repo/scripts/mcp_server.py", "--db", "C:/path/to/repo/data/memory.db"]
    }
  }
}
```

The protocol is JSON-RPC 2.0 over stdio, one message per line; logs go to `stderr` so they never contaminate the channel. See [docs/MCP.md](docs/MCP.md) for the full tool reference.

---

## Configuration

Everything is configured through environment variables. No key ever lives in the code or in the repository. Copy [`.env.example`](.env.example) to `.env` (git-ignored) and fill in your own values.

| Variable | Default | Description |
|---|---|---|
| `OCMEM_DB` | `data/memory.db` | Path to the canonical database |
| `OCMEM_SOURCE_DB` | platform default | Source database, always opened read-only or via snapshot |
| `OCMEM_LLM_BASE_URL` | — | Chat Completions-compatible endpoint (required for real models) |
| `OCMEM_LLM_API_KEY` | — | Credential for that endpoint |
| `OCMEM_LLM_MODEL` | — | Model to use |
| `OCMEM_LLM_TIMEOUT` | `60` | Request timeout in seconds |
| `OCMEM_ENRICH_ALLOW_NETWORK` | `0` | Must be `1` to allow network traffic during enrichment |

> **Network disabled by default.** The mock provider is fully offline and costs nothing. Enabling the network requires *two* conditions: `OCMEM_ENRICH_ALLOW_NETWORK=1` **and** a configured endpoint. This is intentional: a dry run can never produce accidental spend.

The legacy `OCMEM_OPENAI_*` names remain as deprecated aliases during the transition.

---

## Workspace isolation

Isolation is not a social convention: it lives in the schema and is enforced in SQL.

- Every row carries a `workspace_id`.
- Every query requires a workspace; there is no "search everything" mode.
- Sessions mentioning several tenants are quarantined (`revision`) and excluded from queries until resolved.
- Manual overrides in `config/workspaces.json` take priority over automatic classification.

Example configuration (copy `config/workspaces.example.json` to `config/workspaces.json` and edit):

```json
{
  "policy": {
    "cross_tenant": false,
    "require_classification_for_clients": true,
    "exclude_needs_review_from_search": true,
    "redact_before_llm": true,
    "redact_before_index": true
  },
  "workspaces": [
    { "id": "personal", "kind": "personal", "name": "Personal" },
    { "id": "client:acme", "kind": "client", "name": "Client Acme" }
  ],
  "client_domains": {
    "client:acme": ["acme.example.com"]
  },
  "personal_domains": ["example.org"],
  "session_overrides": {}
}
```

---

## Security and privacy

**Threat model.** Technical memory holds sensitive material: credentials pasted in a chat, paths on your disk, client names, commercial decisions. ocmem is designed assuming that material is confidential.

| Control | Implementation |
|---|---|
| Untouched source | The original database is opened read-only or via a snapshot; the system never writes to it |
| Deterministic redaction | Regex + sensitive assignments + credentialed URLs → `«SECRETO:sha8»` (SHA-256 hash; the original value is never included) |
| Barrier before the model | `RedactingProvider` redacts and re-validates the payload immediately before the call; `assert_safe` aborts if anything slips through |
| Network off by default | Model enrichment requires explicit per-environment opt-in |
| Auditing | Every substitution is logged; every MCP query is audited by hash |
| Minimization | Only what is needed is stored: author, text, URL, date and derived metrics |
| No telemetry | No outbound calls unless you enable them |
| Verification | `scripts/verificar.py --require-extracted` fails if any secret residue remains in the database |

**What is never published in this repository:** real transcripts, messages, client data, private domains, email addresses, generated reports, databases, credential files or screenshots. This repository ships **code, templates with fictional data, documentation and synthetic tests**.

If you find a security issue, report it privately following [`SECURITY.md`](SECURITY.md). Please do not open a public issue containing sensitive details.

---

## Supported data sources

| Source | Status | Notes |
|---|---|---|
| Coding-agent SQLite database (`session` / `session_message` / `session_part` schema) | ✅ Supported | Snapshot-based import, read-only |
| Generic JSONL transcript export | 🚧 Roadmap | Target of the source decoupling work |
| Other history formats | 🚧 Roadmap | The normalization layer is already separated from the reader |

The core is designed so that the **source is a configuration detail**: extraction, redaction, indexing, enrichment and queries do not depend on any particular product.

---

## Repository layout

```
opencode-memory/
├── README.md                  this document
├── LICENSE                    MIT
├── pyproject.toml             packaging and pytest configuration
├── src/ocmem/                 library core
│   ├── redact.py              deterministic secret redaction engine
│   ├── semantic.py            vector indexing and hybrid search
│   ├── search.py              queries over the canonical database
│   ├── enrich/                model-driven enrichment (pipeline, cards, digest, providers)
│   ├── extract/               extraction and normalization from the source
│   └── index/                 entities and FTS5
├── scripts/                   CLIs, operational utilities and the public-content auditor
├── sql/                       schema, staging views and the FTS5 index
├── tests/                     pytest suite with synthetic fixtures
├── config/                    configuration templates (examples, never real data)
├── docs/                      architecture, security, MCP reference and roadmap
└── .github/workflows/         CI and secret scanning
```

---

## Development and tests

```bash
pip install -e ".[dev]"

pytest -q                              # full suite
pytest -q tests/test_enrich_redaction.py   # redaction, in isolation

# Audit of publishable content (detects secrets, local paths and real data)
python scripts/audit_public.py

# Verification of the local database
python scripts/verificar.py --require-extracted --require-indexed
```

CI runs the test suite on Python 3.11, 3.12 and 3.14, plus a secret-scanning job on every push.

---

## Roadmap

| Phase | Status | Deliverable |
|---|---|---|
| 0 · Preparation | ✅ | Verified snapshot and environment |
| 1 · Inventory | ✅ | One row per session, with tenant classification |
| 2 · Extraction | ✅ | Normalized, deduplicated and redacted history |
| 3 · Entities and FTS5 | ✅ | Lexical search without any LLM |
| 4 · Enrichment | ✅ | Per-session cards with citations and cost control |
| 5 · Cross graph | ✅ | Relationships across projects, files and errors |
| 6 · Semantic search | ✅ | Vector index and hybrid ranking |
| 7 · MCP server | ✅ | Five read-only query tools |
| 8 · Dashboard and docs | ✅ | Regenerable HTML and Markdown reports |
| 9 · Incremental | ✅ | Re-indexes only what changed |
| 10 · Decoupled sources | 🚧 | Generic JSONL reader and source configuration |
| 11 · Packaging and publishing | 🚧 | `pip install`, `ocmem` CLI, editor plugins |

---

## FAQ

**Do I need an API key to use it?** No. The `mock` mode is fully offline. A credential is only needed for real semantic enrichment.

**Can I use it with an agent other than the source one?** Yes. The source is configurable and the whole pipeline runs on a canonical session model. The vendor-specific reader is isolated from the normalization layer.

**What if my history contains secrets?** The redaction engine detects and replaces them before indexing. `extraer.py --check-secrets` and `verificar.py` rescan the database and fail if any residue remains.

**Do I lose anything if the process stops?** No. Every phase leaves a usable artifact and the pipeline is idempotent: you can resume where it stopped without duplicating data.

**Can I use the database elsewhere?** Yes. It is a standard SQLite file: copy it, back it up or query it with any SQLite client.

**Why not a managed cloud database?** Because the material is sensitive and a managed service is not justified for a personal corpus. A single file is portable, backup-friendly and auditable.

---

## Contributing

Contributions are welcome. Before opening a PR:

1. Read [`CONTRIBUTING.md`](CONTRIBUTING.md) and [`docs/SECURITY.md`](docs/SECURITY.md).
2. **Never** include real data: no transcripts, no client names, no private domains, no paths containing your username.
3. Tests rely on synthetic fixtures; any new example must be fictional and obviously so.
4. Run `pytest -q` and `python scripts/audit_public.py` before submitting.
5. Formatting issues are fixed automatically with `ruff format` and `ruff check --fix`.

---

## License

MIT © [selvaggiesteban](https://github.com/selvaggiesteban). See [`LICENSE`](LICENSE).

The code is free; **your data stays yours**. This project only processes the history you choose to import, on your own machine.
