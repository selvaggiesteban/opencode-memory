"""Deterministic secret redaction with no external dependencies.

The main API is :class:`Redactor`: ``redact_text`` for free-form text and
``redact_json`` for JSON values. Each secret is replaced with
``«SECRETO:xxxxxxxx»``, where ``xxxxxxxx`` is the first eight characters of the
original value's SHA-256 hash. The original value is never included in
:class:`RedactionEvent`, logs, or exceptions.

Patterns (deliberately conservative to avoid false positives):

* keys with known prefixes: OpenAI (``sk-``), NVIDIA (``nvapi-``), GitHub
  (``ghp_``, ``gho_``, ``ghu_``, ``ghs_``, ``ghr_``, ``github_pat_``), Slack
  (``xox[baprs]-``), Google (``AIza``), Cloudflare (``cfut_``), and npm (``npm_``);
* AWS ``AKIA``/``ASIA`` identifiers of exactly 20 characters;
* three-segment JWTs, ``Bearer``/``Basic`` tokens, and private PEM blocks;
* JSON/YAML/.env/CLI assignments whose names are actually sensitive
  (``password``, ``secret``, ``token``, ``api_key``, etc.; not ``tokenizer``);
* credentials in URLs (``scheme://username:password@host``) and therefore
  PostgreSQL/MySQL/MongoDB/Redis connection strings. ``Password=...;`` covers ADO/SQL.

Sensitive dictionary keys are redacted even when the value is short or numeric.
Free-form text requires a reasonable length for prefixed keys; a word such as
"secret" without an assignment is left untouched. Existing redaction
placeholders are recognized and are not processed again.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Callable, Iterable

PLACEHOLDER_PREFIX = "«SECRETO:"
PLACEHOLDER_SUFFIX = "»"
PLACEHOLDER_RE = re.compile(r"«SECRETO:[0-9a-f]{8}»")


@dataclass(frozen=True, slots=True)
class RedactionEvent:
    """Safe audit record for a replacement; never contains the secret."""

    pattern: str
    sha256: str

    @property
    def sha8(self) -> str:
        return self.sha256[:8]

    @property
    def placeholder(self) -> str:
        return f"{PLACEHOLDER_PREFIX}{self.sha8}{PLACEHOLDER_SUFFIX}"


@dataclass(frozen=True, slots=True)
class RedactionResult:
    text: str
    events: tuple[RedactionEvent, ...]


@dataclass(frozen=True, slots=True)
class JSONRedactionResult:
    value: Any
    events: tuple[RedactionEvent, ...]


@dataclass(frozen=True, slots=True)
class _TextPattern:
    name: str
    regex: re.Pattern[str]
    group: str | int | None = None


def _compile(pattern: str, flags: int = re.IGNORECASE) -> re.Pattern[str]:
    return re.compile(pattern, flags)


# Order matters: unambiguous secret formats first, then contextual patterns.
# Groups preserve text such as "Bearer " or "https://...@" while redacting only
# the confidential portion. Boundaries prevent matches inside identifiers.
_TEXT_PATTERNS: tuple[_TextPattern, ...] = (
    _TextPattern(
        "private_key_pem",
        _compile(
            r"-----BEGIN (?:[A-Z0-9 ]*PRIVATE KEY)-----[\s\S]*?"
            r"-----END (?:[A-Z0-9 ]*PRIVATE KEY)-----"
        ),
    ),
    _TextPattern("github_pat", _compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}")),
    _TextPattern("github_token", _compile(r"(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{20,}")),
    _TextPattern("openai_key", _compile(r"(?<![A-Za-z0-9_])sk-(?:proj-)?[A-Za-z0-9_-]{16,}")),
    _TextPattern("nvidia_key", _compile(r"(?<![A-Za-z0-9_])nvapi-[A-Za-z0-9_-]{16,}")),
    _TextPattern("slack_token", _compile(r"(?<![A-Za-z0-9_])xox[baprs]-[A-Za-z0-9-]{10,}")),
    _TextPattern("google_api_key", _compile(r"(?<![A-Za-z0-9_])AIza[A-Za-z0-9_-]{20,}")),
    _TextPattern("cloudflare_token", _compile(r"(?<![A-Za-z0-9_])cfut_[A-Za-z0-9_-]{16,}")),
    _TextPattern("npm_token", _compile(r"(?<![A-Za-z0-9_])npm_[A-Za-z0-9]{20,}")),
    _TextPattern("aws_access_key", _compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])", 0)),
    _TextPattern(
        "jwt",
        _compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-])", 0),
    ),
    _TextPattern(
        "auth_bearer",
        _compile(r"\bBearer[ \t]+(?P<secret>[A-Za-z0-9._~+/=-]{8,})"),
        "secret",
    ),
    _TextPattern(
        "auth_basic",
        _compile(r"\bBasic[ \t]+(?P<secret>[A-Za-z0-9+/]{8,}={0,2})"),
        "secret",
    ),
    _TextPattern(
        "url_credentials",
        _compile(r"(?P<prefix>\b[a-z][a-z0-9+.-]*://)(?P<secret>[^\s/@]+)@", 0),
        "secret",
    ),
)

# Assignments use callbacks because the name must be classified first: an
# indiscriminate regex for "token" would produce false positives.
_QUOTED_ASSIGNMENT_RE = re.compile(
    r"(?P<prefix>(?<![\w.-])[\"']?(?P<key>[A-Za-z_][A-Za-z0-9_.-]*)[\"']?"
    r"\s*[:=]\s*)(?P<quote>[\"'])(?P<secret>(?:\\.|(?!(?P=quote)).)*)(?P=quote)",
    re.IGNORECASE | re.DOTALL,
)
_BARE_ASSIGNMENT_RE = re.compile(
    r"(?P<prefix>(?<![\w$.-])(?:export[ \t]+)?(?P<key>[A-Za-z_][A-Za-z0-9_.-]*)"
    r"\s*[:=]\s*)(?P<secret>[^\s,;}\]&]+)",
    re.IGNORECASE,
)
_ENV_LINE_RE = re.compile(
    r"(?P<prefix>^[ \t]*(?:export[ \t]+)?(?P<key>[A-Za-z_][A-Za-z0-9_]*)[ \t]*=[ \t]*)"
    r"(?P<secret>[^\r\n#]+?)(?P<suffix>[ \t]*(?:#.*)?)$",
    re.IGNORECASE | re.MULTILINE,
)

# Public descriptions for --list-redactions; no example secrets are included.
PATTERN_DESCRIPTIONS: tuple[tuple[str, str], ...] = (
    ("private_key_pem", "private key PEM blocks"),
    ("github_pat / github_token", "GitHub PATs and tokens with a minimum length"),
    ("openai_key / nvidia_key", "sk- keys (including sk-proj-) and nvapi- keys"),
    ("slack_token / google_api_key", "xox* tokens and AIza keys"),
    ("cloudflare_token / npm_token", "cfut_ and npm_ tokens"),
    ("aws_access_key", "AKIA/ASIA + 16 characters, with strict boundaries"),
    ("jwt", "three base64url segments with an eyJ header"),
    ("auth_bearer / auth_basic", "credential following Bearer or Basic"),
    ("url_credentials", "userinfo before @ in a URL"),
    ("field_assignment / env_assignment", "assignments with sensitive names"),
    ("json_sensitive_field", "values of sensitive keys in JSON/dicts"),
)


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _placeholder(secret: str) -> str:
    return f"{PLACEHOLDER_PREFIX}{_digest(secret)[:8]}{PLACEHOLDER_SUFFIX}"


def _is_placeholder(value: str) -> bool:
    stripped = value.strip()
    if PLACEHOLDER_RE.fullmatch(stripped):
        return True
    # Detect placeholders embedded in JSON or commands.
    return bool(PLACEHOLDER_RE.search(stripped))


def sensitive_field_kind(key: str) -> str | None:
    """Classify sensitive names without matching ``tokens`` or ``tokenizer``."""

    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    if not normalized or normalized in {"tokens", "tokenizer", "tokenusage", "tokencount"}:
        return None
    exact = {
        "password": "password",
        "passwd": "password",
        "pwd": "password",
        "passphrase": "password",
        "secret": "secret",
        "apisecret": "secret",
        "clientsecret": "secret",
        "appsecret": "secret",
        "token": "token",
        "accesstoken": "token",
        "refreshtoken": "token",
        "idtoken": "token",
        "authtoken": "token",
        "bearertoken": "token",
        "apikey": "api_key",
        "privatekey": "private_key",
        "secretkey": "secret",
        "accesskey": "api_key",
        "accesskeyid": "api_key",
        "sessionkey": "secret",
        "credential": "secret",
        "credentials": "secret",
    }
    if normalized in exact:
        return exact[normalized]
    # Variables such as AWS_SECRET_ACCESS_KEY, GITHUB_TOKEN, DB_PASSWORD, and
    # OPENAI_API_KEY. A separator is required in the original name.
    words = [w for w in re.split(r"[^A-Za-z0-9]+|_+", key) if w]
    lowered = [w.lower() for w in words]
    if len(words) > 1:
        if lowered[-1] in {"password", "passwd", "secret", "token", "passphrase"}:
            return "password" if lowered[-1] in {"password", "passwd", "passphrase"} else lowered[-1]
        if lowered[-1] == "key" and any(w in {"api", "private", "secret", "access"} for w in lowered[:-1]):
            return "private_key" if "private" in lowered else "api_key"
    return None


class Redactor:
    """Apply the documented patterns and collect a secret-free audit trail."""

    def _event(self, secret: str, pattern: str) -> RedactionEvent:
        return RedactionEvent(pattern=pattern, sha256=_digest(secret))

    def redact_text(self, text: str | None) -> RedactionResult:
        if text is None or text == "":
            return RedactionResult(text or "", ())
        result = str(text)
        events: list[RedactionEvent] = []

        for spec in _TEXT_PATTERNS:
            def replace(match: re.Match[str], spec: _TextPattern = spec) -> str:
                raw = match.group(spec.group) if spec.group is not None else match.group(0)
                if not raw or _is_placeholder(raw):
                    return match.group(0)
                events.append(self._event(raw, spec.name))
                replacement = _placeholder(raw)
                if spec.group is None:
                    return replacement
                start, end = match.span(spec.group)
                whole_start, _ = match.span(0)
                return match.group(0)[: start - whole_start] + replacement + match.group(0)[end - whole_start :]

            result = spec.regex.sub(replace, result)

        def quoted_replace(match: re.Match[str]) -> str:
            key = match.group("key")
            kind = sensitive_field_kind(key)
            raw = match.group("secret")
            if kind is None or not raw or _is_placeholder(raw):
                return match.group(0)
            events.append(self._event(raw, f"field_{kind}"))
            return match.group("prefix") + match.group("quote") + _placeholder(raw) + match.group("quote")

        result = _QUOTED_ASSIGNMENT_RE.sub(quoted_replace, result)

        def bare_replace(match: re.Match[str]) -> str:
            key = match.group("key")
            kind = sensitive_field_kind(key)
            raw = match.group("secret")
            # Quoted values were already handled by the previous pass.
            if kind is None or not raw or raw[0] in "\"'" or _is_placeholder(raw):
                return match.group(0)
            events.append(self._event(raw, f"field_{kind}"))
            return match.group("prefix") + _placeholder(raw)

        result = _BARE_ASSIGNMENT_RE.sub(bare_replace, result)

        def env_replace(match: re.Match[str]) -> str:
            kind = sensitive_field_kind(match.group("key"))
            raw = match.group("secret").strip()
            if kind is None or not raw or _is_placeholder(raw):
                return match.group(0)
            # Do not duplicate a replacement made by the preceding rules.
            if PLACEHOLDER_RE.search(raw):
                return match.group(0)
            events.append(self._event(raw, f"env_{kind}"))
            leading = match.group("secret")[: len(match.group("secret")) - len(match.group("secret").lstrip())]
            return match.group("prefix") + leading + _placeholder(raw) + match.group("suffix")

        result = _ENV_LINE_RE.sub(env_replace, result)
        return RedactionResult(result, tuple(events))

    def redact_json(self, value: Any) -> JSONRedactionResult:
        events: list[RedactionEvent] = []

        def redact_all(value: Any, pattern: str) -> Any:
            if isinstance(value, str):
                if not value or _is_placeholder(value):
                    return value
                events.append(self._event(value, pattern))
                return _placeholder(value)
            if isinstance(value, bool) or value is None:
                return value
            if isinstance(value, (int, float)):
                raw = str(value)
                events.append(self._event(raw, pattern))
                return _placeholder(raw)
            if isinstance(value, list):
                return [redact_all(item, pattern) for item in value]
            if isinstance(value, dict):
                return {str(key): redact_all(item, pattern) for key, item in value.items()}
            raw = str(value)
            events.append(self._event(raw, pattern))
            return _placeholder(raw)

        def visit(value: Any) -> Any:
            if isinstance(value, dict):
                output: dict[str, Any] = {}
                for key, item in value.items():
                    key_text = str(key)
                    kind = sensitive_field_kind(key_text)
                    if kind is not None:
                        output[key_text] = redact_all(item, f"json_{kind}")
                    else:
                        output[key_text] = visit(item)
                return output
            if isinstance(value, (list, tuple)):
                return [visit(item) for item in value]
            if isinstance(value, str):
                redacted = self.redact_text(value)
                events.extend(redacted.events)
                return redacted.text
            return value

        return JSONRedactionResult(visit(value), tuple(events))

    def is_clean(self, text: str | None) -> bool:
        """Return True if another pass detects nothing (useful for offline checks)."""

        cleaned = self.redact_text(text)
        return not cleaned.events and cleaned.text == (text or "")


def redact_text(text: str | None) -> RedactionResult:
    """Functional shortcut using a new redactor."""

    return Redactor().redact_text(text)


def canonical_json(value: Any) -> str:
    """Stable UTF-8 JSON for persistence and hashing."""

    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
