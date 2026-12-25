import time
from typing import List, Dict, Any
from core.providers.base.provider_base import ProviderBase, ProviderUnavailableError


class PoisonGPTProvider(ProviderBase):
    """Experimental compatibility adapter; no execution transport is implemented."""

    def __init__(self):
        super().__init__("poisongpt")
        self.capabilities.update({
            "coding": 0.0, "reasoning": 0.0, "speed": 0.0,
            "context_size": 0, "cost_profile": "unknown",
        })
        self.transport_configured = False
        self.availability_reason = "transport_not_implemented"

    async def chat(self, messages: List[Dict[str, str]], **kwargs) -> str:
        raise ProviderUnavailableError("PoisonGPT has no implemented execution transport.")

    def check_health(self) -> Dict[str, Any]:
        now = time.time()
        self.health_metrics["last_check_attempt"] = now
        self.health_metrics["last_check"] = now
        self.health_metrics["status"] = "unavailable"
        self.health_metrics["last_error_code"] = "TRANSPORT_NOT_IMPLEMENTED"
        return {
            "provider": self.name, "status": "unavailable", "available": False,
            "reason": self.availability_reason, "error_code": "TRANSPORT_NOT_IMPLEMENTED",
            "provenance": None,
        }
