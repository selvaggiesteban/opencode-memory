"""Deterministic extraction of technical entities, with no LLM or dependencies.

The canonical schema has no ``tool`` type: invoked tools are represented as
``tech`` with key ``tool:<name>``. URLs contribute their normalized domain; the
full URL is only preserved in the evidence quote.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import shlex
import unicodedata
from urllib.parse import urlsplit


MAX_EVIDENCE_CHARS = 240
MAX_ERROR_CHARS = 200


@dataclass(frozen=True, slots=True)
class Occurrence:
    type: str
    key: str
    label: str
    message_id: str
    part_id: str | None
    quote: str
    category: str


DOMAIN_RE = re.compile(
    r"(?<![\w/\\.-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"(?:com\.ar|com|net|org|dev|io|app|ar|ai|co|xyz|online|site|store|cloud|workers\.dev|pages\.dev)\b",
    re.IGNORECASE,
)
URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
FILE_RE = re.compile(
    r"(?<![\w.])(?:[a-z]:[\\/]|[\\/]{1,2}|\.{1,2}[\\/])?"
    r"(?:[\w.@()\-]+[\\/])*[\w.@()\-]+\."
    r"(?:py|js|jsx|ts|tsx|jsonc?|sql|md|css|scss|html?|php|xml|ya?ml|toml|ini|cfg|conf|env|"
    r"sh|ps1|bat|cmd|txt|csv|lock|svelte|vue|astro|go|rs|java|rb|c|cc|cpp|h|hpp|cs|swift|kt|kts|"
    r"db|sqlite3?|log)\b",
    re.IGNORECASE,
)
ERROR_RE = re.compile(
    r"\b(?:errors?|exceptions?|traceback|failed|failure|fatal|panic|eaddrinuse|sqlite_busy|sqlstate)\b",
    re.IGNORECASE,
)
ERROR_CLASS_RE = re.compile(
    r"\b(?:[A-Z][A-Za-z0-9_]*(?:Error|Exception)|[a-z][a-z0-9_]*_(?:error|exception)|"
    r"[A-Z][A-Z0-9_]*_(?:ERROR|EXCEPTION))\b"
)
INLINE_COMMAND_RE = re.compile(r"`([^`\r\n]{2,240})`")
SHELL_LINE_RE = re.compile(r"^\s*[$>]\s+(.+)$")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

NOISE_DOMAINS = {
    "github.com", "gitlab.com", "npmjs.com", "nodejs.org", "python.org",
    "microsoft.com", "stackoverflow.com", "google.com", "youtube.com",
    "cloudflare.com", "openai.com", "anthropic.com", "example.com",
    "schema.org", "w3.org", "json-schema.org", "sqlite.org", "mozilla.org",
    "wikipedia.org", "x.com", "twitter.com", "localhost",
}
FILE_EXTENSIONS = {
    "py", "js", "jsx", "ts", "tsx", "json", "jsonc", "sql", "md", "css", "scss",
    "html", "htm", "php", "xml", "yml", "yaml", "toml", "ini", "cfg", "conf", "env",
    "sh", "ps1", "bat", "cmd", "txt", "csv", "lock", "svelte", "vue", "astro", "go",
    "rs", "java", "rb", "c", "cc", "cpp", "h", "hpp", "cs", "swift", "kt", "kts", "db",
    "sqlite", "sqlite3", "log",
}
TECH_ALIASES = {
    "wordpress": ("wordpress", "WordPress"),
    "wp": ("wordpress", "WordPress"),
    "woocommerce": ("woocommerce", "WooCommerce"),
    "astro": ("astro", "Astro"),
    "tailwindcss": ("tailwind", "Tailwind CSS"),
    "tailwind": ("tailwind", "Tailwind CSS"),
    "cloudflare workers": ("cloudflare-workers", "Cloudflare Workers"),
    "cloudflare-workers": ("cloudflare-workers", "Cloudflare Workers"),
    "cloudflare": ("cloudflare", "Cloudflare"),
    "wrangler": ("wrangler", "Wrangler"),
    "d1": ("d1", "Cloudflare D1"),
    "r2": ("r2", "Cloudflare R2"),
    "playwright": ("playwright", "Playwright"),
    "python": ("python", "Python"),
    "sqlite": ("sqlite", "SQLite"),
    "sqlite3": ("sqlite", "SQLite"),
    "opencode": ("opencode", "OpenCode"),
    "react": ("react", "React"),
    "next.js": ("nextjs", "Next.js"),
    "nextjs": ("nextjs", "Next.js"),
    "node.js": ("nodejs", "Node.js"),
    "nodejs": ("nodejs", "Node.js"),
    "typescript": ("typescript", "TypeScript"),
    "javascript": ("javascript", "JavaScript"),
    "php": ("php", "PHP"),
    "laravel": ("laravel", "Laravel"),
    "django": ("django", "Django"),
    "flask": ("flask", "Flask"),
    "fastapi": ("fastapi", "FastAPI"),
    "docker": ("docker", "Docker"),
    "git": ("git", "Git"),
    "mysql": ("mysql", "MySQL"),
    "postgresql": ("postgresql", "PostgreSQL"),
    "postgres": ("postgresql", "PostgreSQL"),
    "redis": ("redis", "Redis"),
    "vue": ("vue", "Vue"),
    "svelte": ("svelte", "Svelte"),
    "angular": ("angular", "Angular"),
    "vite": ("vite", "Vite"),
    "vitest": ("vitest", "Vitest"),
    "pytest": ("pytest", "pytest"),
    "prisma": ("prisma", "Prisma"),
    "supabase": ("supabase", "Supabase"),
    "firebase": ("firebase", "Firebase"),
    "stripe": ("stripe", "Stripe"),
    "mercadopago": ("mercadopago", "Mercado Pago"),
    "mercado pago": ("mercadopago", "Mercado Pago"),
}
KNOWN_COMMANDS = {
    "git", "npm", "npx", "pnpm", "yarn", "bun", "node", "python", "python3", "py",
    "pip", "pip3", "uv", "pytest", "wrangler", "sqlite3", "docker", "docker-compose",
    "kubectl", "helm", "terraform", "tofu", "aws", "gcloud", "az", "curl", "wget",
    "ssh", "scp", "rsync", "composer", "php", "artisan", "wp", "mysql", "psql",
    "redis-cli", "go", "cargo", "rustc", "dotnet", "mvn", "gradle", "make", "cmake",
    "powershell", "pwsh", "bash", "sh", "cd", "ls", "dir", "cat", "type", "cp", "mv",
    "rm", "mkdir", "touch", "chmod", "chown", "grep", "rg", "sed", "awk", "tar",
}
COMMAND_SUBCOMMANDS = {
    "git": {"add", "bisect", "branch", "checkout", "cherry-pick", "clone", "commit", "diff", "fetch", "init", "log", "merge", "pull", "push", "rebase", "remote", "reset", "restore", "revert", "show", "stash", "status", "switch", "tag", "worktree"},
    "npm": {"audit", "ci", "exec", "install", "link", "outdated", "pack", "publish", "run", "start", "test", "uninstall", "update"},
    "pnpm": {"add", "build", "dev", "exec", "install", "remove", "run", "start", "test", "update"},
    "yarn": {"add", "build", "dev", "exec", "install", "remove", "run", "start", "test", "upgrade"},
    "docker": {"build", "compose", "exec", "images", "logs", "ps", "pull", "push", "run", "stop", "up"},
    "docker-compose": {"build", "down", "exec", "logs", "ps", "pull", "restart", "run", "stop", "up"},
    "kubectl": {"apply", "delete", "describe", "exec", "get", "logs", "port-forward", "rollout", "scale"},
    "wrangler": {"deploy", "deployments", "dev", "d1", "init", "kv", "login", "logout", "publish", "r2", "secret", "tail", "whoami"},
    "composer": {"dump-autoload", "install", "require", "run", "test", "update"},
    "cargo": {"bench", "build", "check", "clippy", "fmt", "run", "test"},
    "go": {"build", "fmt", "get", "mod", "run", "test", "vet"},
}


def normalize(value: str) -> str:
    """Lowercase, without diacritics and with stable spacing."""
    decomposed = unicodedata.normalize("NFKD", value or "")
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", plain).strip().casefold()


def quote(text: str) -> str:
    return CONTROL_RE.sub("", re.sub(r"\s+", " ", text or " ")).strip()[:MAX_EVIDENCE_CHARS]


def _occurrence(
    occurrences: list[Occurrence], type_: str, key: str, label: str,
    message_id: str, part_id: str | None, text: str, category: str,
) -> None:
    key = normalize(key)
    if key and message_id:
        occurrences.append(Occurrence(type_, key, label or key, message_id, part_id, quote(text), category))


def _domain(value: str) -> str | None:
    candidate = value.strip().strip(".<>[](){}\"'`,;:!?").casefold()
    if candidate.startswith("www."):
        candidate = candidate[4:]
    candidate = normalize(candidate)
    if not candidate or candidate in NOISE_DOMAINS:
        return None
    if any(candidate.endswith("." + noise) for noise in NOISE_DOMAINS if noise != "localhost"):
        return None
    return candidate


def _normalise_file(value: str, roots: tuple[str, ...]) -> str | None:
    candidate = value.strip().strip("`\"'<>[](){}").rstrip(".,;!?")
    candidate = re.sub(r":\d+(?::\d+)?$", "", candidate)
    if not candidate or len(candidate) > 400 or "*" in candidate or "\n" in candidate:
        return None
    if re.match(r"https?://", candidate, re.IGNORECASE):
        return None
    candidate = candidate.replace("\\", "/")
    candidate = re.sub(r"/{2,}", "/", candidate)
    while candidate.startswith("./"):
        candidate = candidate[2:]
    extension = candidate.rsplit("/", 1)[-1].rsplit(".", 1)
    if len(extension) != 2 or extension[1].casefold() not in FILE_EXTENSIONS:
        return None

    for root in sorted((r for r in roots if r), key=len, reverse=True):
        normal_root = root.replace("\\", "/").rstrip("/")
        if candidate.casefold().startswith((normal_root + "/").casefold()):
            candidate = candidate[len(normal_root) + 1:]
            break
    if "/.git/" in "/" + candidate or candidate.startswith(".git/"):
        return None
    if "node_modules/" in candidate or candidate.endswith("/node_modules"):
        return None
    return normalize(candidate) or None


def _meta_items(meta: object, depth: int = 0):
    if depth > 5:
        return
    if isinstance(meta, dict):
        for key, value in meta.items():
            yield str(key), value
            yield from _meta_items(value, depth + 1)
    elif isinstance(meta, (list, tuple)):
        for value in meta:
            yield from _meta_items(value, depth + 1)
    elif isinstance(meta, str) and depth < 4 and meta[:1] in ("{", "["):
        try:
            parsed = json.loads(meta)
        except (ValueError, TypeError):
            return
        yield from _meta_items(parsed, depth + 1)


def parse_meta(meta: object) -> object:
    if isinstance(meta, str):
        try:
            return json.loads(meta)
        except (ValueError, TypeError):
            return {}
    return meta if isinstance(meta, (dict, list, tuple)) else {}


def _command_from_line(line: str) -> str | None:
    for segment in re.split(r"\s*(?:&&|\|\||[;|])\s*", line.strip()):
        if not segment:
            continue
        try:
            tokens = shlex.split(segment, posix=True)
        except ValueError:
            tokens = segment.split()
        while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
            tokens.pop(0)
        if tokens and tokens[0].casefold() == "sudo":
            tokens.pop(0)
        if not tokens:
            continue
        executable = normalize(tokens[0].replace("\\", "/").rsplit("/", 1)[-1])
        if executable in ("python.exe", "python3.exe"):
            executable = executable[:-4]
        if executable not in KNOWN_COMMANDS:
            continue
        rest = tokens[1:]
        if executable == "npx" and rest:
            nested = normalize(rest[0])
            if nested in KNOWN_COMMANDS:
                executable = nested
                rest = rest[1:]
        key = executable
        if rest:
            subcommand = normalize(rest[0]).lstrip("-")
            if subcommand in COMMAND_SUBCOMMANDS.get(executable, set()):
                key += " " + subcommand
        return key
    return None


def _extract_commands(text: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    candidates = INLINE_COMMAND_RE.findall(text)
    candidates.extend(match.group(1) for line in text.splitlines() if (match := SHELL_LINE_RE.match(line)))
    for candidate in candidates:
        key = _command_from_line(candidate)
        if key:
            found.append((key, candidate))
    return found


def _is_real_error(line: str) -> bool:
    low = normalize(line)
    if len(low) < 5 or not (ERROR_RE.search(line) or ERROR_CLASS_RE.search(line)):
        return False
    if re.search(r"\b(?:no|sin|zero|0)\s+(?:new\s+)?errors?\b", low):
        return False
    if any(phrase in low for phrase in ("error handling", "manejo de errores", "error boundary", "error: false")):
        return False
    return True


def extract_document(
    text: str | None,
    *,
    message_id: str,
    part_id: str | None = None,
    meta: object = None,
    roots: tuple[str, ...] = (),
) -> list[Occurrence]:
    """Extract a single unit and preserve its exact provenance."""
    text = text or ""
    occurrences: list[Occurrence] = []

    domains: list[tuple[str, str]] = []
    for match in URL_RE.finditer(text):
        raw_url = match.group(0).rstrip(".,;:!?)]}")
        try:
            host = urlsplit(raw_url).hostname
        except ValueError:
            host = None
        domain = _domain(host or "")
        if domain:
            domains.append((domain, raw_url))
    for match in DOMAIN_RE.finditer(text):
        domain = _domain(match.group(0))
        if domain:
            domains.append((domain, match.group(0)))
    for domain, evidence in domains:
        _occurrence(occurrences, "domain", domain, domain, message_id, part_id, evidence, "domain")

    for match in FILE_RE.finditer(text):
        raw_path = match.group(0)
        path = _normalise_file(raw_path, roots)
        if path:
            _occurrence(occurrences, "file", path, path, message_id, part_id, raw_path, "file")

    normalized_text = normalize(text)
    for alias, (key, label) in TECH_ALIASES.items():
        if re.search(r"(?<![\w])" + re.escape(normalize(alias)) + r"(?![\w])", normalized_text):
            _occurrence(occurrences, "tech", key, label, message_id, part_id, alias, "technology")

    for command, evidence in _extract_commands(text):
        _occurrence(occurrences, "command", command, command, message_id, part_id, evidence, "command")

    for line in text.splitlines():
        if _is_real_error(line):
            clean = quote(line)[:MAX_ERROR_CHARS]
            key = normalize(clean)
            _occurrence(occurrences, "error", key, key, message_id, part_id, clean, "error")

    parsed_meta = parse_meta(meta)
    for key, value in _meta_items(parsed_meta):
        lowered = key.casefold().replace("-", "_")
        if lowered in ("path", "filepath", "file_path", "filename", "file_name") and isinstance(value, str):
            path = _normalise_file(value, roots)
            if path:
                _occurrence(occurrences, "file", path, path, message_id, part_id, value, "file")
        elif lowered in ("command", "cmd") and isinstance(value, str):
            for command_line in value.splitlines():
                command = _command_from_line(command_line)
                if command:
                    _occurrence(occurrences, "command", command, command, message_id, part_id, command_line, "command")
        elif lowered in ("tool", "tool_name", "toolname") and isinstance(value, str):
            tool = normalize(value)
            if re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", tool):
                _occurrence(occurrences, "tech", "tool:" + tool, tool, message_id, part_id, value, "tool")

    # Misma regla puede reconocer una URL o una ruta dos veces: una sola cita basta.
    return sorted(
        set(occurrences),
        key=lambda item: (item.type, item.key, item.category, item.quote),
    )


def evidence_json(occurrences: list[Occurrence], limit: int = 5) -> str:
    payload = [
        {
            "message_id": item.message_id,
            "part_id": item.part_id,
            "category": item.category,
            "quote": item.quote,
        }
        for item in occurrences[:limit]
    ]
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
