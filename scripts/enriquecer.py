#!/usr/bin/env python3
"""Phase 4: verifiable enrichment; offline MockProvider and safe dry-run by default.

Builds redacted digests and verifiable JSON cards. Without --dry-run it writes
only into --work-db, never into the canonical database.

Environment:
    OCMEM_DB                    Canonical database path, used when --db is absent.
    OCMEM_LLM_BASE_URL          Chat Completions-compatible endpoint.
    OCMEM_LLM_API_KEY           Credential for that endpoint.
    OCMEM_LLM_MODEL             Model name (legacy OCMEM_OPENAI_MODEL).
    OCMEM_ENRICH_ALLOW_NETWORK  Must be 1 to allow any real provider call.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
from typing import Iterable

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ocmem.enrich.config import EnrichConfig
from ocmem.enrich.pipeline import EnrichmentRunner
from ocmem.enrich.pilot import apply_only_limit, load_candidates, select_pilot
from ocmem.enrich.providers import ChatCompletionsProvider, MockProvider
from ocmem.enrich.redaction import SecretRedactor
from ocmem.enrich.store import EnrichmentStore


def open_readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise ValueError(f"Canonical database not found: {path}")
    uri = path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _assert_safe_work_path(source: Path, work: Path) -> None:
    source_resolved = source.resolve()
    work_resolved = work.resolve()
    canonical = (ROOT / "data" / "memory.db").resolve()
    if source_resolved == work_resolved:
        raise ValueError("--work-db must be different from the input canonical database")
    if work_resolved == canonical or work_resolved.name in {"opencode.db", "memory.db"}:
        raise ValueError("For safety, the work database cannot be canonical or be named memory.db/opencode.db")


def prepare_work_copy(source: Path, work: Path, *, refresh: bool = False) -> sqlite3.Connection:
    """Consistent SQLite copy; the source is opened mode=ro and never written."""

    _assert_safe_work_path(source, work)
    work.parent.mkdir(parents=True, exist_ok=True)
    if refresh and work.exists():
        # --refresh-work-db is an explicit action on this copy, never on the source.
        work.unlink()
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(work) + suffix)
            if sidecar.exists():
                sidecar.unlink()
    if not work.exists():
        source_connection = open_readonly(source)
        try:
            destination = sqlite3.connect(work)
            try:
                source_connection.backup(destination)
                destination.commit()
            finally:
                destination.close()
        finally:
            source_connection.close()
    connection = sqlite3.connect(work)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _only_values(values: Iterable[str] | None) -> list[str]:
    result: list[str] = []
    for value in values or []:
        result.extend(part.strip() for part in value.split(",") if part.strip())
    return list(dict.fromkeys(result))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Build redacted digests and verifiable JSON cards. "
            "Without --dry-run it writes only into --work-db, never into data/memory.db."
        )
    )
    parser.add_argument("--db", type=Path, default=Path(os.environ.get("OCMEM_DB", str(ROOT / "data" / "memory.db"))), help="canonical database, opened read-only")
    parser.add_argument(
        "--work-db",
        type=Path,
        default=ROOT / "data" / "agent-work" / "enrich" / "memory.enrich.db",
        help="work copy used for insights and cache",
    )
    parser.add_argument("--config", type=Path, default=ROOT / "config" / "enriquecimiento.json")
    parser.add_argument("--dry-run", action="store_true", help="Only read, estimate and select; creates no files and calls no providers")
    parser.add_argument("--limit", type=int, help="Maximum number of sessions to select")
    parser.add_argument("--only", nargs="+", help="Session IDs, separated by spaces or commas")
    parser.add_argument("--model", help="Logical model name; must have a price in the configuration")
    parser.add_argument("--max-cost-usd", type=float, help="Conservative batch ceiling, including one repair")
    parser.add_argument(
        "--provider",
        choices=("mock", "openai", "chat-completions"),
        help="mock is offline; openai/chat-completions mean any Chat Completions-compatible endpoint and require network opt-in",
    )
    parser.add_argument("--pilot", action="store_true", help="Select 10 diverse sessions (default)")
    parser.add_argument("--all", action="store_true", help="Allow the whole eligible batch instead of the pilot")
    parser.add_argument("--refresh-work-db", action="store_true", help="Explicitly recreate the work copy from --db")
    parser.add_argument("--fichas-dir", type=Path, help="JSON/Markdown output; defaults to --work-db/fichas")
    return parser


def _selected_sessions(connection: sqlite3.Connection, args: argparse.Namespace, config: EnrichConfig):
    only = _only_values(args.only)
    candidates = load_candidates(connection, only)
    if only:
        return apply_only_limit(candidates, args.limit)
    size = len(candidates) if args.all else config.batch.pilot_size
    return select_pilot(
        candidates,
        size=size,
        min_messages=config.batch.min_messages,
        limit=args.limit,
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.all and args.pilot:
        parser.error("--all and --pilot are mutually exclusive")
    if args.limit is not None and args.limit < 0:
        parser.error("--limit cannot be negative")
    try:
        config = EnrichConfig.load(args.config)
        provider_name = args.provider or config.provider
        model = args.model or (
            os.environ.get("OCMEM_LLM_MODEL") or os.environ.get("OCMEM_OPENAI_MODEL") or config.model
            if provider_name in {"openai", "chat-completions"}
            else config.model
        )
        max_cost = config.batch.max_cost_usd if args.max_cost_usd is None else args.max_cost_usd
        if max_cost < 0:
            parser.error("--max-cost-usd cannot be negative")
        # Validate pricing before creating a copy or planning a paid run.
        pricing = config.pricing(model)

        if args.dry_run:
            connection = open_readonly(args.db)
            work_connection = None
            store = None
            provider = None
            fichas_dir = None
        else:
            connection = prepare_work_copy(args.db, args.work_db, refresh=args.refresh_work_db)
            work_connection = connection
            store = EnrichmentStore(connection)
            if provider_name == "mock":
                provider = MockProvider()
            elif provider_name in {"openai", "chat-completions"}:
                provider = ChatCompletionsProvider(model=model, pricing=pricing)
            else:
                raise ValueError(f"Unknown provider: {provider_name}")
            fichas_dir = args.fichas_dir or args.work_db.parent / "fichas"
        try:
            selected = _selected_sessions(connection, args, config)
            runner = EnrichmentRunner(
                connection,
                config,
                provider=provider,
                store=store,
                redactor=SecretRedactor(config.use_project_redactor),
                fichas_dir=fichas_dir,
            )
            summary = runner.run(
                selected,
                model=model,
                dry_run=args.dry_run,
                max_cost_usd=max_cost,
            )
            summary["selection"] = "only" if args.only else ("all" if args.all else "pilot")
            summary["provider"] = provider_name
            summary["source_db"] = str(args.db.resolve())
            summary["work_db"] = None if args.dry_run else str(args.work_db.resolve())
            summary["network_calls"] = "disabled_in_dry_run" if args.dry_run else (
                "mock_offline" if provider_name == "mock" else "requires_OCMEM_ENRICH_ALLOW_NETWORK=1"
            )
            print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
            return 2 if summary["errors"] else 0
        finally:
            connection.close()
            if work_connection is not None and work_connection is not connection:
                work_connection.close()
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(2, f"enrich: error: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
