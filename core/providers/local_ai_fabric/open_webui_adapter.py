"""Open WebUI compatibility surface; transport is deliberately unavailable."""
from typing import List

from core.providers.base.provider_base import ProviderUnavailableError


class OpenWebUIAdapter:
    def __init__(self, base_url: str | None = None):
        self.base_url = base_url
        self.transport_configured = False
        self.available = False
        self.availability_reason = "transport_not_implemented"
        self.provenance = None

    def list_models(self) -> List[str]:
        raise ProviderUnavailableError(
            "Open WebUI model discovery has no implemented transport."
        )

    def generate(self, model: str, prompt: str, **kwargs) -> str:
        raise ProviderUnavailableError(
            "Open WebUI generation has no implemented transport; no response was generated."
        )
