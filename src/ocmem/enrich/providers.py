"""Offline/mock providers and a Chat Completions client with network blocked by default.

No vendor is hardcoded: the endpoint, the model and the credential are supplied
through configuration, so any Chat Completions-compatible service works.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
import os
from typing import Any, Iterable, Protocol
import urllib.request

from .digest import build_evidence_index, estimate_tokens
from .redaction import SecretRedactor


def _env(*names: str, default: str = "") -> str:
    """Return the first non-empty environment value among ``names``.

    Later names are legacy aliases kept so existing setups keep working.
    """
    for name in names:
        value = os.environ.get(name, "")
        if value:
            return value
    return default


@dataclass(frozen=True)
class ProviderRequest:
    model: str
    messages: list[dict[str, str]]
    max_output_tokens: int
    temperature: float = 0.0
    response_format: dict[str, Any] | None = None
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderResponse:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float


class Provider(Protocol):
    def complete(self, request: ProviderRequest) -> ProviderResponse: ...


class NetworkDisabledError(RuntimeError):
    pass


class RedactingProvider:
    """Final barrier: no provider ever receives text that skipped the local redactor."""

    def __init__(self, provider: Provider, redactor: SecretRedactor) -> None:
        self.provider = provider
        self.redactor = redactor

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        safe_messages: list[dict[str, str]] = []
        for message in request.messages:
            content = self.redactor.redact(message["content"]).text
            self.redactor.assert_safe(content)
            safe_messages.append({**message, "content": content})
        safe_request = replace(request, messages=safe_messages)
        # Extra serialized check, guarding against future adapter changes.
        serialized = json.dumps(safe_request.messages, ensure_ascii=False)
        self.redactor.assert_safe(serialized)
        return self.provider.complete(safe_request)


class MockProvider:
    """Deterministic valid response, or pre-programmed responses for tests."""

    def __init__(self, responses: Iterable[str | dict[str, Any]] | None = None) -> None:
        self.responses = list(responses or [])
        self.requests: list[ProviderRequest] = []

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.requests.append(request)
        if self.responses:
            response = self.responses.pop(0)
            text = response if isinstance(response, str) else json.dumps(response, ensure_ascii=False)
        else:
            text = json.dumps(self._from_digest(request), ensure_ascii=False)
        input_tokens = sum(estimate_tokens(message["content"]) for message in request.messages)
        return ProviderResponse(
            text=text,
            model=request.model,
            input_tokens=input_tokens,
            output_tokens=estimate_tokens(text),
            cost_usd=0.0,
        )

    def _from_digest(self, request: ProviderRequest) -> dict[str, Any]:
        user_prompt = request.messages[-1]["content"]
        start_marker = "DIGEST_JSON_BEGIN\n"
        end_marker = "\nDIGEST_JSON_END"
        start = user_prompt.rfind(start_marker)
        end = user_prompt.rfind(end_marker)
        if start < 0 or end < start:
            raise ValueError("MockProvider requires a delimited digest")
        raw_digest = user_prompt[start + len(start_marker) : end]
        digest = json.loads(raw_digest)
        index = build_evidence_index(digest)
        if not index:
            raise ValueError("MockProvider does not generate cards without evidence")
        message_id, texts = next(iter(sorted(index.items())))
        quote = texts[0][:160]
        evidence = {
            "session_id": digest["session_id"],
            "workspace_id": digest["workspace_id"],
            "message_id": message_id,
            "quote": quote,
        }
        return {
            "session_id": digest["session_id"],
            "workspace_id": digest["workspace_id"],
            "objetivo": {
                "texto": "Digest received by MockProvider; no new knowledge was inferred.",
                "evidencia": evidence,
                "confianza": 0.2,
            },
            "problemas": [],
            "soluciones": [],
            "decisiones": [],
            "decisiones_descartadas": [],
            "errores": [],
            "pendientes": [],
            "reutilizable": [],
            "relacionadas": [],
            "confianza": 0.2,
        }


def estimate_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    pricing: tuple[float, float],
) -> float:
    input_rate, output_rate = pricing
    return (input_tokens * input_rate + output_tokens * output_rate) / 1_000_000


class ChatCompletionsProvider:
    """Chat Completions client configured entirely through the environment.

    Besides an API key it requires ``OCMEM_ENRICH_ALLOW_NETWORK=1``. This prevents
    a dry run or an incomplete configuration from causing accidental spend.

    Configuration (first non-empty value wins):

    * ``OCMEM_LLM_BASE_URL`` (legacy ``OCMEM_OPENAI_BASE_URL``)
    * ``OCMEM_LLM_API_KEY`` (legacy ``OCMEM_OPENAI_API_KEY``)
    * ``OCMEM_LLM_MODEL`` (legacy ``OCMEM_OPENAI_MODEL``)
    * ``OCMEM_LLM_TIMEOUT`` (legacy ``OCMEM_OPENAI_TIMEOUT``)
    """

    def __init__(
        self,
        *,
        model: str | None = None,
        pricing: tuple[float, float] = (0.0, 0.0),
        timeout_seconds: float | None = None,
    ) -> None:
        self.model = model or _env("OCMEM_LLM_MODEL", "OCMEM_OPENAI_MODEL")
        self.base_url = _env("OCMEM_LLM_BASE_URL", "OCMEM_OPENAI_BASE_URL")
        self.api_key = _env("OCMEM_LLM_API_KEY", "OCMEM_OPENAI_API_KEY")
        self.pricing = pricing
        self.timeout_seconds = timeout_seconds or float(_env("OCMEM_LLM_TIMEOUT", "OCMEM_OPENAI_TIMEOUT", default="60"))

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        if os.environ.get("OCMEM_ENRICH_ALLOW_NETWORK") != "1":
            raise NetworkDisabledError(
                "LLM network access is disabled: set OCMEM_ENRICH_ALLOW_NETWORK=1 only for an approved real run"
            )
        if not self.base_url:
            raise ValueError(
                "Missing endpoint: set OCMEM_LLM_BASE_URL to your Chat Completions-compatible base URL"
            )
        if not self.api_key:
            raise ValueError("Missing credential: set OCMEM_LLM_API_KEY")
        model = request.model or self.model
        if not model:
            raise ValueError("Missing model: set OCMEM_LLM_MODEL or pass a model explicitly")
        payload: dict[str, Any] = {
            "model": model,
            "messages": request.messages,
            "temperature": request.temperature,
            "max_tokens": request.max_output_tokens,
        }
        if request.response_format:
            payload["response_format"] = request.response_format
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        http_request = urllib.request.Request(
            self.base_url.rstrip("/") + "/chat/completions",
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(http_request, timeout=self.timeout_seconds) as response:
            result = json.loads(response.read().decode("utf-8"))
        text = result["choices"][0]["message"]["content"]
        if not isinstance(text, str):
            raise ValueError("The provider returned non-textual content")
        usage = result.get("usage", {})
        input_tokens = int(usage.get("prompt_tokens") or sum(estimate_tokens(m["content"]) for m in request.messages))
        output_tokens = int(usage.get("completion_tokens") or estimate_tokens(text))
        cost = estimate_cost_usd(model, input_tokens, output_tokens, self.pricing)
        return ProviderResponse(
            text=text,
            model=str(result.get("model") or model),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
        )


# Backwards-compatible alias: the previous name described a vendor, while the
# implementation has always been a generic Chat Completions client.
OpenAICompatibleProvider = ChatCompletionsProvider
