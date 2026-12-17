"""Compatibility import for the canonical, loopback-only Ollama adapter."""
from core.providers.local.ollama_adapter import (
    OllamaProvider,
    OllamaError,
    OllamaModelNotFoundError,
    OllamaProtocolError,
    OllamaResponseTooLargeError,
    OllamaTimeoutError,
    OllamaUnavailableError,
)

__all__ = [
    "OllamaProvider",
    "OllamaError",
    "OllamaModelNotFoundError",
    "OllamaProtocolError",
    "OllamaResponseTooLargeError",
    "OllamaTimeoutError",
    "OllamaUnavailableError",
]
