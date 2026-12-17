"""Chunking, embeddings, and hybrid search with workspace isolation.

The ``hash`` provider is offline and lexical: it is intended for development
and testing, not for claiming semantic equivalence. The Chat
Completions-compatible provider is used only when explicitly selected and never
from tests.
"""
from __future__ import annotations

import array
import hashlib
import json
import math
import re
import sqlite3
import struct
import unicodedata
import urllib.request
from dataclasses import dataclass
from typing import Iterable, Protocol

TOKEN_RE = re.compile(r"[\w.:/-]+", re.UNICODE)
SECRET_RE = re.compile(
    r"(?:\bsk-[A-Za-z0-9_-]{20,}\b|\bnvapi-[A-Za-z0-9_-]{16,}\b|"
    r"\b(?:ghp_|github_pat_)[A-Za-z0-9_]{16,}\b|"
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\b)"
)


def fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c))


def tokenize(text: str) -> list[str]:
    return TOKEN_RE.findall(fold(text))


def chunks(text: str, size: int = 1600, overlap: int = 200) -> list[str]:
    """Split by characters (~400 tokens with ~50 overlap), avoiding word cuts when possible."""
    text = (text or "").strip()
    if not text:
        return []
    if size < 100 or not 0 <= overlap < size // 2:
        raise ValueError("invalid size/overlap")
    if len(text) <= size:
        return [text]
    out = []
    start = 0
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):
            boundary = text.rfind(" ", start + size // 2, end)
            if boundary > start:
                end = boundary
        part = text[start:end].strip()
        if part:
            out.append(part)
        if end >= len(text):
            break
        start = max(start + 1, end - overlap)
    return out


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    session_id: str
    workspace_id: str
    kind: str
    text: str
    source_id: str


def make_chunk(ws: str, sid: str, kind: str, source_id: str, ordinal: int, text: str) -> Chunk:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    chunk_id = f"{kind}:{source_id}:{ordinal}:{digest}"
    return Chunk(chunk_id, sid, ws, kind, text, source_id)


def session_chunks(con: sqlite3.Connection, ws: str, sid: str) -> list[Chunk]:
    """Build chunks only if the session belongs to the requested tenant."""
    session = con.execute(
        "SELECT title FROM session WHERE id=? AND workspace_id=?", (sid, ws)
    ).fetchone()
    if not session:
        return []
    result = []
    title = (session[0] or "").strip()
    if title:
        result.append(make_chunk(ws, sid, "session", sid, 0, title))
    for message_id, text in con.execute(
        """SELECT m.id,m.text FROM message m JOIN session s ON s.id=m.session_id
           WHERE m.session_id=? AND s.workspace_id=? AND m.role='user' ORDER BY m.seq""",
        (sid, ws),
    ):
        for i, text_chunk in enumerate(chunks(text or "")):
            result.append(make_chunk(ws, sid, "message", message_id, i, text_chunk))
    for insight_id, title, body in con.execute(
        """SELECT i.id,i.title,i.body FROM insight i
           JOIN session_insight si ON si.insight_id=i.id
           JOIN session s ON s.id=si.session_id AND s.workspace_id=i.workspace_id
           WHERE si.session_id=? AND i.workspace_id=? ORDER BY i.id""",
        (sid, ws),
    ):
        text = "\n".join(x for x in (title, body) if x)
        for i, text_chunk in enumerate(chunks(text)):
            result.append(make_chunk(ws, sid, "insight", str(insight_id), i, text_chunk))
    return result


class EmbeddingProvider(Protocol):
    model: str

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class HashProvider:
    """Local unigram/bigram vectorization; deterministic and fully offline."""

    def __init__(self, dim: int = 256):
        self.dim = dim
        self.model = f"hash-lexical-v1-{dim}"

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors = []
        for text in texts:
            terms = tokenize(text)
            features = terms + [f"{a}::{b}" for a, b in zip(terms, terms[1:])]
            vec = [0.0] * self.dim
            for feature in features:
                digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
                value = int.from_bytes(digest, "little")
                index = value % self.dim
                sign = 1.0 if value & (1 << 63) else -1.0
                vec[index] += sign
            norm = math.sqrt(sum(x * x for x in vec)) or 1.0
            vectors.append([x / norm for x in vec])
        return vectors


def _env(*names: str, default: str = "") -> str:
    """First non-empty environment value; later names are legacy aliases."""
    import os

    for name in names:
        value = os.environ.get(name, "")
        if value:
            return value
    return default


class ChatCompletionsProvider:
    """Standard-library client for ``POST {base_url}/embeddings``.

    Endpoint, model and credential are configurable: no vendor is hardcoded.
    Values may be passed explicitly or through ``OCMEM_LLM_BASE_URL``,
    ``OCMEM_LLM_API_KEY`` and ``OCMEM_LLM_MODEL`` (legacy ``OCMEM_OPENAI_*``
    names are accepted as fallbacks).
    """

    def __init__(self, base_url: str = "", api_key: str = "", model: str = "", timeout: int = 60):
        self.base_url = (base_url or _env("OCMEM_LLM_BASE_URL", "OCMEM_OPENAI_BASE_URL")).rstrip("/")
        self.api_key = api_key or _env("OCMEM_LLM_API_KEY", "OCMEM_OPENAI_API_KEY")
        self.model = model or _env("OCMEM_LLM_MODEL", "OCMEM_OPENAI_MODEL")
        if not self.base_url:
            raise ValueError("Missing endpoint: pass base_url or set OCMEM_LLM_BASE_URL")
        if not self.api_key:
            raise ValueError("Missing credential: pass api_key or set OCMEM_LLM_API_KEY")
        if not self.model:
            raise ValueError("Missing model: pass model or set OCMEM_LLM_MODEL")
        self.timeout = timeout

    def embed(self, texts: list[str]) -> list[list[float]]:
        if any(SECRET_RE.search(text) for text in texts):
            raise ValueError("a secret was detected: nothing is sent to the provider")
        body = json.dumps({"model": self.model, "input": texts}).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + "/embeddings", data=body, method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"},
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            payload = json.loads(response.read())
        rows = sorted(payload["data"], key=lambda row: row["index"])
        if len(rows) != len(texts):
            raise ValueError("the provider returned an unexpected number of embeddings")
        return [row["embedding"] for row in rows]


# Backwards-compatible alias: the old name described a vendor, not the protocol.
OpenAICompatibleProvider = ChatCompletionsProvider


def pack(vector: Iterable[float]) -> bytes:
    values = array.array("f", vector)
    if struct.pack("=I", 1) != struct.pack("<I", 1):
        values.byteswap()
    return values.tobytes()


def unpack(blob: bytes) -> list[float]:
    values = array.array("f")
    values.frombytes(blob)
    if struct.pack("=I", 1) != struct.pack("<I", 1):
        values.byteswap()
    return list(values)


def cosine(a: list[float], b: list[float]) -> float:
    size = min(len(a), len(b))
    dot = sum(a[i] * b[i] for i in range(size))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(x * x for x in b)) or 1.0
    return dot / (na * nb)


