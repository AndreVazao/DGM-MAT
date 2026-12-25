"""Bounded Ollama HTTP client restricted to an explicitly configured loopback host."""
from __future__ import annotations

import asyncio
import http.client
import ipaddress
import json
import os
import socket
import threading
import time
from urllib.parse import urlsplit

from core.providers.base.provider_base import ProviderBase


class OllamaError(RuntimeError):
    """Base class for honest local Ollama failures."""


class OllamaUnavailableError(OllamaError):
    """The configured local Ollama endpoint could not be reached."""


class OllamaNotConfiguredError(OllamaError):
    """The provider is disabled or lacks explicit endpoint/model configuration."""


class OllamaTimeoutError(OllamaUnavailableError):
    """The local Ollama endpoint exceeded its bounded timeout."""


class OllamaModelNotFoundError(OllamaError):
    """The explicitly configured model is not installed in local Ollama."""


class OllamaResponseTooLargeError(OllamaError):
    """The local Ollama response exceeded the configured byte limit."""


class OllamaProtocolError(OllamaError):
    """The local Ollama endpoint returned an invalid response."""


class OllamaProvider(ProviderBase):
    """Local-only inference; no proxy, redirect, remote host, or model download."""

    MAX_MESSAGES = 40
    MAX_MESSAGE_CHARS = 12000
    MAX_TOTAL_INPUT_CHARS = 30000
    MAX_RESPONSE_BYTES = 1024 * 1024
    MAX_REQUEST_BYTES = 512 * 1024
    MAX_TIMEOUT_SECONDS = 30.0
    MAX_HEALTH_TIMEOUT_SECONDS = 3.0

    @classmethod
    def from_environment(cls) -> "OllamaProvider":
        """Build only from the single explicit, enabled provider configuration.

        This factory validates configuration only: it never probes the endpoint,
        starts Ollama, discovers models, or downloads anything.
        """
        if os.getenv("DGM_OLLAMA_ENABLED", "").strip() != "1":
            raise OllamaNotConfiguredError("DGM_OLLAMA_ENABLED is not explicitly set to 1")
        base_url = os.getenv("DGM_OLLAMA_BASE_URL", "").strip()
        model = os.getenv("DGM_OLLAMA_MODEL", "").strip()
        if not base_url or not model:
            raise OllamaNotConfiguredError(
                "DGM_OLLAMA_BASE_URL and DGM_OLLAMA_MODEL must both be explicitly configured"
            )
        try:
            return cls(base_url=base_url, model=model)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid explicit Ollama configuration: {exc}") from exc

    def __init__(self, *, base_url: str | None = None, model: str | None = None):
        super().__init__("ollama")
        configured_url = base_url if base_url is not None else os.getenv("DGM_OLLAMA_BASE_URL")
        configured_model = model if model is not None else os.getenv("DGM_OLLAMA_MODEL")
        self.config.update({
            "base_url": str(configured_url or "").strip().rstrip("/"),
            "model": str(configured_model or "").strip(),
            "coder_model": str(configured_model or "").strip(),
            "configured": bool(configured_url and configured_model),
            "billing_mode": "local_only",
            "cost_verified": True,
            "health_timeout_seconds": 2.0,
            "request_timeout_seconds": 20.0,
            "max_response_bytes": self.MAX_RESPONSE_BYTES,
            "max_request_bytes": self.MAX_REQUEST_BYTES,
            "num_ctx": 512,
            "num_predict": 256,
            "keep_alive": 0,
        })
        self.local_only = True
        self.transport_configured = bool(self.config["configured"])
        self.availability_reason = "not_checked" if self.transport_configured else "not_configured"
        self._installed_models: list[str] = []
        self.capabilities.update({
            "coding": 0.55,
            "reasoning": 0.45,
            "speed": 0.55,
            "context_size": 1024,
            "cost_profile": "local_zero_token",
        })
        self.last_generation_provenance: dict[str, str] | None = None
        self._explicit_base_url: str | None = None
        self._explicit_model: str | None = None
        if self.config["configured"]:
            if not self.config["model"] or len(self.config["model"]) > 200:
                raise ValueError("Ollama model must be explicit and at most 200 characters")
            self.config["base_url"] = self._validated_base_url()
            self._explicit_base_url = self.config["base_url"]
            self._explicit_model = self.config["model"]

    @staticmethod
    def _normalize_loopback_url(value: str) -> str:
        if not isinstance(value, str) or not value or len(value) > 512:
            raise ValueError("Ollama host must be an explicit loopback HTTP URL")
        parsed = urlsplit(value)
        if (
            parsed.scheme.lower() != "http"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or "%" in parsed.hostname
        ):
            raise ValueError("Ollama host must be a plain loopback HTTP URL without credentials or path")
        hostname = parsed.hostname.casefold()
        if hostname == "localhost":
            host = "127.0.0.1"
        else:
            try:
                address = ipaddress.ip_address(hostname)
            except ValueError as exc:
                raise ValueError("Ollama host must be an IP loopback literal or localhost") from exc
            if isinstance(address, ipaddress.IPv6Address):
                # Do not rely on IPv6Address.is_loopback for embedded-IPv4
                # forms: its treatment of IPv4-mapped addresses differs
                # between Python versions. Reject mapped, translated,
                # compatible, NAT64, 6to4, and Teredo forms explicitly by
                # prefix; the only accepted IPv6 loopback is ::1 itself.
                value = int(address)
                embeds_ipv4 = (
                    value >> 32 == 0xFFFF  # ::ffff:a.b.c.d (mapped)
                    or value >> 32 == 0xFFFF0000  # ::ffff:0:a.b.c.d (translated)
                    or (value >> 32 == 0 and value > 1)  # ::a.b.c.d (compatible)
                    or value >> 96 == 0x0064FF9B  # 64:ff9b::/96 (NAT64)
                    or value >> 80 == 0x0064FF9B0001  # 64:ff9b:1::/48 (local NAT64)
                    or value >> 112 == 0x2002  # 2002::/16 (6to4)
                    or value >> 96 == 0x20010000  # 2001::/32 (Teredo)
                )
                if embeds_ipv4:
                    raise ValueError("Ollama host must not use an IPv6 form embedding IPv4")
            if not address.is_loopback:
                raise ValueError("Ollama host must resolve to loopback only")
            host = address.compressed
        try:
            port = 11434 if parsed.port is None else parsed.port
        except ValueError as exc:
            raise ValueError("Ollama port is invalid") from exc
        if not 1 <= port <= 65535:
            raise ValueError("Ollama port is outside the permitted range")
        authority_host = f"[{host}]" if ":" in host else host
        return f"http://{authority_host}:{port}"

    def _validated_base_url(self) -> str:
        if not self.config.get("configured") or not self.config.get("model"):
            raise ValueError("Ollama requires explicit DGM_OLLAMA_BASE_URL and DGM_OLLAMA_MODEL configuration")
        return self._normalize_loopback_url(str(self.config["base_url"]))

    def validate_loaded_config(self) -> bool:
        """Registry persistence may not weaken the local-only endpoint contract.

        Persisted values can never configure an unconfigured provider, replace
        the explicit host/model chosen at construction, or widen any bound.
        """
        try:
            if self._explicit_base_url is None or self._explicit_model is None:
                return False
            normalized = self._normalize_loopback_url(str(self.config.get("base_url", "")))
            model = self.config.get("model")
            if normalized != self._explicit_base_url:
                return False
            if not isinstance(model, str) or model.strip() != self._explicit_model:
                return False
            numeric_bounds = {
                "health_timeout_seconds": (0.1, self.MAX_HEALTH_TIMEOUT_SECONDS),
                "request_timeout_seconds": (0.1, self.MAX_TIMEOUT_SECONDS),
                "max_response_bytes": (1, self.MAX_RESPONSE_BYTES),
                "max_request_bytes": (1, self.MAX_REQUEST_BYTES),
                "num_ctx": (512, 2048),
                "num_predict": (1, 512),
                "keep_alive": (0, 300),
            }
            for key, (low, high) in numeric_bounds.items():
                value = self.config.get(key)
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    return False
                if not low <= float(value) <= high:
                    return False
            self.config["base_url"] = self._explicit_base_url
            self.config["model"] = self._explicit_model
            self.config["coder_model"] = self._explicit_model
            self.config["configured"] = True
            self.config["billing_mode"] = "local_only"
            self.config["cost_verified"] = True
            return True
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _bounded_timeout(value: object, maximum: float) -> float:
        if isinstance(value, bool):
            return min(2.0, maximum)
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            parsed = min(2.0, maximum)
        if parsed <= 0:
            parsed = 0.1
        return min(parsed, maximum)

    def _request_json(self, path: str, payload: dict | None = None, *, timeout: float | None = None) -> dict:
        """One HTTP request under a total deadline, not a per-read timeout.

        A socket timeout alone resets on every received chunk, so a slow-drip
        local server could hold health/generation far past the configured
        bound. The exchange runs on a daemon thread; on deadline expiry the
        connection is shut down and a timeout is reported honestly.
        """
        base_url = self._validated_base_url()
        parsed = urlsplit(base_url)
        deadline = self._bounded_timeout(
            timeout if timeout is not None else self.config.get("request_timeout_seconds"),
            self.MAX_TIMEOUT_SECONDS,
        )
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            try:
                request_limit = min(max(1, int(self.config["max_request_bytes"])), self.MAX_REQUEST_BYTES)
            except (TypeError, ValueError):
                request_limit = self.MAX_REQUEST_BYTES
            if len(body) > request_limit:
                raise ValueError("Ollama request exceeds the configured byte limit")
        connection = http.client.HTTPConnection(
            parsed.hostname,
            11434 if parsed.port is None else parsed.port,
            timeout=deadline,
        )
        outcome: dict[str, object] = {}

        def exchange() -> None:
            try:
                outcome["value"] = self._request_json_once(connection, path, body)
            except BaseException as exc:  # re-raised on the calling thread
                outcome["error"] = exc

        try:
            connection.connect()
        except (socket.timeout, TimeoutError) as exc:
            connection.close()
            raise OllamaTimeoutError("Local Ollama request timed out") from exc
        except OSError as exc:
            connection.close()
            raise OllamaUnavailableError("Local Ollama endpoint is unavailable") from exc
        # Keep our own socket reference: HTTPConnection may detach .sock once
        # the response object owns it, and shutdown is what interrupts a
        # slow-drip recv blocked on the worker thread.
        sock = connection.sock
        worker = threading.Thread(target=exchange, name="ollama-loopback-request", daemon=True)
        worker.start()
        worker.join(deadline)
        if worker.is_alive():
            try:
                if sock is not None:
                    sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()
            # Short grace only: the deadline is total, so waiting a full
            # extra second for a worker that shutdown failed to wake would
            # itself break the bound the caller configured. The worker is a
            # daemon and its outcome is discarded after this raise.
            worker.join(0.25)
            raise OllamaTimeoutError("Local Ollama request timed out")
        if "error" in outcome:
            raise outcome["error"]  # type: ignore[misc]
        return outcome["value"]  # type: ignore[return-value]

    def _request_json_once(self, connection: http.client.HTTPConnection, path: str, body: bytes | None) -> dict:
        try:
            connection.request(
                "POST" if body is not None else "GET",
                path,
                body=body,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
            response = connection.getresponse()
            try:
                limit = min(max(1, int(self.config["max_response_bytes"])), self.MAX_RESPONSE_BYTES)
            except (TypeError, ValueError):
                limit = self.MAX_RESPONSE_BYTES
            raw = response.read(limit + 1)
            if len(raw) > limit:
                raise OllamaResponseTooLargeError("Ollama response exceeded the configured byte limit")
            if response.status == 404:
                try:
                    detail = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    detail = {}
                error = detail.get("error", "") if isinstance(detail, dict) else ""
                if "model" in str(error).casefold() and ("not found" in str(error).casefold() or "pull" in str(error).casefold()):
                    raise OllamaModelNotFoundError("Configured local Ollama model is not installed")
                raise OllamaUnavailableError("Local Ollama endpoint returned HTTP 404")
            if response.status < 200 or response.status >= 300:
                raise OllamaUnavailableError(f"Local Ollama endpoint returned HTTP {response.status}")
            try:
                decoded = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise OllamaProtocolError("Local Ollama returned invalid JSON") from exc
            if not isinstance(decoded, dict):
                raise OllamaProtocolError("Local Ollama returned a non-object JSON response")
            return decoded
        except (socket.timeout, TimeoutError) as exc:
            raise OllamaTimeoutError("Local Ollama request timed out") from exc
        except OSError as exc:
            raise OllamaUnavailableError("Local Ollama endpoint is unavailable") from exc
        finally:
            connection.close()

    def check_health(self) -> dict:
        now = time.time()
        self.health_metrics["last_check_attempt"] = now
        if not self.config.get("configured"):
            self._installed_models = []
            self.health_metrics["status"] = "unavailable"
            self.health_metrics["last_check"] = now
            self.health_metrics["last_error_code"] = "OLLAMA_NOT_CONFIGURED"
            self.availability_reason = "not_configured"
            return {
                "provider": self.name, "status": "not_configured", "available": False,
                "models": [], "error_code": "OLLAMA_NOT_CONFIGURED", "reason": "not_configured",
                "provenance": None,
            }
        started = time.monotonic()
        try:
            payload = self._request_json(
                "/api/tags",
                timeout=self._bounded_timeout(self.config["health_timeout_seconds"], self.MAX_HEALTH_TIMEOUT_SECONDS),
            )
            models = payload.get("models", [])
            if not isinstance(models, list):
                raise OllamaProtocolError("Ollama model inventory is invalid")
            self._installed_models = sorted({
                item["name"].strip() for item in models
                if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip()
            })
            selected = self.config["model"]
            available = selected in self._installed_models
            self.health_metrics["status"] = "ok" if available else "unavailable"
            self.health_metrics["last_error_code"] = None if available else "OLLAMA_MODEL_NOT_FOUND"
            self.availability_reason = "available" if available else "model_not_installed"
            self.health_metrics["last_check"] = now
            self.health_metrics["error_count"] = 0 if available else self.health_metrics["error_count"] + 1
            latency_ms = (time.monotonic() - started) * 1000
            self.record_latency(latency_ms)
            return {
                "provider": self.name, "status": self.health_metrics["status"], "available": available,
                "models": list(self._installed_models), "model": selected,
                "error_code": None if available else "OLLAMA_MODEL_NOT_FOUND",
                "base_url": self.config["base_url"], "latency_ms": round(latency_ms, 2),
                "cost_profile": "local_zero_token",
                "reason": self.availability_reason,
                "provenance": (
                    {"provider": "ollama", "model": selected, "transport": "http", "scope": "loopback_only"}
                    if available else None
                ),
            }
        except (OllamaError, ValueError) as exc:
            self._installed_models = []
            self.health_metrics["status"] = "unavailable"
            self.health_metrics["last_check"] = now
            self.health_metrics["error_count"] += 1
            code = (
                "OLLAMA_TIMEOUT" if isinstance(exc, OllamaTimeoutError)
                else "OLLAMA_RESPONSE_TOO_LARGE" if isinstance(exc, OllamaResponseTooLargeError)
                else "OLLAMA_INVALID_CONFIGURATION" if isinstance(exc, ValueError)
                else "OLLAMA_UNAVAILABLE"
            )
            self.health_metrics["last_error_code"] = code
            self.availability_reason = code.casefold()
            return {
                "provider": self.name, "status": "unavailable", "available": False, "models": [],
                "model": self.config.get("model"), "error_code": code, "error": str(exc), "reason": self.availability_reason,
                "provenance": None,
            }

    def generate_with_metadata(
        self, messages: list[dict[str, str]], *, model: str | None = None,
        json_mode: bool = False, num_ctx: int | None = None, num_predict: int | None = None,
    ) -> dict:
        if not self.config.get("configured"):
            raise OllamaUnavailableError("Ollama is not explicitly configured")
        selected = self.config["model"]
        if model is not None and model != selected:
            raise ValueError("Requested model differs from the explicitly configured Ollama model")
        if not isinstance(messages, list) or not messages or len(messages) > self.MAX_MESSAGES:
            raise ValueError("messages must contain between 1 and 40 items")
        normalized = []
        total_chars = 0
        for item in messages:
            if not isinstance(item, dict) or item.get("role") not in {"system", "user", "assistant"}:
                raise ValueError("each message must have a supported role and content")
            content = item.get("content")
            if not isinstance(content, str) or not content.strip() or len(content) > self.MAX_MESSAGE_CHARS:
                raise ValueError("message content must be non-empty and at most 12000 characters")
            total_chars += len(content)
            if total_chars > self.MAX_TOTAL_INPUT_CHARS:
                raise ValueError("Ollama input exceeds the total character limit")
            normalized.append({"role": item["role"], "content": content.strip()})
        if time.time() - float(self.health_metrics.get("last_check", 0)) > 15 or self.health_metrics.get("status") != "ok":
            health = self.check_health()
            if health.get("error_code") == "OLLAMA_MODEL_NOT_FOUND":
                raise OllamaModelNotFoundError("Configured local Ollama model is not installed")
            if health.get("error_code") == "OLLAMA_TIMEOUT":
                raise OllamaTimeoutError("Local Ollama health probe timed out")
            if health.get("error_code") == "OLLAMA_RESPONSE_TOO_LARGE":
                raise OllamaResponseTooLargeError("Local Ollama health response exceeded the byte limit")
            if health.get("available") is not True:
                raise OllamaUnavailableError("Configured local Ollama endpoint is unavailable")
        payload: dict = {
            "model": selected, "messages": normalized, "stream": False,
            "options": {
                "num_ctx": max(512, min(int(num_ctx or self.config["num_ctx"]), 2048)),
                "num_predict": max(1, min(int(num_predict or self.config["num_predict"]), 512)),
                "temperature": 0.2,
            },
            "keep_alive": self.config["keep_alive"],
        }
        if json_mode:
            payload["format"] = "json"
        started = time.monotonic()
        response = self._request_json("/api/chat", payload)
        message = response.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise OllamaProtocolError("Ollama returned no message content")
        if len(content) > 50000:
            raise OllamaResponseTooLargeError("Ollama generated content exceeded the character limit")
        self.record_latency((time.monotonic() - started) * 1000)
        self.health_metrics["status"] = "ok"
        self.health_metrics["last_check"] = time.time()
        provenance = {
            "provider": "ollama", "model": selected, "transport": "http", "scope": "loopback_only",
        }
        self.last_generation_provenance = dict(provenance)
        self.execution_provenance = dict(provenance)
        self.availability_reason = "available"
        return {"response": content.strip(), "provenance": provenance}

    def generate(self, messages: list[dict[str, str]], **kwargs) -> str:
        """Compatibility text API; use generate_with_metadata for the full result."""
        return self.generate_with_metadata(messages, **kwargs)["response"]

    async def chat_with_metadata(self, messages: list[dict[str, str]], **kwargs) -> dict:
        return await asyncio.to_thread(self.generate_with_metadata, messages, **kwargs)

    async def chat(self, messages: list[dict[str, str]], **kwargs) -> str:
        result = await self.chat_with_metadata(messages, **kwargs)
        return result["response"]
