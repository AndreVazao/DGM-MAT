from __future__ import annotations

import asyncio

import pytest

from core.provider_sync.governed_provider_service import GovernedProviderService
from core.provider_sync.provider_registry import ProviderRegistry
from core.provider_sync.provider_request_policy import ProviderRequestPolicy
from core.governance.provider_rate_control import ProviderRateControl
from core.providers.base.provider_base import ProviderBase, ProviderUnavailableError
from core.providers.openai.openai_provider import OpenAIProvider
from core.providers.chatgpt.chatgpt_provider import ChatGPTProvider
from core.providers.claude.claude_provider import ClaudeProvider
from core.providers.gemini.gemini_provider import GeminiProvider
from core.providers.grok.grok_provider import GrokProvider
from core.providers.deepseek.deepseek_provider import DeepSeekProvider
from core.providers.qwen.qwen_provider import QwenProvider
from core.providers.openrouter.openrouter_provider import OpenRouterProvider
from core.providers.z.z_provider import ZProvider
from core.providers.poisongpt.poisongpt_provider import PoisonGPTProvider
from core.providers.custom.custom_provider import CustomProvider
from core.providers.openwebui.openwebui_provider import OpenWebUIProvider
from core.providers.proxima.proxima_bridge import ProximaBridgeProvider
from core.providers.local_ai_fabric.open_webui_adapter import OpenWebUIAdapter
from core.providers.model_router import ModelRouter
from core.providers.local.ollama_adapter import OllamaProvider


PLACEHOLDERS = (
    OpenAIProvider, ChatGPTProvider, ClaudeProvider, GeminiProvider,
    GrokProvider, DeepSeekProvider, QwenProvider, OpenRouterProvider,
    ZProvider, PoisonGPTProvider, CustomProvider,
    OpenWebUIProvider, ProximaBridgeProvider,
)


@pytest.mark.parametrize("provider_type", PLACEHOLDERS)
def test_placeholder_adapters_are_unavailable_and_never_generate_success(provider_type, monkeypatch):
    provider = provider_type()

    def credential_access_is_a_bug(*_args, **_kwargs):
        raise AssertionError("placeholder adapters must not read credentials")

    monkeypatch.setattr(ProviderBase, "get_credential", credential_access_is_a_bug)
    health = provider.check_health()

    assert health["status"] == "unavailable"
    assert health["available"] is False
    assert health["reason"] == "transport_not_implemented"
    assert health["provenance"] is None
    assert provider.is_available() is False
    assert provider.transport_configured is False
    with pytest.raises(ProviderUnavailableError, match="no implemented execution transport"):
        asyncio.run(provider.chat([{"role": "user", "content": "hello"}]))


def test_placeholder_cannot_be_registered_even_with_persisted_or_manual_credentials():
    registry = ProviderRegistry()
    provider = OpenAIProvider()
    provider.config["api_key"] = "must-not-be-read"
    with pytest.raises(ValueError, match="no explicitly configured execution transport"):
        registry.register("openai", provider)
    assert registry.list_providers() == []


def test_chatgpt_authentication_never_opens_browser_or_claims_success(monkeypatch):
    provider = ChatGPTProvider()

    def browser_activity_is_a_bug(*_args, **_kwargs):
        raise AssertionError("authenticate must not launch a browser")

    monkeypatch.setattr("core.providers.chatgpt.chatgpt_provider.time.time", lambda: 1.0, raising=False)
    assert provider.authenticate() is False
    assert provider.availability_reason == "session_verification_not_implemented"
    assert provider.health_metrics["status"] == "unavailable"


def test_default_registry_does_not_register_placeholders_or_remote_nim(monkeypatch):
    from core.provider_sync import provider_registry as registry_module
    from core.provider_sync.provider_registry import initialize_default_providers

    registry = ProviderRegistry()
    monkeypatch.setattr(registry_module, "provider_registry", registry)
    monkeypatch.setattr(registry, "load_configs", lambda: None)
    monkeypatch.setenv("DGM_FCC_NVIDIA_ENABLED", "1")
    monkeypatch.delenv("DGM_OLLAMA_ENABLED", raising=False)
    monkeypatch.delenv("DGM_OLLAMA_BASE_URL", raising=False)
    monkeypatch.delenv("DGM_OLLAMA_MODEL", raising=False)

    initialize_default_providers()

    assert registry.list_providers() == []
    assert registry.get_provider("openai") is None
    assert registry.get_provider("chatgpt") is None
    assert registry.get_provider("nvidia_nim") is None


