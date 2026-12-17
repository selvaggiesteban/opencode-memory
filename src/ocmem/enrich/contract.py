"""Strict JSON contract and provenance validation without jsonschema."""

from __future__ import annotations

import json
import math
import re
from typing import Any, Mapping

from .digest import build_evidence_index


class FichaValidationError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors[:12]))


_EVIDENCE = {
    "type": "object",
    "additionalProperties": False,
    "required": ["session_id", "workspace_id", "message_id", "quote"],
    "properties": {
        "session_id": {"type": "string", "minLength": 1},
        "workspace_id": {
            "type": "string",
            "pattern": r"^(?:personal|client:[a-z0-9][a-z0-9-]*)$",
        },
        "message_id": {"type": "string", "minLength": 1},
        "quote": {"type": "string", "minLength": 3, "maxLength": 1000},
    },
}
_CONFIDENCE = {"type": "number", "minimum": 0.0, "maximum": 1.0}
_EVIDENCED_PROPERTIES = {
    "evidencia": {"$ref": "#/$defs/evidence"},
    "confianza": {"$ref": "#/$defs/confidence"},
}


def _item(required: list[str], properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": required + ["evidencia", "confianza"],
        "properties": {**properties, **_EVIDENCED_PROPERTIES},
    }


FICHA_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "session_id",
        "workspace_id",
        "objetivo",
        "problemas",
        "soluciones",
        "decisiones",
        "decisiones_descartadas",
        "errores",
        "pendientes",
        "reutilizable",
        "relacionadas",
        "confianza",
    ],
    "properties": {
        "session_id": {"type": "string", "minLength": 1},
        "workspace_id": {
            "type": "string",
            "pattern": r"^(?:personal|client:[a-z0-9][a-z0-9-]*)$",
        },
        "objetivo": _item(
            ["texto"],
            {"texto": {"type": "string", "minLength": 1, "maxLength": 2000}},
        ),
        "problemas": {
            "type": "array",
            "maxItems": 20,
            "items": _item(
                ["titulo", "detalle"],
                {
                    "titulo": {"type": "string", "minLength": 1, "maxLength": 300},
                    "detalle": {"type": "string", "minLength": 1, "maxLength": 4000},
                },
            ),
        },
        "soluciones": {
            "type": "array",
            "maxItems": 20,
            "items": _item(
                ["titulo", "detalle"],
                {
                    "titulo": {"type": "string", "minLength": 1, "maxLength": 300},
                    "detalle": {"type": "string", "minLength": 1, "maxLength": 4000},
                },
            ),
        },
        "decisiones": {
            "type": "array",
            "maxItems": 20,
            "items": _item(
                ["que", "por_que", "alternativas"],
                {
                    "que": {"type": "string", "minLength": 1, "maxLength": 500},
                    "por_que": {"type": "string", "minLength": 1, "maxLength": 3000},
                    "alternativas": {
                        "type": "array",
                        "maxItems": 10,
                        "items": {"type": "string", "minLength": 1, "maxLength": 500},
                    },
                },
            ),
        },
        "decisiones_descartadas": {
            "type": "array",
            "maxItems": 20,
            "items": _item(
                ["que", "motivo"],
                {
                    "que": {"type": "string", "minLength": 1, "maxLength": 500},
                    "motivo": {"type": "string", "minLength": 1, "maxLength": 3000},
                },
            ),
        },
        "errores": {
            "type": "array",
            "maxItems": 30,
            "items": _item(
                ["sintoma", "causa", "solucion"],
                {
                    "sintoma": {"type": "string", "minLength": 1, "maxLength": 1000},
                    "causa": {"type": "string", "minLength": 1, "maxLength": 3000},
                    "solucion": {"type": "string", "minLength": 1, "maxLength": 3000},
                },
            ),
        },
        "pendientes": {
            "type": "array",
            "maxItems": 30,
            "items": _item(
                ["texto", "estado"],
                {
                    "texto": {"type": "string", "minLength": 1, "maxLength": 2000},
                    "estado": {
                        "type": "string",
                        "enum": ["open", "in_progress", "done", "abandoned", "unknown"],
                    },
                },
            ),
        },
        "reutilizable": {
            "type": "array",
            "maxItems": 20,
            "items": _item(
                ["tipo", "titulo", "contenido", "lenguaje"],
                {
                    "tipo": {
                        "type": "string",
                        "enum": ["snippet", "comando", "config", "sql", "prompt", "procedimiento"],
                    },
                    "titulo": {"type": "string", "minLength": 1, "maxLength": 300},
                    "contenido": {"type": "string", "minLength": 1, "maxLength": 12000},
                    "lenguaje": {
                        "anyOf": [
                            {"type": "string", "minLength": 1, "maxLength": 80},
                            {"type": "null"},
                        ]
                    },
                },
            ),
        },
        "relacionadas": {
            "type": "array",
            "maxItems": 20,
            "items": _item(
                ["session_id", "workspace_id", "motivo"],
                {
                    "session_id": {"type": "string", "minLength": 1},
                    "workspace_id": {
                        "type": "string",
                        "pattern": r"^(?:personal|client:[a-z0-9][a-z0-9-]*)$",
                    },
                    "motivo": {"type": "string", "minLength": 1, "maxLength": 2000},
                },
            ),
        },
        "confianza": {"$ref": "#/$defs/confidence"},
    },
    "$defs": {"evidence": _EVIDENCE, "confidence": _CONFIDENCE},
}

