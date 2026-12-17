"""Compatibility facade over the canonical safe Ollama provider."""
from __future__ import annotations

from core.providers.local.ollama_adapter import OllamaProvider


class OllamaAdapter:
    """Small legacy facade; all network and validation logic lives in OllamaProvider."""

    def __init__(self, base_url: str | None = None, model: str | None = None):
        self.provider = OllamaProvider(base_url=base_url, model=model)

    def list_models(self) -> list[str]:
        health = self.provider.check_health()
        return list(health.get("models", [])) if health.get("available") else []

    def generate(self, model: str, prompt: str, **kwargs) -> str:
        return self.provider.generate(
            [{"role": "user", "content": prompt}],
            model=model,
            **kwargs,
        )
