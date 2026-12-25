import pytest

from core.provider_sync.provider_registry import (
    provider_registry,
    initialize_default_providers,
)
from core.provider_mesh.provider_orchestrator import ProviderOrchestrator
from core.provider_mesh.capability_router import capability_router
from core.providers.base.provider_base import ProviderBase


@pytest.fixture(autouse=True)
def setup_providers(monkeypatch):
    # Ollama is registered only with explicit loopback host/model configuration.
    monkeypatch.setattr(provider_registry, "_providers", {})
    monkeypatch.setenv("DGM_OLLAMA_ENABLED", "1")
    monkeypatch.setenv("DGM_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("DGM_OLLAMA_MODEL", "llama3.2:1b")
    from core.storage.storage_manager import storage_manager
    monkeypatch.setattr(storage_manager, "read_data", lambda *_args: "")
    initialize_default_providers()


class PlaceholderProvider(ProviderBase):
    def __init__(self):
        super().__init__("placeholder")
        self.transport_configured = False
        self.availability_reason = "transport_not_implemented"

    async def chat(self, messages, **kwargs):
        raise RuntimeError("transport_not_implemented")


def test_discovery():
    providers = provider_registry.list_providers()
    assert providers == ["ollama"]
    assert "openai" not in providers
    assert "chatgpt" not in providers


def test_routing():
    ollama = provider_registry.get_provider("ollama")
    ollama.update_capabilities(coding=0.9)
    ollama.health_metrics["last_check"] = 1
    ollama.health_metrics["status"] = "ok"

    assert capability_router.select_best_provider("coding") == "ollama"


@pytest.mark.asyncio
async def test_fallback_never_uses_placeholder_or_cloud_provider():
    with pytest.raises(ValueError, match="execution transport"):
        provider_registry.register("placeholder", PlaceholderProvider())

    orchestrator = ProviderOrchestrator()
    with pytest.raises(RuntimeError, match="fallback_policy_free_local_only|provider_not_registered"):
        await orchestrator.chat_with_fallback(
            [{"role": "user", "content": "hi"}],
            preferred_provider="nvidia_nim",
        )
