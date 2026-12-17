"""Normalization of V2 source sessions into canonical rows.

``session_message.data.content`` and ``session_part`` are alternative sources in
a real snapshot: a message with embedded content usually has no rows in
``session_part``. This module uses the embedded content when present and the V2
parts otherwise; when an installation has both, it merges them by ordinal without
duplicating. This also preserves embedded blocks that an extraction based only on
``session_part`` would miss.

text/reasoning parts have no ID in V2. They receive the stable ID
``<message_id>:part:<ordinal>``; existing IDs (usually tool calls) are preserved.
Full message metadata is stored by the pipeline in ``ingest_state`` under the key
``extract:v1:message:<session_id>:<message_id>``. Every part also carries a
``meta.message`` summary with model/tokens/finish.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import unicodedata
from typing import Any, Iterable

from ocmem.redact import Redactor, RedactionEvent, canonical_json

EXTRACT_VERSION = "v2-embedded-1"
MESSAGE_META_PREFIX = "extract:v1:message:"
SOURCE_STATE_PREFIX = "extract:v1:source:"


@dataclass(slots=True)
class MessageRow:
    id: str
    session_id: str
    seq: int
    role: str
    time_created: int | None
    text: str
    meta: dict[str, Any]


@dataclass(slots=True)
class PartRow:
    id: str
    message_id: str
    session_id: str
    ordinal: int
    kind: str
    call_id: str | None
    text: str
    meta: dict[str, Any]


@dataclass(slots=True)
class SessionExtraction:
    session_id: str
    title: str | None
    content_hash: str
    messages: list[MessageRow] = field(default_factory=list)
    parts: list[PartRow] = field(default_factory=list)
    redactions: list[tuple[str | None, RedactionEvent]] = field(default_factory=list)
    embedded_parts: int = 0
    source_parts: int = 0

    @property
    def message_meta_items(self) -> list[tuple[str, str, int | None]]:
        return [
            (
                f"{MESSAGE_META_PREFIX}{self.session_id}:{message.id}",
                canonical_json(message.meta),
                message.time_created,
            )
            for message in self.messages
        ]


def normalize_text(value: str) -> str:
    """Normalize only line breaks and Unicode composition; text is never truncated."""

    return unicodedata.normalize("NFC", value.replace("\r\n", "\n").replace("\r", "\n"))


def parse_json(raw: Any) -> Any:
    if isinstance(raw, (dict, list, int, float, bool)) or raw is None:
        return raw
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        # The real source holds valid JSON; keeping a defective value as text
        # avoids losses in fixtures or future versions.
        return {"_unparsed": str(raw)}


def text_from(value: Any) -> str:
    """Extract text from V2 shapes without inventing content for opaque objects."""

    if isinstance(value, str):
        return normalize_text(value)
    if isinstance(value, list):
        return "\n".join(piece for item in value if (piece := text_from(item)) != "")
    if isinstance(value, dict):
        for key in ("text", "summary"):
            if isinstance(value.get(key), str):
                return normalize_text(value[key])
        for key in ("content", "output"):
            if key in value:
                return text_from(value[key])
    return ""


def message_text(data: dict[str, Any]) -> str:
    for key in ("text", "summary"):
        if isinstance(data.get(key), str):
            return normalize_text(data[key])
    content = data.get("content")
    if isinstance(content, str):
        return normalize_text(content)
    if isinstance(content, list):
        # Tool output lives in part; text and reasoning also remain available as
        # aggregated message text for searches and digests.
        pieces = [
            text_from(item)
            for item in content
            if not isinstance(item, dict) or item.get("type") in (None, "text", "reasoning")
        ]
        return "\n".join(piece for piece in pieces if piece != "")
    return ""


def message_metadata(data: dict[str, Any]) -> dict[str, Any]:
    """Preserve metadata and avoid duplicating the already normalized body."""

    return {key: value for key, value in data.items() if key not in {"content", "text", "summary"}}


def _message_brief(meta: dict[str, Any]) -> dict[str, Any]:
    return {key: meta[key] for key in ("agent", "model", "tokens", "finish", "cost") if key in meta}


def _merge_embedded_and_source(embedded: Any, source: Any) -> Any:
    if not isinstance(embedded, dict) or not isinstance(source, dict):
        return source if source is not None else embedded
    merged = dict(embedded)
    for key, value in source.items():
        if key == "state" and isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged


def _tool_meta(data: dict[str, Any]) -> tuple[dict[str, Any], str]:
    state = data.get("state") if isinstance(data.get("state"), dict) else {}
    meta = {
        key: value
        for key, value in data.items()
        if key not in {"type", "text", "id", "name", "state", "callID", "callId", "call_id"}
    }
    tool = data.get("name") or data.get("tool")
    if tool is not None:
        meta["tool"] = tool
    if "input" in state:
        meta["input"] = state["input"]
    elif "input" in data:
        meta["input"] = data["input"]
    output = None
    for container in (state, data):
        for key in ("content", "output", "text"):
            if key in container:
                output = container[key]
                break
        if output is not None:
            break
    if output is not None:
        meta["output"] = output
    if "status" in state:
        meta["status"] = state["status"]
    elif "status" in data:
        meta["status"] = data["status"]
    state_rest = {
        key: value
        for key, value in state.items()
        if key not in {"input", "content", "output", "text", "status"}
    }
    if state_rest:
        meta["state"] = state_rest
    text = text_from(state) or text_from(output) or text_from(data)
    if not text:
        for container in (state, data):
            if isinstance(container.get("error"), str):
                text = normalize_text(container["error"])
                break
    return meta, text


def _part_meta_and_text(data: Any, kind: str) -> tuple[dict[str, Any], str]:
    if isinstance(data, dict) and (kind == "tool" or "state" in data or "name" in data):
        return _tool_meta(data)
    if isinstance(data, dict):
        meta = {key: value for key, value in data.items() if key not in {"type", "text", "id", "callID", "callId", "call_id"}}
        return meta, text_from(data)
    return {"source": data}, text_from(data)


def _part_id(message_id: str, ordinal: int, data: Any) -> str:
    if isinstance(data, dict) and isinstance(data.get("id"), str) and data["id"]:
        return data["id"]
    return f"{message_id}:part:{ordinal}"


def _call_id(data: Any, source_call_id: Any, kind: str) -> str | None:
    if source_call_id is not None:
        return str(source_call_id)
    if isinstance(data, dict):
        for key in ("call_id", "callID", "callId"):
            if data.get(key) is not None:
                return str(data[key])
        if kind == "tool" and data.get("id") is not None:
            return str(data["id"])
    return None


def _hash_session(title: str | None, messages: list[MessageRow], parts: list[PartRow]) -> str:
    # JSON with implicit length framing avoids ambiguity from concatenation.
    # IDs and ordering make the hash stable and session-specific.
    payload = {
        "version": EXTRACT_VERSION,
        "title": title,
        "messages": [
            {
                "id": message.id,
                "seq": message.seq,
                "role": message.role,
                "text": message.text,
                "meta": message.meta,
            }
            for message in messages
        ],
        "parts": [
            {
                "id": part.id,
                "message_id": part.message_id,
                "ordinal": part.ordinal,
                "kind": part.kind,
                "call_id": part.call_id,
                "text": part.text,
                "meta": part.meta,
            }
            for part in parts
        ],
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def extract_session(
    *,
    session_id: str,
    title: str | None,
    source_messages: Iterable[Any],
    source_parts: Iterable[Any],
    redactor: Redactor | None = None,
) -> SessionExtraction:
    """Transform and redact a whole session before anything is written.

    Las filas pueden ser ``sqlite3.Row``, dicts o tuplas con los nombres usados
    by the pipeline. All redaction happens in memory, before persisting.
    """

    redactor = redactor or Redactor()
    events: list[tuple[str | None, RedactionEvent]] = []

    def clean_text(value: str, message_id: str | None) -> str:
        result = redactor.redact_text(value)
        events.extend((message_id, event) for event in result.events)
        return result.text

    def clean_json(value: Any, message_id: str | None) -> Any:
        result = redactor.redact_json(value)
        events.extend((message_id, event) for event in result.events)
        return result.value

    clean_title = clean_text(normalize_text(title), None) if title is not None else None
    parts_by_message: dict[str, list[dict[str, Any]]] = {}
    source_part_count = 0
    for row in source_parts:
        item = dict(row)
        parts_by_message.setdefault(str(item["message_id"]), []).append(item)
        source_part_count += 1

    messages: list[MessageRow] = []
    parts: list[PartRow] = []
    embedded_part_count = 0
    seen_part_ids: set[str] = set()

    for raw_message in source_messages:
        row = dict(raw_message)
        message_id = str(row["id"])
        if str(row["session_id"]) != session_id:
            raise ValueError(f"mensaje {message_id}: session_id inconsistente")
        data = parse_json(row.get("data"))
        if not isinstance(data, dict):
            data = {"text": text_from(data), "source": data}
        role = str(data.get("role") or row.get("type") or "unknown")
        clean_meta = clean_json(message_metadata(data), message_id)
        clean_body = clean_text(message_text(data), message_id)
        message = MessageRow(
            id=message_id,
            session_id=session_id,
            seq=int(row.get("seq") or 0),
            role=role,
            time_created=row.get("time_created"),
            text=clean_body,
            meta=clean_meta,
        )
        messages.append(message)

        source_for_message = sorted(parts_by_message.get(message_id, []), key=lambda item: int(item.get("ordinal") or 0))
        source_by_ordinal = {int(item.get("ordinal") or 0): item for item in source_for_message}
        embedded = data.get("content") if isinstance(data.get("content"), list) and data.get("content") else None
        candidates: list[tuple[int, Any, dict[str, Any] | None, str]] = []
        if embedded is not None:
            embedded_part_count += len(embedded)
            for ordinal, embedded_item in enumerate(embedded):
                source_item = source_by_ordinal.get(ordinal)
                if source_item is None:
                    candidates.append((ordinal, embedded_item, None, "embedded"))
                else:
                    source_data = parse_json(source_item.get("data"))
                    candidates.append((ordinal, _merge_embedded_and_source(embedded_item, source_data), source_item, "merged"))
            for ordinal, source_item in source_by_ordinal.items():
                if ordinal >= len(embedded):
                    candidates.append((ordinal, parse_json(source_item.get("data")), source_item, "session_part"))
        else:
            candidates = [
                (int(item.get("ordinal") or 0), parse_json(item.get("data")), item, "session_part")
                for item in source_for_message
            ]

        for ordinal, part_data, source_item, origin in sorted(candidates, key=lambda item: item[0]):
            if isinstance(part_data, dict):
                kind = str(part_data.get("type") or (source_item or {}).get("type") or "text")
            else:
                kind = str((source_item or {}).get("type") or "text")
            part_id = _part_id(message_id, ordinal, part_data)
            if part_id in seen_part_ids:
                raise ValueError(f"duplicate part ID in session {session_id}: {part_id}")
            seen_part_ids.add(part_id)
            meta, text = _part_meta_and_text(part_data, kind)
            meta["origin"] = origin
            if source_item is not None:
                meta["time_created"] = source_item.get("time_created")
                meta["time_updated"] = source_item.get("time_updated")
            brief = _message_brief(clean_meta)
            if brief:
                meta["message"] = brief
            clean_part_meta = clean_json(meta, message_id)
            clean_part_text = clean_text(normalize_text(text), message_id)
            part = PartRow(
                id=part_id,
                message_id=message_id,
                session_id=session_id,
                ordinal=ordinal,
                kind=kind,
                call_id=_call_id(part_data, (source_item or {}).get("call_id"), kind),
                text=clean_part_text,
                meta=clean_part_meta,
            )
            parts.append(part)

    messages.sort(key=lambda message: (message.seq, message.id))
    parts.sort(key=lambda part: (part.message_id, part.ordinal, part.id))
    # Las partes se ordenan por seq del mensaje para que el hash y las inserciones
    # reflect conversational order, not the lexicographic order of msg_*.
    message_order = {message.id: index for index, message in enumerate(messages)}
    parts.sort(key=lambda part: (message_order[part.message_id], part.ordinal, part.id))
    content_hash = _hash_session(clean_title, messages, parts)
    return SessionExtraction(
        session_id=session_id,
        title=clean_title,
        content_hash=content_hash,
        messages=messages,
        parts=parts,
        redactions=events,
        embedded_parts=embedded_part_count,
        source_parts=source_part_count,
    )
