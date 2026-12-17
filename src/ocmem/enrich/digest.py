"""Bounded per-session digest built from the canonical phase-2 tables."""

from __future__ import annotations

from collections.abc import Iterator
import hashlib
import json
import re
import sqlite3
import unicodedata
from typing import Any

from .config import DigestConfig
from .redaction import SecretRedactor


_ERROR_RE = re.compile(
    r"(?:\bError\b|\bException\b|Traceback|\bfailed\b|\bfailure\b|EADDRINUSE|SQLITE_BUSY|"
    r"\bFATAL\b|\bTraceback \(most recent call last\))",
    re.IGNORECASE,
)
_TODO_RE = re.compile(r"(?:\bTODO\b|\bFIXME\b|\bPENDIENTE\b)", re.IGNORECASE)
_PATH_KEYS = ("path", "file_path", "filePath", "filename", "file")


def estimate_tokens(value: Any) -> int:
    """Conservative, deterministic estimate (UTF-8 / 4), with no external tokenizer."""

    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return max(1, (len(value.encode("utf-8")) + 3) // 4)


def _clip(text: str, max_tokens: int) -> tuple[str, bool]:
    max_bytes = max(16, max_tokens * 4)
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    suffix = "…[truncado]"
    budget = max(1, max_bytes - len(suffix.encode("utf-8")))
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if len(text[:middle].encode("utf-8")) <= budget:
            low = middle
        else:
            high = middle - 1
    return text[:low].rstrip() + suffix, True


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _json_compact(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _parse_meta(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {"input": value}
    except (json.JSONDecodeError, TypeError):
        return {"input": str(raw)}


def _walk_strings(value: Any, path: str = "") -> Iterator[tuple[str, str, dict[str, Any] | None]]:
    """Produce text fields and their container entry for final trimming."""

    if isinstance(value, dict):
        for key, item in value.items():
            child_path = f"{path}.{key}" if path else key
            if isinstance(item, str) and key in {"text", "input", "command", "quote"}:
                yield child_path, item, value
            else:
                yield from _walk_strings(item, child_path)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _walk_strings(item, f"{path}.{index}")


def build_evidence_index(digest: dict[str, Any]) -> dict[str, tuple[str, ...]]:
    """Only text actually visible in the digest may back a citation."""

    evidence: dict[str, list[str]] = {}
    sections = (
        "user_prompts",
        "assistant_last",
        "latest_messages",
        "tools",
        "files",
        "commands",
        "errors",
        "todos",
    )
    text_keys = ("text", "input", "path", "command")
    for section in sections:
        for entry in digest.get(section, []):
            message_id = entry.get("message_id")
            if not isinstance(message_id, str) or not message_id:
                continue
            target = evidence.setdefault(message_id, [])
            for key in text_keys:
                text = entry.get(key)
                if isinstance(text, str) and text:
                    target.append(text)
    return {key: tuple(values) for key, values in evidence.items()}


def compute_session_content_hash(connection: sqlite3.Connection, session_id: str) -> str:
    """Fallback hash used when phase 2 has not completed ``session.content_hash`` yet."""

    session = connection.execute(
        "SELECT title FROM session WHERE id = ?", (session_id,)
    ).fetchone()
    if session is None:
        raise KeyError(f"Session does not exist: {session_id}")
    messages = connection.execute(
        "SELECT id, role, seq, text FROM message WHERE session_id = ? ORDER BY seq, id",
        (session_id,),
    ).fetchall()
    parts = connection.execute(
        "SELECT id, message_id, ordinal, kind, text, meta FROM part "
        "WHERE session_id = ? ORDER BY ordinal, id",
        (session_id,),
    ).fetchall()

    def normalize(value: Any) -> Any:
        if isinstance(value, str):
            return unicodedata.normalize("NFC", value.replace("\r\n", "\n").replace("\r", "\n"))
        if isinstance(value, (list, tuple)):
            return [normalize(item) for item in value]
        return value

    payload = {
        "title": normalize(session[0]),
        "messages": [normalize(tuple(row)) for row in messages],
        "parts": [normalize(tuple(row)) for row in parts],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class DigestBuilder:
    def __init__(
        self,
        connection: sqlite3.Connection,
        config: DigestConfig | None = None,
        redactor: SecretRedactor | None = None,
    ) -> None:
        self.connection = connection
        self.connection.row_factory = sqlite3.Row
        self.config = config or DigestConfig()
        if self.config.max_tokens < 256:
            raise ValueError("digest.max_tokens debe ser >= 256 para conservar metadatos y evidencia")
        self.redactor = redactor or SecretRedactor(use_project_adapter=False)
        self.last_redactions: list[dict[str, str]] = []

    def _clean(self, text: Any, message_id: str | None = None) -> str:
        result = self.redactor.redact("" if text is None else str(text))
        for event in result.events:
            self.last_redactions.append({**event, "message_id": message_id or ""})
        return result.text

    def _entry_text(self, message: sqlite3.Row, part_texts: dict[str, list[str]]) -> str:
        own = message["text"] or ""
        if own.strip():
            return own
        return "\n".join(part_texts.get(message["id"], []))

    def build(self, session_id: str) -> dict[str, Any]:
        self.last_redactions = []
        session = self.connection.execute(
            "SELECT * FROM session WHERE id = ?", (session_id,)
        ).fetchone()
        if session is None:
            raise KeyError(f"Session does not exist: {session_id}")
        workspace_id = str(session["workspace_id"])
        project = None
        if session["project_id"]:
            project = self.connection.execute(
                "SELECT id, name, canonical FROM project WHERE id = ?",
                (session["project_id"],),
            ).fetchone()
        messages = self.connection.execute(
            "SELECT id, session_id, seq, role, time_created, text FROM message "
            "WHERE session_id = ? ORDER BY seq, id",
            (session_id,),
        ).fetchall()
        parts = self.connection.execute(
            "SELECT id, message_id, session_id, ordinal, kind, call_id, text, meta FROM part "
            "WHERE session_id = ? ORDER BY ordinal, id",
            (session_id,),
        ).fetchall()

        clean_messages: dict[str, str] = {}
        clean_parts: list[dict[str, Any]] = []
        part_texts: dict[str, list[str]] = {}
        for part in parts:
            text = self._clean(part["text"] or "", part["message_id"])
            meta = _parse_meta(part["meta"])
            item = {"row": part, "text": text, "meta": meta}
            clean_parts.append(item)
            if part["kind"] == "text" and text:
                part_texts.setdefault(part["message_id"], []).append(text)
        for message in messages:
            clean_messages[message["id"]] = self._clean(message["text"] or "", message["id"])

        def message_text(message: sqlite3.Row) -> str:
            own = clean_messages.get(message["id"], "")
            if own.strip():
                return own
            return "\n".join(part_texts.get(message["id"], []))

        warnings: list[str] = []
        if not messages:
            warnings.append(
                "Phase 2 incomplete: the canonical message table is empty for this session; "
                "no se dispone de evidencia message_id y no debe llamarse al LLM."
            )
        if not parts:
            warnings.append(
                "Phase 2 incomplete or missing parts: the canonical part table is empty; "
                "se omiten herramientas, archivos y errores exclusivos de part."
            )
        declared_messages = int(session["msg_count"] or 0)
        if messages and declared_messages and len(messages) != declared_messages:
            warnings.append(
                f"Conteo degradado: session.msg_count={declared_messages}, "
                f"pero message contiene {len(messages)} filas."
            )

        title, _ = _clip(self._clean(session["title"] or ""), 100)
        project_name = ""
        project_canonical = ""
        if project is not None:
            project_name = self._clean(project["name"] or "")
            project_canonical = self._clean(project["canonical"] or "")
        content_hash = session["content_hash"] or compute_session_content_hash(self.connection, session_id)
        digest: dict[str, Any] = {
            "schema_version": 1,
            "session_id": session_id,
            "workspace_id": workspace_id,
            "content_hash": content_hash,
            "status": "degraded" if warnings else "ok",
            "warnings": warnings,
            "session": {
                "title": title,
                "project_id": session["project_id"],
                "project": project_name,
                "project_canonical": project_canonical,
                "directory": self._clean(session["directory"] or ""),
                "time_created": session["time_created"],
                "time_updated": session["time_updated"],
                "model": session["model"],
                "agent": session["agent"],
                "cost": session["cost"] or 0,
                "parent_id": session["parent_id"],
                "msg_count": declared_messages,
                "part_count": int(session["part_count"] or 0),
            },
            "user_prompts": [],
            "assistant_last": [],
            "latest_messages": [],
            "tools": [],
            "files": [],
            "commands": [],
            "errors": [],
            "todos": [],
            "children": [],
            "redaction_count": len(self.last_redactions),
        }

        users = [message for message in messages if message["role"] == "user" and message_text(message).strip()]
        for index, message in enumerate(users[: self.config.max_user_prompts]):
            full_text = message_text(message)
            cap = self.config.first_prompt_tokens if index == 0 else self.config.user_prompt_tokens
            text, truncated = _clip(full_text, cap)
            digest["user_prompts"].append(
                {
                    "message_id": message["id"],
                    "seq": message["seq"],
                    "text": text,
                    "truncated": truncated,
                }
            )
        if len(users) > self.config.max_user_prompts:
            digest["warnings"].append(f"Se limitaron prompts de usuario a {self.config.max_user_prompts}.")

        assistants = [
            message
            for message in messages
            if message["role"] == "assistant" and message_text(message).strip()
        ]
        for message in assistants[-3:]:
            text, truncated = _clip(message_text(message), self.config.assistant_message_tokens)
            digest["assistant_last"].append(
                {
                    "message_id": message["id"],
                    "seq": message["seq"],
                    "role": "assistant",
                    "text": text,
                    "truncated": truncated,
                }
            )

        recent = [message for message in messages if message_text(message).strip()]
        for message in recent[-self.config.max_latest_messages :]:
            text, truncated = _clip(message_text(message), self.config.latest_message_tokens)
            digest["latest_messages"].append(
                {
                    "message_id": message["id"],
                    "seq": message["seq"],
                    "role": message["role"],
                    "text": text,
                    "truncated": truncated,
                }
            )

        seen_files: set[str] = set()
        seen_errors: set[tuple[str, str]] = set()
        seen_todos: set[tuple[str, str]] = set()

        def collect_lines(message_id: str, text: str, part_id: str | None = None) -> None:
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if _ERROR_RE.search(line) and len(digest["errors"]) < self.config.max_errors:
                    key = (message_id, line)
                    if key not in seen_errors:
                        clipped, truncated = _clip(line, self.config.error_tokens)
                        entry = {
                            "message_id": message_id,
                            "text": clipped,
                            "truncated": truncated,
                        }
                        if part_id:
                            entry["part_id"] = part_id
                        digest["errors"].append(entry)
                        seen_errors.add(key)
                if _TODO_RE.search(line) and len(digest["todos"]) < 30:
                    key = (message_id, line)
                    if key not in seen_todos:
                        clipped, truncated = _clip(line, self.config.user_prompt_tokens)
                        entry = {
                            "message_id": message_id,
                            "text": clipped,
                            "status": "unknown",
                            "truncated": truncated,
                        }
                        if part_id:
                            entry["part_id"] = part_id
                        digest["todos"].append(entry)
                        seen_todos.add(key)

        for message in messages:
            collect_lines(message["id"], message_text(message))

        for item in clean_parts:
            part = item["row"]
            meta = item["meta"]
            text = item["text"]
            message_id = part["message_id"]
            collect_lines(message_id, text, part["id"])
            tool_name = meta.get("tool") or meta.get("name")
            if part["kind"] != "tool" and not tool_name:
                continue
            tool_name = self._clean(tool_name or part["kind"] or "tool", message_id)
            raw_input = meta.get("input", meta.get("args", meta.get("command", "")))
            input_text = _one_line(self._clean(_json_compact(raw_input), message_id))
            input_text, input_truncated = _clip(input_text, self.config.tool_input_tokens)
            if len(digest["tools"]) < self.config.max_tools:
                digest["tools"].append(
                    {
                        "message_id": message_id,
                        "part_id": part["id"],
                        "name": tool_name,
                        "input": input_text,
                        "status": self._clean(meta.get("status") or meta.get("state") or "unknown", message_id),
                        "truncated": input_truncated,
                    }
                )

            input_map = raw_input if isinstance(raw_input, dict) else {}
            raw_path = next((meta[key] for key in _PATH_KEYS if meta.get(key)), None)
            if raw_path is None:
                raw_path = next((input_map[key] for key in _PATH_KEYS if input_map.get(key)), None)
            if raw_path and len(digest["files"]) < self.config.max_files:
                path = self._clean(str(raw_path), message_id)
                if path not in seen_files:
                    digest["files"].append(
                        {"message_id": message_id, "part_id": part["id"], "path": path}
                    )
                    seen_files.add(path)

            if tool_name.lower() in {"bash", "shell", "sh", "terminal", "powershell"}:
                raw_command = input_map.get("command") if input_map else raw_input
                if raw_command:
                    command = _one_line(self._clean(str(raw_command), message_id))
                    command, truncated = _clip(command, self.config.tool_input_tokens)
                    digest["commands"].append(
                        {
                            "message_id": message_id,
                            "part_id": part["id"],
                            "command": command,
                            "truncated": truncated,
                        }
                    )

        children = self.connection.execute(
            "SELECT id, title FROM session WHERE parent_id = ? AND workspace_id = ? ORDER BY id",
            (session_id, workspace_id),
        ).fetchall()
        for child in children[: self.config.max_children]:
            child_title, _ = _clip(self._clean(child["title"] or ""), 50)
            digest["children"].append({"session_id": child["id"], "title": child_title})

        digest["redaction_count"] = len(self.last_redactions)
        digest["budget"] = {
            "max_tokens": self.config.max_tokens,
            # Reserve the largest possible number of digits up front so that
            # updating the estimate can never exceed the budget.
            "estimated_tokens": self.config.max_tokens,
            "omitted": {},
            "truncated_for_budget": False,
        }
        self._enforce_budget(digest)
        return digest

    def _enforce_budget(self, digest: dict[str, Any]) -> None:
        # Primero se sacrifican duplicados/metadatos opcionales; se conserva al
        # except the first prompt, so verifiable evidence always exists.
        drop_order = (
            "children",
            "latest_messages",
            "files",
            "commands",
            "tools",
            "assistant_last",
            "todos",
            "errors",
            "user_prompts",
        )
        while estimate_tokens(digest) > self.config.max_tokens:
            dropped = False
            for section in drop_order:
                entries = digest[section]
                minimum = 1 if section == "user_prompts" and entries else 0
                if section == "assistant_last" and not digest["user_prompts"] and entries:
                    minimum = 1
                if section == "latest_messages" and not digest["user_prompts"] and not digest["assistant_last"] and entries:
                    minimum = 1
                if len(entries) > minimum:
                    entries.pop()  # estable: se omite el elemento menos reciente/prioritario final
                    omitted = digest["budget"]["omitted"]
                    omitted[section] = omitted.get(section, 0) + 1
                    dropped = True
                    break
            if dropped:
                continue

            candidates = sorted(
                _walk_strings(digest), key=lambda item: (len(item[1]), item[0]), reverse=True
            )
            shrunk = False
            for _, text, container in candidates:
                if container is None or len(text) <= 48:
                    continue
                new_text, _ = _clip(text, max(8, estimate_tokens(text) * 3 // 4))
                if new_text != text:
                    for key, value in list(container.items()):
                        if value == text:
                            container[key] = new_text
                            container["truncated"] = True
                            digest["budget"]["truncated_for_budget"] = True
                            shrunk = True
                            break
                if shrunk:
                    break
            if not shrunk:
                raise ValueError(
                    f"El presupuesto de {self.config.max_tokens} tokens no admite "
                    "the minimum digest metadata"
                )
        digest["budget"]["estimated_tokens"] = estimate_tokens(digest)


def digest_as_prompt(digest: dict[str, Any]) -> str:
    return json.dumps(digest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
