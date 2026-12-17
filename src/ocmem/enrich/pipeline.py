"""Offline/dry-run orchestration, cache, budget control and card files."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, Iterable

from .config import EnrichConfig
from .contract import FICHA_SCHEMA, FichaValidationError
from .digest import DigestBuilder, build_evidence_index, estimate_tokens
from .ficha import FichaGenerator, GenerationResult
from .pilot import SessionCandidate, session_workspaces
from .providers import (
    Provider,
    RedactingProvider,
    estimate_cost_usd,
)
from .redaction import SecretLeakError, SecretRedactor
from .store import EnrichmentStore


def make_cache_key(
    *,
    content_hash: str,
    model: str,
    config: EnrichConfig,
) -> str:
    payload = {
        "content_hash": content_hash,
        "model": model,
        "enrich_version": config.enrich_version,
        "digest": config.digest.fingerprint(),
        "generation": {
            "max_output_tokens": config.generation.max_output_tokens,
            "temperature": config.generation.temperature,
            "max_json_repairs": config.generation.max_json_repairs,
        },
        "schema": FICHA_SCHEMA,
        "redactor": "local-v1+optional-project-v1",
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def write_ficha_files(directory: str | Path, ficha: dict[str, Any], title: str = "") -> tuple[Path, Path]:
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", ficha["session_id"])
    json_path = target / f"{safe_id}.json"
    md_path = target / f"{safe_id}.md"
    json_path.write_text(
        json.dumps(ficha, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    lines = [
        f"# {title or 'Session card'}",
        "",
        f"- Session: `{ficha['session_id']}`",
        f"- Workspace: `{ficha['workspace_id']}`",
        f"- Confianza global: {ficha['confianza']}",
        "",
        "## Objetivo",
        "",
        ficha["objetivo"]["texto"],
        "",
    ]

    def evidence_block(evidence: dict[str, Any]) -> None:
        lines.extend(
            [
                f"> {evidence['quote']}",
                f"> — `{evidence['message_id']}` · `{evidence['session_id']}` · `{evidence['workspace_id']}`",
                "",
            ]
        )

    evidence_block(ficha["objetivo"]["evidencia"])
    sections = (
        ("problemas", "Problemas"),
        ("soluciones", "Soluciones"),
        ("decisiones", "Decisiones"),
        ("decisiones_descartadas", "Decisiones descartadas"),
        ("errores", "Errores"),
        ("pendientes", "Pendientes"),
        ("reutilizable", "Reutilizable"),
        ("relacionadas", "Relaciones internas"),
    )
    for key, heading in sections:
        lines.extend([f"## {heading}", ""])
        if not ficha[key]:
            lines.extend(["Sin elementos.", ""])
            continue
        for item in ficha[key]:
            item_title = item.get("titulo") or item.get("que") or item.get("sintoma") or item.get("texto") or item.get("session_id")
            lines.extend([f"### {item_title}", ""])
            for field, value in item.items():
                if field in {"evidencia", "confianza"} or field in {"titulo", "que", "sintoma", "texto"} and value == item_title:
                    continue
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False, sort_keys=True)
                lines.extend([f"- **{field}**: {value}"])
            lines.extend(["", f"Confianza: {item['confianza']}", ""])
            evidence_block(item["evidencia"])
    md_path.write_text("\n".join(lines), encoding="utf-8")
    return json_path, md_path


class EnrichmentRunner:
    def __init__(
        self,
        connection: sqlite3.Connection,
        config: EnrichConfig,
        *,
        provider: Provider | None = None,
        store: EnrichmentStore | None = None,
        redactor: SecretRedactor | None = None,
        fichas_dir: str | Path | None = None,
    ) -> None:
        self.connection = connection
        self.connection.row_factory = sqlite3.Row
        self.config = config
        self.provider = provider
        self.store = store
        self.redactor = redactor or SecretRedactor(config.use_project_redactor)
        self.digest_builder = DigestBuilder(connection, config.digest, self.redactor)
        self.fichas_dir = Path(fichas_dir) if fichas_dir else None
        self.related_workspaces = session_workspaces(connection)

    def run(
        self,
        candidates: Iterable[SessionCandidate],
        *,
        model: str,
        dry_run: bool,
        max_cost_usd: float,
    ) -> dict[str, Any]:
        if max_cost_usd < 0:
            raise ValueError("--max-cost-usd no puede ser negativo")
        if not dry_run and (self.provider is None or self.store is None):
            raise ValueError("Una corrida persistente requiere provider y store")
        pricing = self.config.pricing(model)
        generator = None
        if self.provider is not None:
            generator = FichaGenerator(
                RedactingProvider(self.provider, self.redactor),
                model=model,
                generation=self.config.generation,
            )
        summary: dict[str, Any] = {
            "dry_run": dry_run,
            "model": model,
            "selected": 0,
            "saved": 0,
            "cached": 0,
            "skipped": 0,
            "errors": 0,
            "estimated_input_tokens": 0,
            "estimated_output_tokens": 0,
            "estimated_cost_usd": 0.0,
            "worst_case_cost_usd": 0.0,
            "actual_input_tokens": 0,
            "actual_output_tokens": 0,
            "actual_cost_usd": 0.0,
            "reserved_cost_usd": 0.0,
            "results": [],
        }
        reserved = 0.0
        attempts = self.config.generation.max_json_repairs + 1

        for candidate in candidates:
            summary["selected"] += 1
            base: dict[str, Any] = {
                "session_id": candidate.id,
                "workspace_id": candidate.workspace_id,
                "title": candidate.title,
                "msg_count": candidate.msg_count,
                "size_bucket": candidate.size_bucket,
            }
            if candidate.msg_count < self.config.batch.min_messages:
                reason = f"trivial: msg_count < {self.config.batch.min_messages}"
                base.update(status="skipped", reason=reason)
                summary["skipped"] += 1
                summary["results"].append(base)
                if not dry_run:
                    assert self.store is not None
                    self.store.mark_status(
                        candidate.id,
                        status="skipped",
                        reason=reason,
                        content_hash=candidate.content_hash,
                        model=model,
                        enrich_version=self.config.enrich_version,
                    )
                continue

            digest = self.digest_builder.build(candidate.id)
            content_hash = str(digest["content_hash"])
            cache_key = make_cache_key(content_hash=content_hash, model=model, config=self.config)
            base["content_hash"] = content_hash
            base["digest_tokens"] = digest["budget"]["estimated_tokens"]
            base["digest_status"] = digest["status"]
            base["warnings"] = digest["warnings"]
            base["cache_key"] = cache_key
            if not dry_run and self.config.log_redactions:
                assert self.store is not None
                self.store.record_redactions(candidate.id, self.digest_builder.last_redactions)
            if not dry_run and self.store is not None and self.store.is_cached(
                candidate.id,
                cache_key=cache_key,
                content_hash=content_hash,
                model=model,
                enrich_version=self.config.enrich_version,
            ):
                base.update(status="cached", reason="content_hash/model/version/cache_key sin cambios")
                summary["cached"] += 1
                summary["results"].append(base)
                continue
            if not build_evidence_index(digest):
                reason = "no evidence: canonical tables are empty or have no visible messages; model not invoked"
                base.update(status="skipped", reason=reason)
                summary["skipped"] += 1
                summary["results"].append(base)
                if not dry_run:
                    assert self.store is not None
                    self.store.mark_status(
                        candidate.id,
                        status="degraded",
                        reason=reason,
                        content_hash=content_hash,
                        model=model,
                        enrich_version=self.config.enrich_version,
                    )
                continue

            assert generator is not None or dry_run
            if generator is not None:
                request = generator._request(digest)
            else:
                # Same computation as FichaGenerator, without building or invoking a provider.
                generator_for_plan = FichaGenerator(_NoProvider(), model=model, generation=self.config.generation)
                request = generator_for_plan._request(digest)
            input_tokens = sum(estimate_tokens(message["content"]) for message in request.messages)
            output_tokens = self.config.generation.max_output_tokens
            estimated_cost = estimate_cost_usd(model, input_tokens, output_tokens, pricing)
            worst_input = attempts * input_tokens + max(0, attempts - 1) * output_tokens
            worst_output = attempts * output_tokens
            worst_cost = estimate_cost_usd(model, worst_input, worst_output, pricing)
            base.update(
                estimated_input_tokens=input_tokens,
                estimated_output_tokens=output_tokens,
                estimated_cost_usd=estimated_cost,
                worst_case_cost_usd=worst_cost,
            )
            summary["estimated_input_tokens"] += input_tokens
            summary["estimated_output_tokens"] += output_tokens
            summary["estimated_cost_usd"] += estimated_cost
            summary["worst_case_cost_usd"] += worst_cost

            if reserved + worst_cost > max_cost_usd + 1e-12:
                reason = (
                    f"max_cost_usd alcanzado: reserva {worst_cost:.6f} + reservado {reserved:.6f} "
                    f"> limit {max_cost_usd:.6f}"
                )
                base.update(status="skipped", reason=reason, would_run=False)
                summary["skipped"] += 1
                summary["results"].append(base)
                if not dry_run:
                    assert self.store is not None
                    self.store.mark_status(
                        candidate.id,
                        status="budget_exceeded",
                        reason=reason,
                        content_hash=content_hash,
                        model=model,
                        enrich_version=self.config.enrich_version,
                    )
                continue
            # The worst case is reserved even if generation fails: invalid JSON in
            # two attempts does not free budget for another session.
            reserved += worst_cost
            summary["reserved_cost_usd"] = reserved
            base["would_run"] = True
            if dry_run:
                base["status"] = "planned"
                summary["results"].append(base)
                continue

            try:
                assert generator is not None
                generation = generator.generate(digest, self.related_workspaces)
                summary["actual_input_tokens"] += generation.input_tokens
                summary["actual_output_tokens"] += generation.output_tokens
                summary["actual_cost_usd"] += generation.cost_usd
                assert self.store is not None
                saved = self.store.save(
                    session_id=candidate.id,
                    workspace_id=candidate.workspace_id,
                    content_hash=content_hash,
                    cache_key=cache_key,
                    enrich_version=self.config.enrich_version,
                    generation=generation,
                )
                base.update(
                    status=saved.status,
                    insight_ids=list(saved.insight_ids),
                    artifact_ids=list(saved.artifact_ids),
                    attempts=generation.attempts,
                    actual_input_tokens=generation.input_tokens,
                    actual_output_tokens=generation.output_tokens,
                    actual_cost_usd=generation.cost_usd,
                )
                if saved.status == "cached":
                    summary["cached"] += 1
                else:
                    summary["saved"] += 1
                if self.fichas_dir:
                    paths = write_ficha_files(self.fichas_dir, generation.ficha, candidate.title)
                    base["ficha_json"] = str(paths[0])
                    base["ficha_md"] = str(paths[1])
            except (FichaValidationError, SecretLeakError, ValueError) as exc:
                base.update(status="error", reason=str(exc))
                summary["errors"] += 1
                assert self.store is not None
                self.store.mark_status(
                    candidate.id,
                    status="error",
                    reason=str(exc),
                    content_hash=content_hash,
                    model=model,
                    enrich_version=self.config.enrich_version,
                )
            summary["results"].append(base)
        if not dry_run and self.store is not None:
            self.store.record_run(summary)
        return summary


class _NoProvider:
    def complete(self, request):  # pragma: no cover - salvaguarda, nunca se llama en dry-run
        raise AssertionError("dry-run attempted to invoke a provider")
