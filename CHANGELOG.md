# Changelog

All notable changes to this project are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project aims to use [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.1.0] - 2026-12-14

First public release.

### Added

- Local, read-only ingestion of coding-agent session history through snapshots.
- Tenant classification with weighted signals, quarantine for ambiguous sessions and manual overrides.
- Deterministic secret redaction with hashed placeholders and an audit log.
- Canonical SQLite store with sessions, messages, entities, insights, artifacts and relationship edges.
- FTS5 lexical search, entity extraction and optional vector indexing with hybrid ranking.
- Optional model-driven enrichment producing structured per-session cards with source citations.
- Provider-neutral model access through a configurable Chat Completions-compatible client, disabled by default with an offline mock.
- Read-only MCP server with five query tools and hash-only audit logging.
- Static HTML dashboard and Markdown report generation.
- Command-line utilities for inventory, extraction, indexing, enrichment, verification and dashboards.
- `scripts/audit_public.py` to audit publishable content for secrets, local paths and real data.
- Test suite with synthetic fixtures, CI workflow and secret-scanning workflow.
- English documentation: architecture, security model, MCP reference and roadmap.

### Security

- No real transcripts, client data, private domains, credentials or generated reports are included in this repository.
- Network egress for model enrichment requires an explicit environment opt-in.
