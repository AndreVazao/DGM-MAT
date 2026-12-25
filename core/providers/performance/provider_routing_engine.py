from typing import List, Dict, Any, Optional
from core.providers.base.provider_base import ProviderBase
from core.observability.logger import dgm_logger
from core.providers.performance.provider_capability_matrix import capability_matrix

class ProviderRoutingEngine:
    """
    Intelligent Provider Routing Engine - Phase 42.3-LITE.
    Routes tasks based on capability, health, and latency.
    """
    def __init__(self, providers: List[ProviderBase]):
        self.providers = {p.name: p for p in providers}

    @staticmethod
    def _eligible_local(provider: ProviderBase) -> bool:
        config = getattr(provider, "config", {})
        return (
            getattr(provider, "transport_configured", False) is True
            and getattr(provider, "local_only", False) is True
            and isinstance(config, dict)
            and config.get("billing_mode") == "local_only"
            and config.get("cost_verified") is True
        )

    def route_request(self, task_type: str, required_capability: Optional[str] = None) -> ProviderBase:
        """
        Routes a request using capability matrix and health checks.
        """
        cap = required_capability or task_type
        fallback_chain = capability_matrix.get_fallback_chain(cap)
        # The legacy capability chain names cloud adapters and omits the
        # only eligible local provider; eligibility, not the chain, decides.
        candidates = list(dict.fromkeys([*fallback_chain, *self.providers]))

        for provider_name in candidates:
            provider = self.providers.get(provider_name)
            if provider and self._eligible_local(provider) and provider.is_available():
                dgm_logger.info(f"RoutingEngine: Routed {task_type} to {provider_name}")
                return provider

        # No generic fallback: it could silently select a paid/cloud provider.
        raise RuntimeError("no_eligible_free_local_provider")

    def handle_failover(self, failed_provider_name: str, task_type: str) -> ProviderBase:
        """Handles failover by picking the next best provider in the chain."""
        dgm_logger.warning(f"RoutingEngine: Handling failover for {failed_provider_name} ({task_type})")

        fallback_chain = capability_matrix.get_fallback_chain(task_type)
        candidates = list(dict.fromkeys([*fallback_chain, *self.providers]))
        found_current = failed_provider_name not in candidates

        for provider_name in candidates:
            if provider_name == failed_provider_name:
                found_current = True
                continue

            if found_current:
                provider = self.providers.get(provider_name)
                if provider and self._eligible_local(provider) and provider.is_available():
                    dgm_logger.info(f"RoutingEngine: Failover routed to {provider_name}")
                    return provider

        return self.route_request(task_type)
