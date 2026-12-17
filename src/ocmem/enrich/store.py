"""Transactional persistence into the canonical DDL, without altering its schema."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import sqlite3
import time
from typing import Any, Iterable

from .contract import _evidence_objects
from .ficha import GenerationResult


class TenantIsolationError(RuntimeError):
    pass


@dataclass(frozen=True)
class SaveResult:
    status: str
    insight_ids: tuple[int, ...]
    artifact_ids: tuple[int, ...]


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _now_ms() -> int:
    return int(time.time() * 1000)


class EnrichmentStore:
    def __init__(self, connection: sqlite3.Connection, *, clock=_now_ms) -> None:
        self.connection = connection
        self.connection.row_factory = sqlite3.Row
        self.clock = clock
        required = {
            "session",
            "insight",
            "session_insight",
            "artifact",
            "session_artifact",
            "ingest_state",
        }
        present = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        missing = sorted(required - present)
        if missing:
            raise ValueError(f"The work database has no canonical tables: {', '.join(missing)}")
        self.connection.execute("PRAGMA foreign_keys = ON")

    def _state(self, key: str) -> dict[str, Any] | None:
        row = self.connection.execute("SELECT value FROM ingest_state WHERE key = ?", (key,)).fetchone()
        if row is None or not row[0]:
            return None
        try:
            value = json.loads(row[0])
            return value if isinstance(value, dict) else None
        except json.JSONDecodeError:
            return None

    def _set_state(self, key: str, value: dict[str, Any]) -> None:
        self.connection.execute(
            "INSERT INTO ingest_state(key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, _canonical(value), self.clock()),
        )

    @staticmethod
    def session_key(session_id: str) -> str:
        return f"enrich:session:{session_id}"

    def is_cached(
        self,
        session_id: str,
        *,
        cache_key: str,
        content_hash: str,
        model: str,
        enrich_version: int,
    ) -> bool:
        row = self.connection.execute(
            "SELECT content_hash, enriched_at, enrich_model, enrich_version FROM session WHERE id = ?",
            (session_id,),
        ).fetchone()
        state = self._state(self.session_key(session_id)) or {}
        actual_model = state.get("model")
        requested_model = state.get("requested_model", actual_model)
        return bool(
            row
            and row["content_hash"] == content_hash
            and row["enriched_at"] is not None
            and row["enrich_model"] == actual_model
            and row["enrich_version"] == enrich_version
            and requested_model == model
            and state.get("status") == "done"
            and state.get("cache_key") == cache_key
        )

    def mark_status(
        self,
        candidate_id: str,
        *,
        status: str,
        reason: str,
        content_hash: str | None = None,
        model: str | None = None,
        enrich_version: int | None = None,
    ) -> None:
        with self.connection:
            previous = self._state(self.session_key(candidate_id)) or {}
            self._set_state(
                self.session_key(candidate_id),
                {
                    **previous,
                    "status": status,
                    "reason": reason,
                    "content_hash": content_hash,
                    "model": model,
                    "enrich_version": enrich_version,
                    "updated_at": self.clock(),
                },
            )

    def record_redactions(
        self,
        session_id: str,
        events: Iterable[dict[str, str]],
    ) -> int:
        count = 0
        with self.connection:
            for event in events:
                message_id = event.get("message_id") or None
                pattern = event["pattern"]
                sha256 = event["sha256"]
                exists = self.connection.execute(
                    "SELECT 1 FROM redaction_log WHERE session_id = ? AND message_id IS ? "
                    "AND pattern = ? AND sha256 = ? LIMIT 1",
                    (session_id, message_id, pattern, sha256),
                ).fetchone()
                if exists:
                    continue
                self.connection.execute(
                    "INSERT INTO redaction_log(session_id, message_id, pattern, sha256, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (session_id, message_id, pattern, sha256, self.clock()),
                )
                count += 1
        return count

    def _insight_items(self, ficha: dict[str, Any]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []

        def add(kind: str, source: dict[str, Any], title: str, body: str, status: str = "unknown") -> None:
            items.append(
                {
                    "kind": kind,
                    "title": title,
                    "body": body,
                    "status": status,
                    "confidence": source["confianza"],
                    "evidence": source["evidencia"],
                    "source": source,
                }
            )

        for source in ficha["problemas"]:
            add("problem", source, source["titulo"], source["detalle"])
        for source in ficha["soluciones"]:
            add("solution", source, source["titulo"], source["detalle"])
        for source in ficha["decisiones"]:
            body = source["por_que"]
            if source["alternativas"]:
                body += "\nAlternativas: " + "; ".join(source["alternativas"])
            add("decision", source, source["que"], body)
        for source in ficha["decisiones_descartadas"]:
            add("rejected_decision", source, source["que"], source["motivo"], "abandoned")
        for source in ficha["errores"]:
            body = f"Cause: {source['causa']}\nSolution: {source['solucion']}"
            add("error", source, source["sintoma"], body)
        for source in ficha["pendientes"]:
            add("pending", source, source["texto"], source["texto"], source["estado"])
        for source in ficha["reutilizable"]:
            add("reusable", source, source["titulo"], source["contenido"])
        return items

    def _existing_insight(self, item_hash: str, workspace_id: str) -> int | None:
        state = self._state(f"enrich:insight:{item_hash}")
        if not state or not isinstance(state.get("id"), int):
            return None
        insight_id = state["id"]
        row = self.connection.execute(
            "SELECT id, workspace_id, origin FROM insight WHERE id = ?", (insight_id,)
        ).fetchone()
        if row and row["workspace_id"] == workspace_id and row["origin"] == "llm":
            return insight_id
        return None

    def _verify_evidence(
        self, session_id: str, workspace_id: str, evidence: dict[str, Any]
    ) -> None:
        if evidence.get("session_id") != session_id or evidence.get("workspace_id") != workspace_id:
            raise TenantIsolationError("Evidence from another session or workspace during persistence")
        row = self.connection.execute(
            "SELECT 1 FROM message WHERE id = ? AND session_id = ?",
            (evidence.get("message_id"), session_id),
        ).fetchone()
        if row is None:
            raise ValueError("evidence message_id does not exist in the persisted session")

    def _save_insight(
        self,
        session_id: str,
        workspace_id: str,
        item: dict[str, Any],
    ) -> int:
        evidence = item["evidence"]
        item_hash = _hash(
            {
                "workspace_id": workspace_id,
                "kind": item["kind"],
                "title": item["title"],
                "body": item["body"],
                "status": item["status"],
                "confidence": item["confidence"],
                "evidence": evidence,
            }
        )
        insight_id = self._existing_insight(item_hash, workspace_id)
        if insight_id is None:
            cursor = self.connection.execute(
                "INSERT INTO insight(workspace_id, kind, title, body, status, confidence, origin) "
                "VALUES (?, ?, ?, ?, ?, ?, 'llm')",
                (
                    workspace_id,
                    item["kind"],
                    item["title"],
                    item["body"],
                    item["status"],
                    item["confidence"],
                ),
            )
            insight_id = int(cursor.lastrowid)
            self._set_state(f"enrich:insight:{item_hash}", {"id": insight_id, "workspace_id": workspace_id})
        self.connection.execute(
            "INSERT OR IGNORE INTO session_insight(insight_id, session_id, message_id, quote) "
            "VALUES (?, ?, ?, ?)",
            (insight_id, session_id, evidence["message_id"], evidence["quote"]),
        )
        return insight_id

    def _save_artifact(
        self,
        session_id: str,
        workspace_id: str,
        source: dict[str, Any],
    ) -> int:
        kinds = {
            "snippet": "snippet",
            "comando": "command",
            "config": "config",
            "sql": "sql",
            "prompt": "prompt",
            "procedimiento": "procedure",
        }
        evidence = source["evidencia"]
        artifact_hash = _hash(
            {
                "workspace_id": workspace_id,
                "kind": kinds[source["tipo"]],
                "language": source["lenguaje"],
                "title": source["titulo"],
                "body": source["contenido"],
                "evidence": evidence,
            }
        )
        row = self.connection.execute(
            "SELECT id, workspace_id FROM artifact WHERE hash = ?", (artifact_hash,)
        ).fetchone()
        if row:
            if row["workspace_id"] != workspace_id:
                raise TenantIsolationError("Hash de artifact ya asignado a otro workspace")
            artifact_id = int(row["id"])
        else:
            cursor = self.connection.execute(
                "INSERT INTO artifact(workspace_id, kind, language, title, body, hash) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    workspace_id,
                    kinds[source["tipo"]],
                    source["lenguaje"],
                    source["titulo"],
                    source["contenido"],
                    artifact_hash,
                ),
            )
            artifact_id = int(cursor.lastrowid)
        self.connection.execute(
            "INSERT OR IGNORE INTO session_artifact(artifact_id, session_id, message_id) VALUES (?, ?, ?)",
            (artifact_id, session_id, evidence["message_id"]),
        )
        return artifact_id

    def save(
        self,
        *,
        session_id: str,
        workspace_id: str,
        content_hash: str,
        cache_key: str,
        enrich_version: int,
        generation: GenerationResult,
    ) -> SaveResult:
        if generation.ficha["session_id"] != session_id or generation.ficha["workspace_id"] != workspace_id:
            raise TenantIsolationError("The card does not match the persisted session")
        model = generation.model
        requested_model = generation.requested_model or model
        with self.connection:
            if self.is_cached(
                session_id,
                cache_key=cache_key,
                content_hash=content_hash,
                model=requested_model,
                enrich_version=enrich_version,
            ):
                previous = self._state(self.session_key(session_id)) or {}
                return SaveResult(
                    "cached",
                    tuple(previous.get("insight_ids", [])),
                    tuple(previous.get("artifact_ids", [])),
                )
            session = self.connection.execute(
                "SELECT workspace_id FROM session WHERE id = ?", (session_id,)
            ).fetchone()
            if session is None or session["workspace_id"] != workspace_id:
                raise TenantIsolationError("Session does not exist or belongs to a different workspace")
            for _, item_evidence in _evidence_objects(generation.ficha):
                self._verify_evidence(session_id, workspace_id, item_evidence)
            for relation in generation.ficha.get("relacionadas", []):
                target = self.connection.execute(
                    "SELECT workspace_id FROM session WHERE id = ?", (relation["session_id"],)
                ).fetchone()
                if target is None or target["workspace_id"] != workspace_id or relation["workspace_id"] != workspace_id:
                    raise TenantIsolationError("Internal relationship does not exist or crosses tenants")
            previous = self._state(self.session_key(session_id)) or {}
            insight_ids = [
                self._save_insight(session_id, workspace_id, item)
                for item in self._insight_items(generation.ficha)
            ]
            artifact_ids = [
                self._save_artifact(session_id, workspace_id, source)
                for source in generation.ficha["reutilizable"]
            ]

            # Possessive cleanup: only IDs from a previous model run, and never
            # origin='manual', even if the auxiliary state was damaged.
            for old_id in set(previous.get("insight_ids", [])) - set(insight_ids):
                self.connection.execute(
                    "DELETE FROM session_insight WHERE insight_id = ? AND session_id = ? "
                    "AND EXISTS (SELECT 1 FROM insight i WHERE i.id = session_insight.insight_id "
                    "AND i.origin = 'llm' AND i.workspace_id = ?)",
                    (old_id, session_id, workspace_id),
                )
                self.connection.execute(
                    "DELETE FROM insight WHERE id = ? AND origin = 'llm' AND workspace_id = ? "
                    "AND NOT EXISTS (SELECT 1 FROM session_insight WHERE insight_id = ?)",
                    (old_id, workspace_id, old_id),
                )

            self.connection.execute(
                "UPDATE session SET content_hash = ?, enriched_at = ?, enrich_model = ?, "
                "enrich_version = ? WHERE id = ? AND workspace_id = ?",
                (content_hash, self.clock(), model, enrich_version, session_id, workspace_id),
            )
            self._set_state(
                self.session_key(session_id),
                {
                    "status": "done",
                    "cache_key": cache_key,
                    "content_hash": content_hash,
                    "model": model,
                    "requested_model": requested_model,
                    "enrich_version": enrich_version,
                    "insight_ids": insight_ids,
                    "artifact_ids": artifact_ids,
                    "input_tokens": generation.input_tokens,
                    "output_tokens": generation.output_tokens,
                    "cost_usd": generation.cost_usd,
                    "attempts": generation.attempts,
                    "ficha": generation.ficha,
                    "updated_at": self.clock(),
                },
            )
        return SaveResult("saved", tuple(insight_ids), tuple(artifact_ids))

    def record_run(self, summary: dict[str, Any]) -> None:
        with self.connection:
            self._set_state("enrich:last_run", summary)