def index_session(con: sqlite3.Connection, ws: str, sid: str, provider: EmbeddingProvider) -> int:
    items = session_chunks(con, ws, sid)
    if not items and not con.execute(
        "SELECT 1 FROM session WHERE id=? AND workspace_id=?", (sid, ws)
    ).fetchone():
        raise ValueError("session not found in this workspace")
    if any(SECRET_RE.search(item.text) for item in items):
        raise ValueError(f"unredacted secret in {sid}: indexing cancelled")
    # Batches are kept reasonably small, and text never leaves the tenant
    # because each index_session call operates on a single session.
    vectors = []
    for start in range(0, len(items), 64):
        vectors.extend(provider.embed([item.text for item in items[start:start + 64]]))
    existing = {row[0] for row in con.execute(
        "SELECT chunk_id FROM embedding WHERE session_id=? AND workspace_id=?", (sid, ws)
    )}
    current = set()
    for item, vector in zip(items, vectors):
        if len(vector) == 0:
            continue
        current.add(item.chunk_id)
        con.execute(
            """INSERT INTO embedding(chunk_id,session_id,workspace_id,kind,text,vec,dim,model)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(chunk_id) DO UPDATE SET
                 session_id=excluded.session_id,workspace_id=excluded.workspace_id,
                 kind=excluded.kind,text=excluded.text,vec=excluded.vec,
                 dim=excluded.dim,model=excluded.model""",
            (item.chunk_id, sid, ws, item.kind, item.text, pack(vector), len(vector), provider.model),
        )
    for stale in existing - current:
        con.execute(
            "DELETE FROM embedding WHERE chunk_id=? AND session_id=? AND workspace_id=?",
            (stale, sid, ws),
        )
    return len(current)


def semantic_search(
    con: sqlite3.Connection, ws: str, query: str, provider: EmbeddingProvider, k: int = 10
) -> list[dict]:
    if not con.execute("SELECT 1 FROM workspace WHERE id=?", (ws,)).fetchone():
        raise ValueError("workspace does not exist")
    if SECRET_RE.search(query):
        raise ValueError("the query appears to contain a secret")
    query_vec = provider.embed([query])[0]
    scored = []
    for row in con.execute(
        """SELECT e.chunk_id,e.session_id,e.kind,e.text,e.vec,s.title
           FROM embedding e JOIN session s ON s.id=e.session_id AND s.workspace_id=e.workspace_id
           WHERE e.workspace_id=? AND e.model=? AND e.dim=?""",
        (ws, provider.model, len(query_vec)),
    ):
        score = cosine(query_vec, unpack(row[4]))
        scored.append({
            "chunk_id": row[0], "session_id": row[1], "session_title": row[5],
            "kind": row[2], "text": row[3], "score": score,
        })
    scored.sort(key=lambda row: (-row["score"], row["chunk_id"]))
    return scored[:k]


def rrf(lexical: list[str], semantic: list[str], k: int = 10, constant: int = 60) -> list[dict]:
    """Reciprocal Rank Fusion over session IDs, with no content from other tenants."""
    scores: dict[str, float] = {}
    for ranking in (lexical, semantic):
        for rank, sid in enumerate(ranking, 1):
            scores[sid] = scores.get(sid, 0.0) + 1.0 / (constant + rank)
    return [
        {"session_id": sid, "score": score}
        for sid, score in sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:k]
    ]


def lexical_sessions(con: sqlite3.Connection, ws: str, query: str, k: int = 20) -> list[str]:
    phrase = '"' + query.replace('"', '""') + '"'
    return [row[0] for row in con.execute(
        """SELECT f.session_id FROM search_fts f
           JOIN session s ON s.id=f.session_id AND s.workspace_id=f.workspace_id
           WHERE search_fts MATCH ? AND f.workspace_id=? ORDER BY rank LIMIT ?""",
        (phrase, ws, k),
    )]