def test_explicit_ollama_registration_remains_loopback_only(monkeypatch):
    from core.provider_sync import provider_registry as registry_module
    from core.provider_sync.provider_registry import initialize_default_providers

    registry = ProviderRegistry()
    monkeypatch.setattr(registry_module, "provider_registry", registry)
    monkeypatch.setattr(registry, "load_configs", lambda: None)
    monkeypatch.setenv("DGM_OLLAMA_ENABLED", "1")
    monkeypatch.setenv("DGM_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("DGM_OLLAMA_MODEL", "qwen2.5:1.5b")
    monkeypatch.setenv("DGM_FCC_NVIDIA_ENABLED", "1")

    initialize_default_providers()

    provider = registry.get_provider("ollama")
    assert isinstance(provider, OllamaProvider)
    assert provider.transport_configured is True
    assert provider.local_only is True
    assert provider.config["billing_mode"] == "local_only"
    assert registry.list_providers() == ["ollama"]
    assert registry.get_provider("nvidia_nim") is None


def test_governed_generate_denies_placeholder_before_calling_adapter():
    registry = ProviderRegistry()
    provider = OpenAIProvider()
    registry._providers["openai"] = provider  # Simulate stale in-memory registration.
    policy = ProviderRequestPolicy(registry, ProviderRateControl(10))
    service = GovernedProviderService(policy)

    result = asyncio.run(service.execute_chat(
        provider_id="openai", request_id="request-placeholder",
        messages=[{"role": "user", "content": "hello"}],
    ))

    assert result.success is False
    assert result.code == "transport_not_implemented"
    assert result.response is None
    assert result.provenance is None


def test_paid_or_cloud_provider_never_becomes_routing_fallback():
    from core.provider_mesh.provider_orchestrator import ProviderOrchestrator
    from core.providers.performance.provider_routing_engine import ProviderRoutingEngine

    class PaidProvider(ProviderBase):
        def __init__(self):
            super().__init__("nvidia_nim")
            self.transport_configured = True
            self.health_metrics.update({"status": "ok", "last_check": 1})
            self.capabilities["cost_profile"] = "high"

        def is_available(self):
            return True

    paid = PaidProvider()
    routing = ProviderRoutingEngine([paid])
    with pytest.raises(RuntimeError, match="no_eligible_free_local_provider"):
        routing.route_request("coding")

    with pytest.raises(ProviderUnavailableError, match="remote/cloud providers"):
        asyncio.run(ProviderOrchestrator().chat_with_fallback(
            [{"role": "user", "content": "hello"}], preferred_provider="nvidia_nim",
        ))


def test_unconfigured_ollama_reports_not_configured_without_network(monkeypatch):
    monkeypatch.delenv("DGM_OLLAMA_ENABLED", raising=False)
    monkeypatch.delenv("DGM_OLLAMA_BASE_URL", raising=False)
    monkeypatch.delenv("DGM_OLLAMA_MODEL", raising=False)
    provider = OllamaProvider()
    health = provider.check_health()
    assert health["available"] is False
    assert health["status"] == "not_configured"
    assert health["reason"] == "not_configured"
    assert health["provenance"] is None


def test_openwebui_never_returns_placeholder_or_claims_model_inventory():
    adapter = OpenWebUIAdapter()
    assert adapter.transport_configured is False
    assert adapter.available is False
    assert adapter.provenance is None
    with pytest.raises(ProviderUnavailableError, match="no implemented transport"):
        adapter.list_models()
    with pytest.raises(ProviderUnavailableError, match="no implemented transport"):
        adapter.generate("model", "hello")


def test_legacy_model_router_never_routes_to_openai_or_cloud():
    class EmptyLocalFabric:
        def discover_local_models(self):
            return {}

    router = ModelRouter(EmptyLocalFabric())
    assert router.route_task("coding") is None
    assert router.route_task("planning") is None
    assert router.route_task("reasoning") is None
    assert all(
        not any(candidate.startswith("openai/") for candidate in candidates)
        for candidates in router.routing_table.values()
    )


def test_provider_ranker_excludes_registered_paid_cloud_adapters(monkeypatch):
    import core.provider_mesh.provider_ranker as ranker_module

    class PaidProvider(ProviderBase):
        def __init__(self):
            super().__init__("cloud-paid")
            self.transport_configured = True
            self.health_metrics.update({"status": "ok", "last_check": 1})
            self.capabilities.update({"coding": 1.0, "cost_profile": "high"})

        def is_available(self):
            return True

    registry = ProviderRegistry()
    provider = PaidProvider()
    registry._providers[provider.name] = provider
    monkeypatch.setattr(ranker_module, "provider_registry", registry)

    assert ranker_module.provider_ranker.rank_for_mission("coding") == []


def test_base_provider_without_transport_cannot_be_registered():
    registry = ProviderRegistry()
    with pytest.raises(ValueError, match="no explicitly configured execution transport"):
        registry.register("unknown", ProviderBase("unknown"))


@pytest.mark.parametrize("provider_type", (OpenWebUIProvider, ProximaBridgeProvider))
def test_bridge_adapters_never_claim_auth_sync_or_conversations(provider_type):
    provider = provider_type()
    assert provider.authenticate() is False
    assert provider.availability_reason == "session_verification_not_implemented"
    with pytest.raises(ProviderUnavailableError, match="no implemented execution transport"):
        provider.list_conversations()
    with pytest.raises(ProviderUnavailableError, match="no implemented execution transport"):
        provider.sync_conversation("any")


def test_custom_endpoint_config_never_enables_placeholder_success():
    provider = CustomProvider()
    provider.config["endpoint"] = "https://example.invalid/v1"
    health = provider.check_health()
    assert health["status"] == "unavailable"
    assert health["available"] is False
    assert provider.is_available() is False
    with pytest.raises(ProviderUnavailableError, match="no implemented execution transport"):
        asyncio.run(provider.chat([{"role": "user", "content": "hello"}]))


def test_routing_failover_never_falls_back_to_cloud_and_routes_local():
    from core.providers.performance.provider_routing_engine import ProviderRoutingEngine

    class Cloud(ProviderBase):
        def __init__(self):
            super().__init__("claude")
            self.transport_configured = True
            self.config.update({"billing_mode": "paid", "cost_verified": True})
            self.health_metrics.update({"status": "ok", "last_check": 1})

        def is_available(self):
            return True

    class Local(ProviderBase):
        def __init__(self):
            super().__init__("ollama")
            self.transport_configured = True
            self.local_only = True
            self.config.update({"billing_mode": "local_only", "cost_verified": True})
            self.health_metrics.update({"status": "ok", "last_check": 1})

        def is_available(self):
            return True

    engine = ProviderRoutingEngine([Cloud(), Local()])
    assert engine.route_request("coding").name == "ollama"
    assert engine.handle_failover("chatgpt", "coding").name == "ollama"
    with pytest.raises(RuntimeError, match="no_eligible_free_local_provider"):
        ProviderRoutingEngine([Cloud()]).handle_failover("chatgpt", "coding")


def test_adaptive_router_never_returns_cloud_model(monkeypatch):
    from core.autonomy.continuous_runtime.adaptive_router import AdaptiveRouter

    for key in ("DGM_OLLAMA_ENABLED", "DGM_OLLAMA_BASE_URL", "DGM_OLLAMA_MODEL"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(RuntimeError, match="no_eligible_free_local_provider"):
        AdaptiveRouter().route_request({})
    monkeypatch.setenv("DGM_OLLAMA_ENABLED", "1")
    monkeypatch.setenv("DGM_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("DGM_OLLAMA_MODEL", "qwen2.5:1.5b")
    assert AdaptiveRouter().route_request({}) == "ollama"
