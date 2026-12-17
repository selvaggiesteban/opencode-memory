"""Audit publishable content before a release.

Scans the working tree for material that must never be published:

* credentials and tokens (known key shapes, PEM blocks, JWTs, sensitive assignments);
* absolute local paths containing an operating-system username;
* email addresses outside the reserved documentation domains;
* public IPv4 addresses (documentation test-nets and loopback are allowed);
* forbidden paths (databases, transcripts, generated reports, raw exports);
- oversized files;
* residual non-English prose (warning only, escalated by ``--strict``).

Usage::

    python scripts/audit_public.py
    python scripts/audit_public.py --strict
    python scripts/audit_public.py --json audit-report.json

The script is intentionally self-contained (standard library only) so it can run
in CI without installing the package. Exit code 1 means "do not publish".
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from dataclasses import asdict, dataclass

ROOT = pathlib.Path(__file__).resolve().parent.parent

EXCLUDED_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "node_modules",
    "build",
    "dist",
    "data",
    "reports",
}

FORBIDDEN_PATH_PARTS = (
    "project_data",
    "analysis",
    "migration",
)

FORBIDDEN_SUFFIXES = (".db", ".db-shm", ".db-wal", ".sqlite", ".sqlite3", ".pem", ".key")

ALLOWED_EMAIL_DOMAINS = {"example.com", "example.org", "example.net"}
ALLOWED_IP_PREFIXES = ("127.", "0.", "192.0.2.", "198.51.100.", "203.0.113.")

# Synthetic values used deliberately by the redaction tests. They are not secrets.
KNOWN_FIXTURES = {
    "sk-abcdefghijklmnopqrstuvwxyz1234",
    "sk-live_123456789abcdef",
    "ghp_12345678901234567890",
}


def load_allowlist(root: pathlib.Path) -> tuple[str, ...]:
    """Substrings that are documented, synthetic examples.

    Declared in ``config/audit_allowlist.json`` so that every exception is
    explicit, reviewable in a pull request, and visible in the repository.
    """
    allowlist_path = root / "config" / "audit_allowlist.json"
    if not allowlist_path.exists():
        return ()
    try:
        data = json.loads(allowlist_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ()
    entries = data.get("allowed_substrings", []) if isinstance(data, dict) else []
    return tuple(str(entry) for entry in entries if str(entry).strip())

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai-style key", re.compile(r"(?<![A-Za-z0-9_])sk-(?:proj-|or-v1-)?[A-Za-z0-9_-]{16,}")),
    ("nvidia-style key", re.compile(r"(?<![A-Za-z0-9_])nvapi-[A-Za-z0-9_-]{16,}")),
    ("cerebras-style key", re.compile(r"(?<![A-Za-z0-9_])csk-[a-z0-9]{20,}")),
    ("github token", re.compile(r"(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{20,}")),
    ("github pat", re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}")),
    ("slack token", re.compile(r"(?<![A-Za-z0-9_])xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("google api key", re.compile(r"(?<![A-Za-z0-9_])AIza[A-Za-z0-9_-]{20,}")),
    ("cloudflare token", re.compile(r"(?<![A-Za-z0-9_])cfut_[A-Za-z0-9_-]{16,}")),
    ("npm token", re.compile(r"(?<![A-Za-z0-9_])npm_[A-Za-z0-9]{20,}")),
    ("aws access key", re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])")),
    ("jwt", re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{8,}")),
    ("bearer credential", re.compile(r"\bBearer[ \t]+[A-Za-z0-9._~+/=-]{16,}")),
    ("basic credential", re.compile(r"\bBasic[ \t]+[A-Za-z0-9+/]{8,}={0,2}")),
    ("url credentials", re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/@]+:[^\s/@]+@")),
    (
        "sensitive assignment",
        re.compile(
            r"(?i)\b(?:password|passwd|secret|api_key|apikey|access_token|refresh_token)"
            r"\s*[:=]\s*[\"'][^\"'\s]{6,}[\"']"
        ),
    ),
    ("pem private key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    (
        "gmail app password shape",
        re.compile(r"(?i)(?:app(?:lication)?[ -]?password|contraseña de aplicación)[^\n]{0,80}?\b(?:[a-z]{4} ){3}[a-z]{4}\b"),
    ),
)

USER_PATH_RE = re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+(?!Public(?:[\\/]|$)|Default(?:[\\/]|$))[^\\/\s\"']+")
HOME_PATH_RE = re.compile(r"(?<![\w.])/home/(?!user\b|username\b)[A-Za-z0-9._-]+/")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{2,5})?\b")
NON_ENGLISH_RE = re.compile(r"[ñÑ¿¡]|[áéíóúÁÉÍÓÚ](?=[A-Za-z])|ü")

TEXT_SUFFIXES = {
    ".py", ".md", ".txt", ".json", ".sql", ".yml", ".yaml", ".toml",
    ".html", ".css", ".js", ".ts", ".ps1", ".sh", ".cfg", ".ini", ".example",
}

MAX_FILE_BYTES = 1_000_000


@dataclass
class Finding:
    category: str
    rule: str
    path: str
    line: int
    excerpt: str
    severity: str = "error"


def _excerpt(line: str, limit: int = 140) -> str:
    cleaned = " ".join(line.split())
    return cleaned[:limit] + ("..." if len(cleaned) > limit else "")


def iter_files(root: pathlib.Path):
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in EXCLUDED_DIRS for part in rel.parts):
            continue
        if any(part in FORBIDDEN_PATH_PARTS for part in rel.parts):
            yield path, rel, "forbidden-path"
            continue
        if path.name.startswith("TASK_") and path.suffix == ".md":
            yield path, rel, "forbidden-path"
            continue
        if path.suffix.lower() in FORBIDDEN_SUFFIXES:
            yield path, rel, "forbidden-path"
            continue
        if path.suffix.lower() in TEXT_SUFFIXES or path.name in {".env.example", "LICENSE"}:
            yield path, rel, "text"


def scan_file(path: pathlib.Path, rel: pathlib.Path, kind: str, allowlist: tuple[str, ...] = ()) -> list[Finding]:
    findings: list[Finding] = []
    rel_posix = rel.as_posix()
    if kind == "forbidden-path":
        return [Finding("forbidden-path", "path not allowed in a public release", rel_posix, 0, "")]
    if path.stat().st_size > MAX_FILE_BYTES:
        findings.append(Finding("large-file", f"> {MAX_FILE_BYTES} bytes", rel_posix, 0, str(path.stat().st_size)))
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return findings

    is_auditor = path.name == "audit_public.py"
    for lineno, line in enumerate(text.splitlines(), start=1):
        allowed = any(entry in line for entry in allowlist)
        if not is_auditor and not allowed:
            for rule, pattern in SECRET_PATTERNS:
                for match in pattern.finditer(line):
                    if match.group(0) in KNOWN_FIXTURES:
                        continue
                    if any(fixture in line for fixture in KNOWN_FIXTURES):
                        continue
                    findings.append(Finding("secret", rule, rel_posix, lineno, _excerpt(line)))
        for match in USER_PATH_RE.finditer(line):
            findings.append(Finding("pii-path", "absolute path with OS username", rel_posix, lineno, _excerpt(line)))
        for match in HOME_PATH_RE.finditer(line):
            findings.append(Finding("pii-path", "home directory with OS username", rel_posix, lineno, _excerpt(line)))
        for match in EMAIL_RE.finditer(line):
            if allowed:
                continue
            if match.group(1).lower() not in ALLOWED_EMAIL_DOMAINS:
                findings.append(Finding("pii-email", "email address outside documentation domains", rel_posix, lineno, _excerpt(line)))
        for match in IPV4_RE.finditer(line):
            value = match.group(0)
            if not value.startswith(ALLOWED_IP_PREFIXES):
                findings.append(Finding("pii-ip", "public IPv4 address", rel_posix, lineno, _excerpt(line)))
        if not allowed and not is_auditor and NON_ENGLISH_RE.search(line) and "SECRETO" not in line:
            findings.append(
                Finding("language", "non-English characters (review for untranslated prose)", rel_posix, lineno, _excerpt(line), "warning")
            )
    return findings


def main() -> int:
    # Windows consoles often default to cp1252; never crash while reporting.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=pathlib.Path, default=ROOT)
    parser.add_argument("--json", type=pathlib.Path, help="also write a JSON report")
    parser.add_argument("--strict", action="store_true", help="treat warnings as failures")
    args = parser.parse_args()

    root = args.root.resolve()
    allowlist = load_allowlist(root)
    findings: list[Finding] = []
    scanned = 0
    for path, rel, kind in iter_files(root):
        if kind == "text":
            scanned += 1
        findings.extend(scan_file(path, rel, kind, allowlist))

    errors = [f for f in findings if f.severity == "error"]
    warnings = [f for f in findings if f.severity == "warning"]

    for finding in findings:
        location = f"{finding.path}:{finding.line}" if finding.line else finding.path
        print(f"[{finding.severity.upper()}] {finding.category} | {finding.rule}\n    {location}\n    {finding.excerpt}")

    print()
    print(f"Scanned {scanned} text files under {root}")
    print(f"Errors: {len(errors)} | Warnings: {len(warnings)}")

    if args.json:
        args.json.write_text(
            json.dumps(
                {"root": str(root), "scanned": scanned, "findings": [asdict(f) for f in findings]},
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        print(f"JSON report written to {args.json}")

    if errors:
        print("\nDO NOT PUBLISH: resolve the findings above first.")
        return 1
    if warnings and args.strict:
        print("\nStrict mode: warnings are treated as failures.")
        return 1
    print("\nNo blocking findings. Content is safe to publish.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
