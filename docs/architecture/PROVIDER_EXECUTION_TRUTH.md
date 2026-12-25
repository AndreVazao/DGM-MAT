# Provider execution truth — no placeholder success

## Current state
The default registry registers no provider unless Ollama has all three explicit settings: DGM_OLLAMA_ENABLED=1, DGM_OLLAMA_BASE_URL and DGM_OLLAMA_MODEL. The adapter rejects non-loopback hosts and reports HTTP/loopback/model provenance after a real health or generation exchange.

OpenAI, ChatGPT, Claude, Gemini, Grok, DeepSeek, Qwen, OpenRouter, Z and PoisonGPT remain import-compatible but are explicitly unavailable: transport_configured=false, health status unavailable, reason transport_not_implemented, no provenance, and chat raises ProviderUnavailableError. The Open WebUI compatibility adapter also raises unavailable for model discovery and generation. The legacy model router no longer proposes OpenAI/cloud models. They do not read credentials, open browser pages or emit synthetic content. ChatGPT authenticate returns false until a future user-authorized session adapter can verify an authenticated session.

## Routing and fallback
Default provider priority contains only Ollama. FCC NVIDIA/NIM is not auto-registered, even if its legacy enable flag is set. The legacy mesh orchestrator and capability router accept only a configured local-only zero-token provider with verified local billing metadata. They do not select a generic first-available provider or try paid/cloud providers after failure. The governed request policy also rejects adapters without transport_configured=true before rate-control or execution.

## Health and provenance
An unavailable adapter is an observed unavailable state, not healthy or available. Provider health snapshots retain availability_reason and execution provenance; freshness filtering preserves those fields but never upgrades availability. API-level success means only that the status endpoint responded, not that any provider can generate.

## Future session path
A future free ChatGPT/browser-session integration is not implemented here. It must be explicitly user-authorized, must verify an existing authenticated session without collecting or storing credentials, and must fail closed on ambiguous login/session state. No browser launch, login, credential capture, network request or provider activation is performed by this change.
