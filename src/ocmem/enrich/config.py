"""Typed configuration with no external dependencies."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class DigestConfig:
    max_tokens: int = 8000
    first_prompt_tokens: int = 800
    user_prompt_tokens: int = 200
    assistant_message_tokens: int = 600
    latest_message_tokens: int = 400
    tool_input_tokens: int = 100
    error_tokens: int = 160
    max_user_prompts: int = 100
    max_tools: int = 40
    max_files: int = 60
    max_errors: int = 30
    max_latest_messages: int = 6
    max_children: int = 20

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "DigestConfig":
        return cls(**{key: int(value[key]) for key in cls.__dataclass_fields__ if key in value})

    def fingerprint(self) -> dict[str, int]:
        return {key: getattr(self, key) for key in sorted(self.__dataclass_fields__)}


@dataclass(frozen=True)
class GenerationConfig:
    max_output_tokens: int = 1600
    temperature: float = 0.0
    max_json_repairs: int = 1

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "GenerationConfig":
        return cls(
            max_output_tokens=int(value.get("max_output_tokens", 1600)),
            temperature=float(value.get("temperature", 0.0)),
            max_json_repairs=min(1, max(0, int(value.get("max_json_repairs", 1)))),
        )


@dataclass(frozen=True)
class BatchConfig:
    pilot_size: int = 10
    min_messages: int = 3
    max_cost_usd: float = 3.0

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "BatchConfig":
        return cls(
            pilot_size=int(value.get("pilot_size", 10)),
            min_messages=int(value.get("min_messages", 3)),
            max_cost_usd=float(value.get("max_cost_usd", 3.0)),
        )


@dataclass(frozen=True)
class EnrichConfig:
    enrich_version: int = 1
    provider: str = "mock"
    model: str = "mock-offline"
    models: dict[str, dict[str, float]] | None = None
    digest: DigestConfig = DigestConfig()
    generation: GenerationConfig = GenerationConfig()
    batch: BatchConfig = BatchConfig()
    redaction: dict[str, bool] | None = None

    @classmethod
    def load(cls, path: str | Path) -> "EnrichConfig":
        source = Path(path)
        if not source.exists():
            # Fresh clones only ship the documented example configuration.
            example = source.with_name(source.stem + ".example" + source.suffix)
            if example.exists():
                source = example
        with source.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
        return cls(
            enrich_version=int(raw.get("enrich_version", 1)),
            provider=str(raw.get("provider", "mock")),
            model=str(raw.get("model", "mock-offline")),
            models=raw.get("models", {}),
            digest=DigestConfig.from_dict(raw.get("digest", {})),
            generation=GenerationConfig.from_dict(raw.get("generation", {})),
            batch=BatchConfig.from_dict(raw.get("batch", {})),
            redaction=raw.get("redaction", {}),
        )

    def pricing(self, model: str) -> tuple[float, float]:
        model_data = (self.models or {}).get(model)
        if not model_data:
            raise ValueError(
                f"No pricing configured for {model!r}; add it to config/enriquecimiento.json"
            )
        return (
            float(model_data.get("input_usd_per_million", 0.0)),
            float(model_data.get("output_usd_per_million", 0.0)),
        )

    @property
    def use_project_redactor(self) -> bool:
        return bool((self.redaction or {}).get("use_project_adapter", True))

    @property
    def log_redactions(self) -> bool:
        return bool((self.redaction or {}).get("log_events", True))
