"""Mandatory local redaction.

The project adapter is optional. When ``ocmem.redact`` exists it is used as a
first pass; this module's implementation always runs afterwards and re-checks
the text before handing it to a provider.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import importlib
import re
from typing import Any, Callable


class SecretLeakError(RuntimeError):
    """Potentially secret material was detected after redaction."""


@dataclass
class RedactionResult:
    text: str
    events: list[dict[str, str]] = field(default_factory=list)
    adapter_warning: str | None = None


def _placeholder(secret: str) -> str:
    digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()
    return f"«SECRETO:{digest[:8]}»"


def _event(pattern: str, secret: str) -> dict[str, str]:
    return {
        "pattern": pattern,
        "sha256": hashlib.sha256(secret.encode("utf-8")).hexdigest(),
    }


# El orden importa: primero bloques/URLs completos y luego credenciales sueltas.
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key",
        re.compile(
            r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----.*?"
            r"-----END (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----",
            re.DOTALL,
        ),
    ),
    (
        "connection_url",
        re.compile(r"\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis)://[^\s/'\"<>]+:[^\s@/'\"<>]+@[^\s'\"<>]+", re.IGNORECASE),
    ),
    (
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    ),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("openai_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{8,}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    (
        "bearer",
        re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=-]{12,})"),
    ),
    (
        "credential_assignment",
        re.compile(
            r"(?i)\b((?:[A-Z0-9]+_)*(?:password|passwd|pwd|credential|api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|secret(?:[_-]?access)?[_-]?key|secret|token))"
            r"(\\?[\"']?\s*[:=]\s*)([\"']?)([^\s,\"';<>«»]{4,})"
        ),
    ),
)


def _local_redact(text: str) -> RedactionResult:
    events: list[dict[str, str]] = []
    clean = text
    for name, pattern in _PATTERNS:
        def replace(match: re.Match[str], *, _name: str = name) -> str:
            secret = match.group(0)
            events.append(_event(_name, secret))
            token = _placeholder(secret)
            if _name == "bearer":
                return match.group(1) + token
            if _name == "credential_assignment":
                return match.group(1) + match.group(2) + match.group(3) + token
            return token

        clean = pattern.sub(replace, clean)
    return RedactionResult(clean, events)


def _extract_adapter_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (tuple, list)) and value and isinstance(value[0], str):
        return value[0]
    if isinstance(value, dict):
        for key in ("text", "redacted", "texto"):
            if isinstance(value.get(key), str):
                return value[key]
    if hasattr(value, "text") and isinstance(value.text, str):
        return value.text
    raise TypeError("the redaction adapter did not return recognizable text")


def _apply_project_adapter(text: str) -> str:
    module = importlib.import_module("ocmem.redact")
    function: Callable[[str], Any] | None = None
    for name in ("redact_text", "redact", "redact_secrets"):
        candidate = getattr(module, name, None)
        if callable(candidate):
            function = candidate
            break
    if function is None:
        raise TypeError("ocmem.redact no expone redact_text/redact/redact_secrets")
    return _extract_adapter_text(function(text))


class SecretRedactor:
    """Defensive adapter plus local fallback, both without network egress."""

    def __init__(self, use_project_adapter: bool = True) -> None:
        self.use_project_adapter = use_project_adapter
        self.adapter_warning: str | None = None

    def redact(self, text: str | None) -> RedactionResult:
        if not text:
            return RedactionResult(text or "")
        original = str(text)
        candidate = original
        adapter_warning = None
        if self.use_project_adapter:
            try:
                candidate = _apply_project_adapter(candidate)
            except (ImportError, AttributeError, TypeError, ValueError) as exc:
                # A module developed in parallel must not break the local barrier.
                adapter_warning = f"local redaction fallback: {type(exc).__name__}: {exc}"
                self.adapter_warning = adapter_warning
        result = _local_redact(candidate)
        result.adapter_warning = adapter_warning
        leaked = find_potential_secret(result.text)
        if leaked is not None:
            # No devolvemos el secreto en el mensaje de error ni en logs.
            raise SecretLeakError(f"local redaction left pattern {leaked!r} unresolved")
        return result

    def assert_safe(self, text: str) -> None:
        leaked = find_potential_secret(text)
        if leaked is not None:
            raise SecretLeakError(f"request blocked: pattern {leaked!r} was not redacted")


def find_potential_secret(text: str) -> str | None:
    for name, pattern in _PATTERNS:
        if pattern.search(text):
            return name
    return None


def redact_text(text: str, *, use_project_adapter: bool = False) -> RedactionResult:
    """Small API for consumers that do not need to keep the adapter."""

    return SecretRedactor(use_project_adapter=use_project_adapter).redact(text)
