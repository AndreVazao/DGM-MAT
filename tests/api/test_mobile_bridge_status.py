from __future__ import annotations

from core.api import mobile_bridge
from unittest.mock import patch


def test_mobile_status_distinguishes_healthy_api_from_missing_ai_engine(monkeypatch):
    monkeypatch.setattr(
        mobile_bridge,
        "_tailscale_identity",
        lambda: {"online": False, "hostname": None, "dns_name": None, "ipv4": None, "https_endpoint": None},
    )
    monkeypatch.setattr(mobile_bridge, "_ollama_status", lambda: {"available": False, "models": []})
    monkeypatch.setattr(
        mobile_bridge.service,
        "governed_chat_status",
        lambda: {"enabled": False, "available": False, "reason": "disabled_by_configuration"},
    )

    result = mobile_bridge.get_mobile_status()

    assert result["api_status"] == "ready"
    assert result["status"] == "degraded"
    assert result["ai_ready"] is False
    assert result["ai_mode"] == "not-configured"


def test_mobile_status_reports_ready_when_a_governed_provider_is_available(monkeypatch):
    monkeypatch.setattr(
        mobile_bridge,
        "_tailscale_identity",
        lambda: {"online": False, "hostname": None, "dns_name": None, "ipv4": None, "https_endpoint": None},
    )
    monkeypatch.setattr(mobile_bridge, "_ollama_status", lambda: {"available": False, "models": []})
    monkeypatch.setattr(
        mobile_bridge.service,
        "governed_chat_status",
        lambda: {"enabled": True, "available": True, "provider_id": "nvidia_nim", "reason": "ready"},
    )

    result = mobile_bridge.get_mobile_status()

    assert result["api_status"] == "ready"
    assert result["status"] == "ready"
    assert result["ai_ready"] is True
    assert result["ai_mode"] == "governed-provider"


def test_ollama_status_disabled_or_incomplete_never_probes(monkeypatch):
    from core.providers.local.ollama_adapter import OllamaProvider

    monkeypatch.delenv("DGM_OLLAMA_ENABLED", raising=False)
    monkeypatch.setenv("DGM_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("DGM_OLLAMA_MODEL", "qwen2.5:1.5b")
    with patch.object(OllamaProvider, "check_health", side_effect=AssertionError("network probe")):
        disabled = mobile_bridge._ollama_status()
    assert disabled["available"] is False
    assert disabled["reason"] == "disabled"

    monkeypatch.setenv("DGM_OLLAMA_ENABLED", "1")
    monkeypatch.delenv("DGM_OLLAMA_MODEL", raising=False)
    with patch.object(OllamaProvider, "check_health", side_effect=AssertionError("network probe")):
        incomplete = mobile_bridge._ollama_status()
    assert incomplete["available"] is False
    assert incomplete["reason"] == "configuration_incomplete"


def test_ollama_status_requires_exact_configured_model(monkeypatch):
    from core.providers.local.ollama_adapter import OllamaProvider

    monkeypatch.setenv("DGM_OLLAMA_ENABLED", "1")
    monkeypatch.setenv("DGM_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("DGM_OLLAMA_MODEL", "required:exact")
    monkeypatch.setattr(OllamaProvider, "check_health", lambda self: {
        "available": False, "models": ["different:latest"],
        "error_code": "OLLAMA_MODEL_NOT_FOUND",
    })
    result = mobile_bridge._ollama_status()
    assert result["available"] is False
    assert result["model"] == "required:exact"
    assert result["reason"] == "OLLAMA_MODEL_NOT_FOUND"
    assert result["provenance"] is None


def test_ollama_status_available_reports_exact_model_provenance(monkeypatch):
    from core.providers.local.ollama_adapter import OllamaProvider

    monkeypatch.setenv("DGM_OLLAMA_ENABLED", "1")
    monkeypatch.setenv("DGM_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("DGM_OLLAMA_MODEL", "required:exact")
    monkeypatch.setattr(OllamaProvider, "check_health", lambda self: {
        "available": True, "models": ["other:latest", "required:exact"],
        "model": "required:exact",
    })
    result = mobile_bridge._ollama_status()
    assert result["available"] is True
    assert result["provenance"]["provider"] == "ollama"
    assert result["provenance"]["model"] == "required:exact"
    assert result["provenance"]["scope"] == "loopback_only"
