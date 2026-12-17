from typing import Dict, Any, Optional
from core.observability.logger import dgm_logger
from .ollama_adapter import OllamaAdapter
from .open_webui_adapter import OpenWebUIAdapter

class LocalAIFabric:
    """
    Unified access layer for local AI providers.
    """
    def __init__(self):
        self.providers = {"open_webui": OpenWebUIAdapter()}
        import os
        if (
            os.getenv("DGM_OLLAMA_ENABLED", "0").strip() == "1"
            and os.getenv("DGM_OLLAMA_BASE_URL", "").strip()
            and os.getenv("DGM_OLLAMA_MODEL", "").strip()
        ):
            try:
                adapter = OllamaAdapter()
                if adapter.provider.config.get("configured") is True:
                    self.providers["ollama"] = adapter
            except (TypeError, ValueError):
                # Unsafe or incomplete local configuration is never registered.
                pass

    def get_provider(self, name: str):
        return self.providers.get(name)

    def discover_local_models(self) -> Dict[str, Any]:
        """Scans all registered local providers for available models."""
        available = {}
        for name, provider in self.providers.items():
            try:
                models = provider.list_models()
                available[name] = models
            except Exception as e:
                dgm_logger.warning(f"LocalAIFabric: Failed to list models for {name}: {e}")
        return available
