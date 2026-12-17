"""Generation, one bounded retry, and rejection of invalid evidence."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Mapping

from .config import GenerationConfig
from .contract import (
    FICHA_SCHEMA,
    SYSTEM_PROMPT,
    FichaValidationError,
    decode_json_object,
    validate_ficha,
    validate_schema,
)
from .digest import digest_as_prompt
from .providers import Provider, ProviderRequest, ProviderResponse


@dataclass(frozen=True)
class GenerationResult:
    ficha: dict[str, Any]
    raw_text: str
    model: str
    attempts: int
    input_tokens: int
    output_tokens: int
    cost_usd: float
    requested_model: str | None = None


class FichaGenerator:
    def __init__(
        self,
        provider: Provider,
        *,
        model: str,
        generation: GenerationConfig | None = None,
    ) -> None:
        self.provider = provider
        self.model = model
        self.generation = generation or GenerationConfig()

    def _request(self, digest: dict[str, Any]) -> ProviderRequest:
        prompt = (
            "Extract the card for this single session. The JSON Schema contract is:\n"
            + json.dumps(FICHA_SCHEMA, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            + "\nDIGEST_JSON_BEGIN\n"
            + digest_as_prompt(digest)
            + "\nDIGEST_JSON_END"
        )
        return ProviderRequest(
            model=self.model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            max_output_tokens=self.generation.max_output_tokens,
            temperature=self.generation.temperature,
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "ficha_sesion", "strict": True, "schema": FICHA_SCHEMA},
            },
            metadata={
                "session_id": str(digest["session_id"]),
                "workspace_id": str(digest["workspace_id"]),
            },
        )

    def generate(
        self,
        digest: dict[str, Any],
        related_workspaces: Mapping[str, str],
    ) -> GenerationResult:
        request = self._request(digest)
        total_input = 0
        total_output = 0
        total_cost = 0.0
        last_model = self.model
        last_raw = ""
        last_errors: list[str] = []

        for attempt in range(1, self.generation.max_json_repairs + 2):
            response = self.provider.complete(request)
            last_model = response.model
            last_raw = response.text
            total_input += response.input_tokens
            total_output += response.output_tokens
            total_cost += response.cost_usd
            try:
                value = decode_json_object(response.text)
            except (json.JSONDecodeError, ValueError) as exc:
                last_errors = [f"Invalid JSON: {exc}"]
            else:
                schema_errors = validate_schema(value)
                if schema_errors:
                    last_errors = schema_errors
                else:
                    # Errores de evidencia/tenant son seguridad, no formato: no
                    # se paga un reintento ni se intenta reinterpretar la cita.
                    ficha = validate_ficha(value, digest, related_workspaces)
                    return GenerationResult(
                        ficha=ficha,
                        raw_text=response.text,
                        model=response.model,
                        attempts=attempt,
                        input_tokens=total_input,
                        output_tokens=total_output,
                        cost_usd=total_cost,
                        requested_model=self.model,
                    )
            if attempt <= self.generation.max_json_repairs:
                repair_text = (
                    "The previous answer did not satisfy the contract. Fix only the JSON, "
                    "without adding facts or new evidence. Errors:\n"
                    + json.dumps(last_errors[:20], ensure_ascii=False)
                    + "\nRESPUESTA_INVALIDA_BEGIN\n"
                    + last_raw
                    + "\nRESPUESTA_INVALIDA_END\n"
                    + request.messages[-1]["content"]
                )
                request = ProviderRequest(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": repair_text},
                    ],
                    max_output_tokens=self.generation.max_output_tokens,
                    temperature=0.0,
                    response_format=request.response_format,
                    metadata=request.metadata,
                )
        raise FichaValidationError(last_errors or ["invalid response"])
