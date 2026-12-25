from typing import List, Dict, Any, Optional
from core.providers.base.provider_base import ProviderBase, ProviderUnavailableError
import time

class ChatGPTProvider(ProviderBase):
    """Compatibility adapter disabled until a real transport is implemented."""

    UNAVAILABLE_REASON = "transport_not_implemented"

    def __init__(self):
        super().__init__("chatgpt")
        self.capabilities.update({
            "coding": 0.0, "reasoning": 0.0, "speed": 0.0,
            "context_size": 0, "cost_profile": "unknown",
        })
        self.transport_configured = False
        self.availability_reason = self.UNAVAILABLE_REASON
        self.health_metrics["status"] = "unavailable"
        self.health_metrics["last_error_code"] = "TRANSPORT_NOT_IMPLEMENTED"

    def authenticate(self) -> bool:
        """Authentication is unavailable until a verifiable, user-authorized session adapter exists."""
        self.availability_reason = "session_verification_not_implemented"
        self.health_metrics["status"] = "unavailable"
        self.health_metrics["last_error_code"] = "SESSION_VERIFICATION_NOT_IMPLEMENTED"
        return False

    async def chat(self, messages: List[Dict[str, str]], **kwargs) -> str:
        raise ProviderUnavailableError(
            "ChatGPT has no implemented execution transport; no request was sent."
        )

    def check_health(self) -> Dict[str, Any]:
        now = time.time()
        self.health_metrics["last_check_attempt"] = now
        self.health_metrics["last_check"] = now
        self.health_metrics["status"] = "unavailable"
        self.health_metrics["last_error_code"] = "TRANSPORT_NOT_IMPLEMENTED"
        self.availability_reason = self.UNAVAILABLE_REASON
        return {
            "provider": self.name, "status": "unavailable", "available": False,
            "reason": self.availability_reason,
            "error_code": "TRANSPORT_NOT_IMPLEMENTED",
            "provenance": None,
        }
