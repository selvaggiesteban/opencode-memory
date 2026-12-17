"""Candidates and deterministic selection of a diverse pilot batch."""

from __future__ import annotations

from dataclasses import dataclass
import sqlite3
from typing import Iterable


@dataclass(frozen=True)
class SessionCandidate:
    id: str
    workspace_id: str
    title: str
    project_id: str | None
    model: str | None
    parent_id: str | None
    msg_count: int
    part_count: int
    tenant_metodo: str | None
    content_hash: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "SessionCandidate":
        return cls(
            id=str(row["id"]),
            workspace_id=str(row["workspace_id"]),
            title=str(row["title"] or ""),
            project_id=row["project_id"],
            model=row["model"],
            parent_id=row["parent_id"],
            msg_count=int(row["msg_count"] or 0),
            part_count=int(row["part_count"] or 0),
            tenant_metodo=row["tenant_metodo"],
            content_hash=row["content_hash"],
        )

    @property
    def size_bucket(self) -> str:
        if self.msg_count < 3:
            return "trivial"
        if self.msg_count <= 10:
            return "short"
        if self.msg_count <= 30:
            return "medium"
        if self.msg_count <= 100:
            return "long"
        return "very_long"

    @property
    def session_type(self) -> str:
        return "subagent" if self.parent_id else "principal"


def load_candidates(
    connection: sqlite3.Connection,
    only: Iterable[str] | None = None,
) -> list[SessionCandidate]:
    connection.row_factory = sqlite3.Row
    ids = list(dict.fromkeys(only or []))
    if ids:
        placeholders = ",".join("?" for _ in ids)
        rows = connection.execute(
            f"SELECT * FROM session WHERE id IN ({placeholders}) ORDER BY id", ids
        ).fetchall()
        found = {row["id"] for row in rows}
        missing = sorted(set(ids) - found)
        if missing:
            raise ValueError(f"Sesiones --only inexistentes: {', '.join(missing)}")
        by_id = {row["id"]: SessionCandidate.from_row(row) for row in rows}
        candidates = [by_id[session_id] for session_id in ids]
    else:
        rows = connection.execute("SELECT * FROM session ORDER BY id").fetchall()
        candidates = [SessionCandidate.from_row(row) for row in rows]
    # A session flagged for review is never enriched nor mixed into a batch.
    eligible = [candidate for candidate in candidates if candidate.tenant_metodo != "revision"]
    if ids and len(eligible) != len(candidates):
        raise ValueError("--only includes sessions under review; resolve the tenant before enriching")
    return eligible


def session_workspaces(connection: sqlite3.Connection) -> dict[str, str]:
    return {
        str(row[0]): str(row[1])
        for row in connection.execute("SELECT id, workspace_id FROM session ORDER BY id")
    }


def select_pilot(
    candidates: Iterable[SessionCandidate],
    *,
    size: int = 10,
    min_messages: int = 3,
    limit: int | None = None,
) -> list[SessionCandidate]:
    eligible = [candidate for candidate in candidates if candidate.msg_count >= min_messages]
    target = max(0, size if limit is None else min(size, limit))
    if not target or not eligible:
        return []
    remaining = sorted(eligible, key=lambda candidate: candidate.id)
    selected: list[SessionCandidate] = []

    # Guarantees personal-workspace representation when available; the rest is
    # chosen by unseen traits, without sharing content across workspaces.
    personal = [candidate for candidate in remaining if candidate.workspace_id == "personal"]
    if personal:
        first = max(personal, key=lambda candidate: (candidate.msg_count, candidate.id))
        selected.append(first)
        remaining.remove(first)

    seen_workspaces = {candidate.workspace_id for candidate in selected}
    seen_sizes = {candidate.size_bucket for candidate in selected}
    seen_models = {candidate.model for candidate in selected}
    seen_types = {candidate.session_type for candidate in selected}
    workspace_counts = {
        workspace: sum(1 for candidate in selected if candidate.workspace_id == workspace)
        for workspace in seen_workspaces
    }

    while remaining and len(selected) < target:
        def score(candidate: SessionCandidate) -> tuple[float, str]:
            value = 0.0
            value += 1000 if candidate.workspace_id not in seen_workspaces else 0
            value += 120 if candidate.size_bucket not in seen_sizes else 0
            value += 50 if candidate.model not in seen_models else 0
            value += 35 if candidate.session_type not in seen_types else 0
            value -= workspace_counts.get(candidate.workspace_id, 0) * 25
            # Desempate por mayor contexto, acotado para no dominar la diversidad.
            value += min(candidate.msg_count, 1000) / 10000
            return value, candidate.id

        chosen = max(remaining, key=score)
        selected.append(chosen)
        remaining.remove(chosen)
        seen_workspaces.add(chosen.workspace_id)
        seen_sizes.add(chosen.size_bucket)
        seen_models.add(chosen.model)
        seen_types.add(chosen.session_type)
        workspace_counts[chosen.workspace_id] = workspace_counts.get(chosen.workspace_id, 0) + 1
    return selected


def apply_only_limit(
    candidates: Iterable[SessionCandidate], limit: int | None
) -> list[SessionCandidate]:
    values = list(candidates)
    return values if limit is None else values[: max(0, limit)]
