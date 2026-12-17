# Implementation roadmap

Goal: go from isolated sessions to a **queryable technical memory**, with traceability and client/personal isolation.

Each phase leaves a usable artifact; if work stops, what exists still works.

| Phase | Status | Deliverable | Acceptance signal |
|---|---|---|---|
| 0 · Preparation | ✅ | Snapshot and verified environment | Snapshot opens read-only and session counts reconcile |
| 1 · Inventory | ✅ | One row per session with tenant, method, type, dates, tokens | The inventory reconciles exactly with database counts |
| 2 · Extraction | ✅ | Normalized, deduplicated, redacted history | Two runs produce the same `content_hash`; zero secret patterns remain |
| 3 · Entities and FTS5 | ✅ | Lexical search without any model | Control queries return the expected session in the top results |
| 4 · Enrichment | ✅ | Per-session structured cards with citations | Cards validate against the contract; cost stays under the configured ceiling |
| 5 · Cross graph | ✅ | Relationships between projects, files, technologies and errors | Known cross-project links are detected |
| 6 · Semantic search | ✅ | Vector index and hybrid ranking | Control questions rank the right session in the top results |
| 7 · MCP server | ✅ | Five read-only tools | A query for one tenant returns zero rows from another |
| 8 · Dashboard and docs | ✅ | Regenerable HTML and Markdown reports | One command regenerates the dashboard with no server |
| 9 · Incremental | ✅ | Only changed sessions are reprocessed | A new session is searchable shortly after a sync |
| 10 · Decoupled sources | 🚧 | Generic JSONL reader and source configuration | A transcript from another tool imports without code changes |
| 11 · Packaging | 🚧 | `pip install`, console entry point, CI | Clean checkout installs and the suite passes |

## Recommended shortcuts

| If you want… | Do this |
|---|---|
| Something useful quickly | Phases 0 → 1 → 3 (inventory + lexical search) |
| To understand your projects | Add phase 5 (cross graph) |
| An agent that remembers | Add phases 2, 4, 6 and 7 |
| Metrics only | Phase 1 plus the dashboard |

## Risks and mitigations

- **Enrichment is the most expensive and least predictable phase**: validate on a small pilot batch before running the full corpus.
- **Tenant classification**: review the client domain list before indexing; a mistake there contaminates isolation.
- **Secrets in source material**: never rely on a single pass; extraction, verification and the publishable-content audit are separate, independent gates.

## Definition of done (public release)

1. The test suite passes on every supported Python version.
2. `scripts/audit_public.py` reports no findings.
3. No real data of any kind is present in the repository.
4. Documentation, examples and tests are self-contained and fictional.
5. The repository has a single, clean initial commit and an MIT license.
