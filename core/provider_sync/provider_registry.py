import json
import os
from typing import Dict, List, Optional
from core.storage.storage_manager import storage_manager
from core.observability.logger import dgm_logger
from core.providers.base.provider_base import ProviderBase


class ProviderRegistry:
    """
    Governed provider registry.

    Providers are registered explicitly by trusted runtime code.
    Files dropped into core/providers are never auto-imported or executed.
    """
    def __init__(self):
        self._providers: Dict[str, ProviderBase] = {}
        self.config_file = "provider_configs.json"
        # Only the local, explicit Ollama adapter participates in default routing.
        # Remote/cloud providers require a separate future opt-in workflow.
        self.priority_order = ["ollama"]

    def register(self, name: str, adapter: ProviderBase):
        if not name or not isinstance(adapter, ProviderBase):
            raise TypeError("Provider registration requires a name and ProviderBase instance")
        if name != adapter.name:
            raise ValueError(
                f"Provider registration name '{name}' does not match adapter.name '{adapter.name}'"
            )

        existing = self._providers.get(name)
        if existing is not None and existing is not adapter:
            raise ValueError(f"Provider '{name}' is already registered with a different adapter")

        if getattr(adapter, "transport_configured", False) is not True:
            # Keep disabled adapters out of the executable registry. Their
            # classes remain importable for compatibility and diagnostics.
            raise ValueError(
                f"Provider '{name}' has no explicitly configured execution transport"
            )

        self._providers[name] = adapter
        dgm_logger.info(f"ProviderRegistry: Registered provider '{name}'")

    def get_provider(self, name: str) -> Optional[ProviderBase]:
        return self._providers.get(name)

    def list_providers(self) -> List[str]:
        registered = list(self._providers.keys())
        return sorted(
            registered,
            key=lambda x: (
                self.priority_order.index(x) if x in self.priority_order else 999,
                x,
            ),
        )

    def discover_providers(self) -> List[str]:
        """
        Discovery is observation-only.

        The canonical runtime must not import arbitrary provider source from disk.
        Promotion/registration belongs to a separately governed capability path.
        """
        return []

    def save_configs(self):
        configs = {name: provider.config for name, provider in self._providers.items()}
        storage_manager.save_data("governance", self.config_file, json.dumps(configs))
        dgm_logger.info("ProviderRegistry: Configurations persisted.")

    def load_configs(self):
        data = storage_manager.read_data("governance", self.config_file)
        if not data:
            return
        try:
            configs = json.loads(data)
            for name, config in configs.items():
                provider = self.get_provider(name)
                if provider and isinstance(config, dict):
                    previous = dict(provider.config)
                    provider.config.update(config)
                    validator = getattr(provider, "validate_loaded_config", None)
                    if callable(validator):
                        try:
                            if validator() is not True:
                                raise ValueError("provider rejected persisted configuration")
                        except Exception as exc:
                            provider.config.clear()
                            provider.config.update(previous)
                            dgm_logger.warning(
                                f"ProviderRegistry: Rejected unsafe persisted config for '{name}' "
                                f"({type(exc).__name__}); constructor defaults retained."
                            )
                            continue
                    dgm_logger.info(f"ProviderRegistry: Applied config for '{name}'")
        except Exception as exc:
            dgm_logger.error(f"ProviderRegistry: Failed to load configs: {exc}")


provider_registry = ProviderRegistry()


def initialize_default_providers():
    """
    Register trusted local inference explicitly; never import provider code from disk.
    No remote/cloud provider is registered by this default initializer.
    """
    ollama_explicitly_enabled = (
        os.getenv("DGM_OLLAMA_ENABLED", "0").strip() == "1"
        and bool(os.getenv("DGM_OLLAMA_BASE_URL", "").strip())
        and bool(os.getenv("DGM_OLLAMA_MODEL", "").strip())
    )
    if not ollama_explicitly_enabled:
        provider_registry._providers.pop("ollama", None)
    if ollama_explicitly_enabled:
        from core.providers.local.ollama_adapter import OllamaProvider
        try:
            adapter = OllamaProvider()
            existing = provider_registry.get_provider("ollama")
            if adapter.config.get("configured") is not True:
                provider_registry._providers.pop("ollama", None)
            elif existing is None:
                provider_registry.register("ollama", adapter)
            elif (
                existing.config.get("base_url") != adapter.config.get("base_url")
                or existing.config.get("model") != adapter.config.get("model")
            ):
                # Explicit configuration changed: never keep serving the
                # stale host/model from an earlier initialization.
                provider_registry._providers.pop("ollama", None)
                provider_registry.register("ollama", adapter)
        except (TypeError, ValueError) as exc:
            provider_registry._providers.pop("ollama", None)
            dgm_logger.warning(
                f"ProviderRegistry: Ollama registration refused ({type(exc).__name__}); "
                "explicit loopback host/model configuration is required."
            )
    provider_registry.load_configs()
