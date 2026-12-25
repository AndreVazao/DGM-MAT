from typing import List, Dict, Any, Optional
import time
from core.observability.logger import dgm_logger
from core.provider_mesh.consensus_engine import ConsensusEngine
from core.provider_mesh.provider_ranker import ProviderRanker
from core.provider_sync.provider_registry import provider_registry

class ProviderOrchestrator:
    """The master controller for the provider cognitive mesh."""
    def __init__(self):
        self.consensus = ConsensusEngine()
        self.ranker = ProviderRanker()
        self.last_execution_provenance = None

    async def chat_with_fallback(self, messages: List[Dict[str, str]], preferred_provider: Optional[str] = None, **kwargs) -> str:
        """Use only a verified, explicitly configured local zero-token transport.

        This legacy facade is intentionally not a cloud/free-tier router. It never
        iterates a provider priority list and never retries against another provider.
        """
        from core.providers.base.provider_base import ProviderUnavailableError

        if preferred_provider not in (None, "ollama"):
            raise ProviderUnavailableError("fallback_policy_free_local_only: remote/cloud providers are not eligible")
        provider = provider_registry.get_provider("ollama")
        if provider is None:
            raise ProviderUnavailableError("provider_not_registered: ollama")
        if (
            getattr(provider, "transport_configured", False) is not True
            or getattr(provider, "local_only", False) is not True
            or provider.config.get("billing_mode") != "local_only"
            or provider.config.get("cost_verified") is not True
        ):
            raise ProviderUnavailableError("fallback_policy_free_local_only: verified local transport required")
        if provider.is_available() is not True:
            health = provider.check_health()
            if health.get("available") is not True:
                reason = health.get("reason") or health.get("error_code") or "provider_unavailable"
                raise ProviderUnavailableError(str(reason))
        metadata_chat = getattr(provider, "chat_with_metadata", None)
        if not callable(metadata_chat):
            raise ProviderUnavailableError("provider_provenance_unavailable")
        try:
            generated = await metadata_chat(messages, **kwargs)
        except Exception as exc:
            raise ProviderUnavailableError("ollama_execution_failed") from exc
        if not isinstance(generated, dict):
            raise ProviderUnavailableError("invalid_provider_response")
        response = generated.get("response")
        provenance = generated.get("provenance")
        if not isinstance(response, str) or not response.strip():
            raise ProviderUnavailableError("invalid_provider_response")
        if (
            not isinstance(provenance, dict)
            or provenance.get("provider") != "ollama"
            or provenance.get("model") != provider.config.get("model")
            or provenance.get("transport") != "http"
            or provenance.get("scope") != "loopback_only"
        ):
            raise ProviderUnavailableError("invalid_provider_provenance")
        self.last_execution_provenance = dict(provenance)
        return response

    async def orchestrate_reasoning(self, query: str) -> str:
        dgm_logger.info(f"ProviderOrchestrator: Orchestrating multi-provider reasoning for: {query}")
        # Phase 42.2 expansion: multiple providers then consensus
        messages = [{"role": "user", "content": query}]
        # For simplicity, we use fallback chat for now
        return await self.chat_with_fallback(messages)

# Singleton
provider_orchestrator = ProviderOrchestrator()
