import os
from typing import Dict, Any
from core.observability.logger import dgm_logger

class AdaptiveRouter:
    """Routes only to the explicitly configured local Ollama transport."""

    def route_request(self, task: Dict[str, Any]) -> str:
        if (
            os.getenv("DGM_OLLAMA_ENABLED", "0").strip() == "1"
            and os.getenv("DGM_OLLAMA_BASE_URL", "").strip()
            and os.getenv("DGM_OLLAMA_MODEL", "").strip()
        ):
            dgm_logger.info("AdaptiveRouter: Routing task to configured local Ollama.")
            return "ollama"
        raise RuntimeError("no_eligible_free_local_provider")
