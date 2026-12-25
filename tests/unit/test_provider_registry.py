import json

import pytest

from core.provider_sync.provider_registry import ProviderRegistry
from core.providers.base.provider_base import ProviderBase
from core.storage.storage_manager import storage_manager


def test_provider_registry_persistence(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_manager, "base_path", tmp_path)
    registry = ProviderRegistry()
    registry.config_file = "test_providers.json"

    class MockProvider(ProviderBase):
        def __init__(self):
            super().__init__("test_p")
            self.transport_configured = True
            self.config = {"key": "val"}

    registry.register("test_p", MockProvider())
    registry.save_configs()

    path = storage_manager.get_path("governance", "test_providers.json")
    assert path.exists()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == {"test_p": {"key": "val"}}


def test_provider_registry_rejects_untyped_adapter():
    registry = ProviderRegistry()

    class InvalidProvider:
        name = "invalid"
        config = {}

    with pytest.raises(TypeError, match="ProviderBase"):
        registry.register("invalid", InvalidProvider())


def test_default_initialization_does_not_register_unconfigured_ollama(monkeypatch):
    from core.provider_sync import provider_registry as registry_module
    from core.provider_sync.provider_registry import initialize_default_providers
    monkeypatch.setattr(registry_module.provider_registry, "_providers", {})
    monkeypatch.delenv("DGM_OLLAMA_ENABLED", raising=False)
    monkeypatch.delenv("DGM_OLLAMA_BASE_URL", raising=False)
    monkeypatch.delenv("DGM_OLLAMA_MODEL", raising=False)
    monkeypatch.setattr(registry_module.storage_manager, "read_data", lambda *_args: "")
    initialize_default_providers()
    assert registry_module.provider_registry.get_provider("ollama") is None


def test_default_initialization_registers_only_explicit_loopback_ollama(monkeypatch):
    from core.provider_sync import provider_registry as registry_module
    from core.provider_sync.provider_registry import initialize_default_providers
    monkeypatch.setattr(registry_module.provider_registry, "_providers", {})
    monkeypatch.setenv("DGM_OLLAMA_ENABLED", "1")
    monkeypatch.setenv("DGM_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("DGM_OLLAMA_MODEL", "qwen2.5:1.5b")
    monkeypatch.setattr(registry_module.storage_manager, "read_data", lambda *_args: "")
    initialize_default_providers()
    provider = registry_module.provider_registry.get_provider("ollama")
    assert provider is not None
    assert provider.config["model"] == "qwen2.5:1.5b"
    assert provider.config["base_url"] == "http://127.0.0.1:11434"


def test_default_initialization_rejects_non_loopback_ollama_host(monkeypatch):
    from core.provider_sync import provider_registry as registry_module
    from core.provider_sync.provider_registry import initialize_default_providers
    monkeypatch.setattr(registry_module.provider_registry, "_providers", {})
    monkeypatch.setenv("DGM_OLLAMA_ENABLED", "1")
    monkeypatch.setenv("DGM_OLLAMA_BASE_URL", "http://192.168.1.50:11434")
    monkeypatch.setenv("DGM_OLLAMA_MODEL", "qwen2.5:1.5b")
    monkeypatch.setattr(registry_module.storage_manager, "read_data", lambda *_args: "")
    initialize_default_providers()
    assert registry_module.provider_registry.get_provider("ollama") is None


def test_default_initialization_replaces_stale_ollama_configuration(monkeypatch):
    from core.provider_sync import provider_registry as registry_module
    from core.provider_sync.provider_registry import initialize_default_providers
    monkeypatch.setattr(registry_module.provider_registry, "_providers", {})
    monkeypatch.setattr(registry_module.storage_manager, "read_data", lambda *_args: "")
    monkeypatch.setenv("DGM_OLLAMA_ENABLED", "1")
    monkeypatch.setenv("DGM_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("DGM_OLLAMA_MODEL", "model-a")
    initialize_default_providers()
    assert registry_module.provider_registry.get_provider("ollama").config["model"] == "model-a"
    monkeypatch.setenv("DGM_OLLAMA_MODEL", "model-b")
    initialize_default_providers()
    assert registry_module.provider_registry.get_provider("ollama").config["model"] == "model-b"
    monkeypatch.setenv("DGM_OLLAMA_BASE_URL", "http://192.168.1.50:11434")
    initialize_default_providers()
    assert registry_module.provider_registry.get_provider("ollama") is None
