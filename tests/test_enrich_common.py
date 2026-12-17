"""Shared stdlib fixtures for the offline phase-4 tests."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from ocmem.enrich.ficha import GenerationResult


SCHEMA_PATH = Path(__file__).parent / "fixtures" / "enrich" / "schema.sql"


class MemoryFixture:
    def __init__(self, path: Path, *, seed: bool = True) -> None:
        self.path = path
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        if seed:
            self.seed_basic()

    def close(self) -> None:
        self.connection.close()

    def add_workspace(self, workspace_id: str) -> None:
        kind = "personal" if workspace_id == "personal" else "client"
        self.connection.execute(
            "INSERT INTO workspace(id, kind, name) VALUES (?, ?, ?)",
            (workspace_id, kind, workspace_id),
        )

    def add_session(
        self,
        session_id: str,
        workspace_id: str = "personal",
        *,
        title: str = "Test session",
        msg_count: int = 4,
        part_count: int = 0,
        parent_id: str | None = None,
        tenant_metodo: str = "proyecto",
        model: str = "model-a",
        content_hash: str | None = None,
    ) -> None:
        self.connection.execute(
            "INSERT INTO session(id, project_id, workspace_id, parent_id, title, source, visibility, "
            "tenant_metodo, directory, model, msg_count, part_count, content_hash, time_created, time_updated) "
            "VALUES (?, 'project-a', ?, ?, ?, 'v2', 'active', ?, ?, ?, ?, ?, ?, 1000, 2000)",
            (
                session_id,
                workspace_id,
                parent_id,
                title,
                tenant_metodo,
                f"C:/tmp/{session_id}",
                model,
                msg_count,
                part_count,
                content_hash,
            ),
        )

    def add_message(
        self,
        message_id: str,
        session_id: str,
        seq: int,
        role: str,
        text: str,
    ) -> None:
        self.connection.execute(
            "INSERT INTO message(id, session_id, seq, role, time_created, text) VALUES (?, ?, ?, ?, ?, ?)",
            (message_id, session_id, seq, role, seq * 1000, text),
        )

    def add_part(
        self,
        part_id: str,
        message_id: str,
        session_id: str,
        ordinal: int,
        kind: str,
        text: str = "",
        meta: dict | None = None,
    ) -> None:
        self.connection.execute(
            "INSERT INTO part(id, message_id, session_id, ordinal, kind, text, meta) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                part_id,
                message_id,
                session_id,
                ordinal,
                kind,
                text,
                json.dumps(meta or {}, ensure_ascii=False),
            ),
        )

    def seed_basic(self) -> None:
        for workspace in ("personal", "client:a", "client:b"):
            self.add_workspace(workspace)
        self.connection.execute(
            "INSERT INTO project(id, workspace_id, canonical, name) VALUES "
            "('project-a', 'personal', 'C:/tmp/project-a', 'Project A')"
        )
        self.add_session("ses_a", title="Fix the gallery", part_count=3)
        self.add_session("ses_same", title="Related session")
        self.add_session("ses_other", "client:a", title="Client A")
        self.add_session("ses_other_b", "client:b", title="Client B")
        self.add_message(
            "msg_u1",
            "ses_a",
            1,
            "user",
            "I need to fix the gallery without breaking variations.",
        )
        self.add_message("msg_a1", "ses_a", 2, "assistant", "I will inspect the code.")
        self.add_message(
            "msg_u2",
            "ses_a",
            3,
            "user",
            "TODO verify mobile. The main problem is solved.",
        )
        self.add_message(
            "msg_a2",
            "ses_a",
            4,
            "assistant",
            "The solution was to use a stable selector.",
        )
        self.add_part(
            "part_bash",
            "msg_a1",
            "ses_a",
            1,
            "tool",
            meta={"tool": "bash", "input": {"command": "python -m pytest"}},
        )
        self.add_part(
            "part_edit",
            "msg_a1",
            "ses_a",
            2,
            "tool",
            meta={"tool": "edit", "input": {"file_path": "src/gallery.py"}},
        )
        self.add_part(
            "part_error",
            "msg_a1",
            "ses_a",
            3,
            "text",
            "Error: the gallery ended up empty",
        )
        self.connection.commit()


def evidence(message_id: str = "msg_u1", quote: str = "I need to fix the gallery") -> dict:
    return {
        "session_id": "ses_a",
        "workspace_id": "personal",
        "message_id": message_id,
        "quote": quote,
    }


def valid_ficha() -> dict:
    base = {"evidencia": evidence(), "confianza": 0.9}
    return {
        "session_id": "ses_a",
        "workspace_id": "personal",
        "objetivo": {"texto": "Fix the gallery", **base},
        "problemas": [
            {"titulo": "Broken gallery", "detalle": "Variations were failing", **base}
        ],
        "soluciones": [
            {"titulo": "Stable selector", "detalle": "Use a data-driven selector", **base}
        ],
        "decisiones": [
            {
                "que": "Keep variations",
                "por_que": "Avoids regressions",
                "alternativas": ["Replace the whole gallery"],
                **base,
            }
        ],
        "decisiones_descartadas": [
            {"que": "Delete variations", "motivo": "Data loss", **base}
        ],
        "errores": [
            {
                "sintoma": "Empty gallery",
                "causa": "Unstable selector",
                "solucion": "Use a data-driven selector",
                **base,
            }
        ],
        "pendientes": [{"texto": "Verify mobile", "estado": "open", **base}],
        "reutilizable": [
            {
                "tipo": "snippet",
                "titulo": "Reusable selector",
                "contenido": "return root.querySelector('[data-gallery]')",
                "lenguaje": "javascript",
                **base,
            }
        ],
        "relacionadas": [],
        "confianza": 0.85,
    }


def generation_result(ficha: dict, *, model: str = "mock-offline") -> GenerationResult:
    return GenerationResult(
        ficha=ficha,
        raw_text=json.dumps(ficha, ensure_ascii=False),
        model=model,
        attempts=1,
        input_tokens=100,
        output_tokens=200,
        cost_usd=0.0,
    )