SYSTEM_PROMPT = """You are a rigorous technical extractor. Answer only with a JSON object that satisfies the provided contract.
Do not invent facts. Keep the session_id and workspace_id from the digest. Every card has an objective with evidence, and each element must cite a message_id present in the digest, the same session_id, the same workspace_id and an exact literal quote.
A related item may only point to an existing session in the same workspace; never use knowledge from other tenants. If there is not enough material, return empty arrays and low confidence. Do not add properties or Markdown."""


def _resolve(schema: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    reference = schema.get("$ref")
    if not reference:
        return schema
    if not reference.startswith("#/"):
        raise ValueError(f"Unsupported reference: {reference}")
    target: Any = root
    for part in reference[2:].split("/"):
        target = target[part.replace("~1", "/").replace("~0", "~")]
    return target


def validate_schema(value: Any, schema: dict[str, Any] | None = None) -> list[str]:
    """Deliberate subset of JSON Schema used by FICHA_SCHEMA."""

    root = schema or FICHA_SCHEMA
    errors: list[str] = []

    def visit(item: Any, current: dict[str, Any], path: str) -> None:
        current = _resolve(current, root)
        if "anyOf" in current:
            alternatives = current["anyOf"]
            if not any(not validate_schema(item, alternative) for alternative in alternatives):
                errors.append(f"{path}: does not match any anyOf alternative")
            return
        expected = current.get("type")
        checks = {
            "object": lambda x: isinstance(x, dict),
            "array": lambda x: isinstance(x, list),
            "string": lambda x: isinstance(x, str),
            "number": lambda x: (
                isinstance(x, (int, float))
                and not isinstance(x, bool)
                and math.isfinite(x)
            ),
            "integer": lambda x: isinstance(x, int) and not isinstance(x, bool),
            "boolean": lambda x: isinstance(x, bool),
            "null": lambda x: x is None,
        }
        if expected in checks and not checks[expected](item):
            errors.append(f"{path}: expected {expected}")
            return
        if "enum" in current and item not in current["enum"]:
            errors.append(f"{path}: value outside enum")
        if isinstance(item, str):
            if len(item) < current.get("minLength", 0):
                errors.append(f"{path}: string too short")
            if "maxLength" in current and len(item) > current["maxLength"]:
                errors.append(f"{path}: string too long")
            if "pattern" in current and not re.search(current["pattern"], item):
                errors.append(f"{path}: does not match pattern")
        if isinstance(item, (int, float)) and not isinstance(item, bool):
            if "minimum" in current and item < current["minimum"]:
                errors.append(f"{path}: below the minimum")
            if "maximum" in current and item > current["maximum"]:
                errors.append(f"{path}: above the maximum")
        if isinstance(item, list):
            if len(item) < current.get("minItems", 0):
                errors.append(f"{path}: array too short")
            if "maxItems" in current and len(item) > current["maxItems"]:
                errors.append(f"{path}: array too long")
            if "items" in current:
                for index, child in enumerate(item):
                    visit(child, current["items"], f"{path}[{index}]")
        if isinstance(item, dict):
            properties = current.get("properties", {})
            for key in current.get("required", []):
                if key not in item:
                    errors.append(f"{path}: missing property {key}")
            if current.get("additionalProperties") is False:
                for key in item.keys() - properties.keys():
                    errors.append(f"{path}: additional property {key}")
            for key, child in item.items():
                if key in properties:
                    visit(child, properties[key], f"{path}.{key}")

    visit(value, root, "$")
    return errors


def _evidence_objects(value: Any, path: str = "$") -> list[tuple[str, dict[str, Any]]]:
    found: list[tuple[str, dict[str, Any]]] = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "evidencia" and isinstance(child, dict):
                found.append((f"{path}.{key}", child))
            elif key != "evidencia":
                found.extend(_evidence_objects(child, f"{path}.{key}"))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found.extend(_evidence_objects(child, f"{path}[{index}]"))
    return found


def validate_ficha(
    value: Any,
    digest: dict[str, Any],
    related_workspaces: Mapping[str, str],
) -> dict[str, Any]:
    errors = validate_schema(value)
    if errors:
        raise FichaValidationError(errors)
    assert isinstance(value, dict)
    session_id = digest["session_id"]
    workspace_id = digest["workspace_id"]
    if value["session_id"] != session_id:
        errors.append("$.session_id: does not match the digest")
    if value["workspace_id"] != workspace_id:
        errors.append("$.workspace_id: tenant mismatch or value different from the digest")

    evidence_index = build_evidence_index(digest)
    for path, evidence in _evidence_objects(value):
        if evidence["session_id"] != session_id or evidence["workspace_id"] != workspace_id:
            errors.append(f"{path}: evidence from another session or workspace")
            continue
        texts = evidence_index.get(evidence["message_id"])
        if not texts:
            errors.append(f"{path}: message_id does not exist or is not visible in the digest")
            continue
        quote = evidence["quote"]
        if not any(quote in text for text in texts):
            errors.append(f"{path}: the quote is not an exact substring of the cited message")

    for index, relation in enumerate(value["relacionadas"]):
        target = relation["session_id"]
        target_workspace = related_workspaces.get(target)
        if target == session_id:
            errors.append(f"$.relacionadas[{index}]: self-referential relationship is not allowed")
        elif target_workspace is None:
            errors.append(f"$.relacionadas[{index}]: related session does not exist")
        elif target_workspace != workspace_id or relation["workspace_id"] != workspace_id:
            errors.append(f"$.relacionadas[{index}]: cross-workspace relationship")
    if errors:
        raise FichaValidationError(errors)
    return value


def decode_json_object(raw: str) -> dict[str, Any]:
    """Strict JSON; only a complete fence is accepted, with no ambiguous repairs."""

    text = raw.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1)
    def reject_constant(constant: str) -> None:
        raise ValueError(f"non-finite JSON constant: {constant}")

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, item in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON property: {key}")
            result[key] = item
        return result

    value = json.loads(text, parse_constant=reject_constant, object_pairs_hook=unique_object)
    if not isinstance(value, dict):
        raise ValueError("the root response must be a JSON object")
    return value
