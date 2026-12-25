import json
import socket
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core.providers.local.ollama_adapter import (
    OllamaModelNotFoundError,
    OllamaProvider,
    OllamaResponseTooLargeError,
    OllamaTimeoutError,
    OllamaUnavailableError,
)


class _OllamaHandler(BaseHTTPRequestHandler):
    models = ["qwen2.5:1.5b"]
    delay_chat = 0.0
    oversized_chat = False
    slow_drip_tags = False
    redirect_tags = False

    def log_message(self, *_args):
        return

    def _send(self, payload, status=200, raw=None):
        data = raw if raw is not None else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path == "/api/tags" and self.redirect_tags:
            self.send_response(302)
            self.send_header("Location", "http://example.com/api/tags")
            self.end_headers()
        elif self.path == "/api/tags" and self.slow_drip_tags:
            body = json.dumps({"models": [{"name": name} for name in self.models]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            for index in range(0, len(body), 4):
                try:
                    self.wfile.write(body[index:index + 4])
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
                time.sleep(0.12)
        elif self.path == "/api/tags":
            self._send({"models": [{"name": name} for name in self.models]})
        else:
            self._send({"error": "not found"}, 404)

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(size).decode("utf-8"))
        if self.path != "/api/chat":
            self._send({"error": "not found"}, 404)
            return
        if self.delay_chat:
            time.sleep(self.delay_chat)
        if payload.get("model") not in self.models:
            self._send({"error": "model not found; try pulling it"}, 404)
            return
        if self.oversized_chat:
            self._send({}, raw=b'{"message":{"content":"' + (b"x" * 2048) + b'"}}')
            return
        self._send({"message": {"content": "local inference response"}})


@contextmanager
def _server():
    handler = type(
        "ConfiguredOllamaHandler",
        (_OllamaHandler,),
        {"models": list(_OllamaHandler.models), "delay_chat": 0.0, "oversized_chat": False,
         "slow_drip_tags": False, "redirect_tags": False},
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", handler
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)


def _provider(url, model="qwen2.5:1.5b", **kwargs):
    provider = OllamaProvider(base_url=url, model=model)
    provider.config.update(kwargs)
    return provider


def test_local_fake_server_health_and_generation_return_real_provenance():
    with _server() as (url, _handler):
        provider = _provider(url)
        health = provider.check_health()
        assert health["available"] is True
        assert health["status"] == "ok"
        generated = provider.generate_with_metadata([{"role": "user", "content": "hello"}])
    assert generated == {
        "response": "local inference response",
        "provenance": {
            "provider": "ollama",
            "model": "qwen2.5:1.5b",
            "transport": "http",
            "scope": "loopback_only",
        },
    }


def test_absent_local_server_is_unavailable_not_placeholder():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    provider = _provider(f"http://127.0.0.1:{port}")
    health = provider.check_health()
    assert health["available"] is False
    assert health["error_code"] == "OLLAMA_UNAVAILABLE"
    with pytest.raises(OllamaUnavailableError):
        provider.generate([{"role": "user", "content": "hello"}])


@pytest.mark.parametrize(
    "host",
    [
        "https://127.0.0.1:11434",
        "http://example.com:11434",
        "http://127.0.0.1.evil:11434",
        "http://user@127.0.0.1:11434",
        "http://127.0.0.1:11434/api",
        "http://192.168.1.20:11434",
        "http://127.0.0.1:0",
        "http://2130706433:11434",
        "http://0x7f000001:11434",
        "http://localhost.:11434",
        "http://sub.localhost:11434",
        "http://[::ffff:127.0.0.1]:11434",
        "http://[::ffff:7f00:1]:11434",
        "http://[::127.0.0.1]:11434",
        "http://[::7f00:1]:11434",
        "http://[::ffff:0:127.0.0.1]:11434",
        "http://[64:ff9b::127.0.0.1]:11434",
        "http://[64:ff9b:1::127.0.0.1]:11434",
        "http://[2002:7f00:1::1]:11434",
        "http://[2001::7f00:1]:11434",
    ],
)
def test_non_loopback_or_ambiguous_hosts_are_rejected(host):
    with pytest.raises(ValueError):
        OllamaProvider(base_url=host, model="qwen2.5:1.5b")


def test_missing_configured_model_is_reported_without_pull():
    with _server() as (url, handler):
        handler.models = ["another-model:latest"]
        provider = _provider(url)
        health = provider.check_health()
        assert health["available"] is False
        assert health["error_code"] == "OLLAMA_MODEL_NOT_FOUND"
        assert health["reason"] == "model_not_installed"
        assert health["provenance"] is None
        with pytest.raises(OllamaModelNotFoundError):
            provider.generate([{"role": "user", "content": "hello"}])


def test_generation_timeout_is_reported():
    with _server() as (url, handler):
        handler.delay_chat = 0.2
        provider = _provider(url, request_timeout_seconds=0.05, health_timeout_seconds=0.5)
        with pytest.raises(OllamaTimeoutError):
            provider.generate([{"role": "user", "content": "hello"}])


def test_oversized_http_response_is_rejected_before_json_parse():
    with _server() as (url, handler):
        handler.oversized_chat = True
        provider = _provider(url, max_response_bytes=256)
        with pytest.raises(OllamaResponseTooLargeError):
            provider.generate([{"role": "user", "content": "hello"}])


def test_provider_requires_explicit_host_and_model():
    provider = OllamaProvider()
    assert provider.config["configured"] is False
    assert provider.check_health()["status"] == "not_configured"
    assert provider.is_available() is False


def test_generation_rejects_model_override_that_differs_from_configuration():
    with _server() as (url, _handler):
        provider = _provider(url)
        with pytest.raises(ValueError, match="differs"):
            provider.generate([{"role": "user", "content": "hello"}], model="another-model")


def test_input_limits_are_enforced_before_http_request():
    with _server() as (url, _handler):
        provider = _provider(url)
        with pytest.raises(ValueError, match="total character"):
            provider.generate([
                {"role": "user", "content": "x" * 11000},
                {"role": "assistant", "content": "y" * 11000},
                {"role": "user", "content": "z" * 11000},
            ])


def test_health_never_claims_available_for_unconfigured_provider():
    provider = OllamaProvider()
    result = provider.check_health()
    assert result["available"] is False
    assert result["error_code"] == "OLLAMA_NOT_CONFIGURED"
    assert provider.health_metrics["last_check"] > 0
    assert result["reason"] == "not_configured"
    assert result["provenance"] is None


def test_environment_proxy_settings_are_ignored_for_loopback(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://192.0.2.10:8888")
    monkeypatch.setenv("HTTPS_PROXY", "http://192.0.2.10:8888")
    monkeypatch.setenv("ALL_PROXY", "http://192.0.2.10:8888")
    with _server() as (url, _handler):
        provider = _provider(url)
        health = provider.check_health()
    assert health["available"] is True
    assert health["model"] == "qwen2.5:1.5b"


def test_health_rejects_redirect_without_following_location():
    with _server() as (url, handler):
        handler.redirect_tags = True
        provider = _provider(url)
        health = provider.check_health()
    assert health["available"] is False
    assert health["error_code"] == "OLLAMA_UNAVAILABLE"


def test_health_timeout_bounds_total_slow_drip_response():
    with _server() as (url, handler):
        handler.slow_drip_tags = True
        provider = _provider(url, health_timeout_seconds=0.3)
        started = time.monotonic()
        health = provider.check_health()
        elapsed = time.monotonic() - started
    assert health["available"] is False
    assert health["error_code"] == "OLLAMA_TIMEOUT"
    assert elapsed < 1.0


def test_persisted_config_cannot_replace_explicit_host_or_model():
    with _server() as (url, _handler):
        provider = _provider(url)
        provider.config.update({"base_url": url, "model": "different-model"})
        assert provider.validate_loaded_config() is False
        provider.config.update({"base_url": "http://127.0.0.1:9", "model": "qwen2.5:1.5b"})
        assert provider.validate_loaded_config() is False
        provider.config.update({
            "base_url": url, "model": "qwen2.5:1.5b",
            "request_timeout_seconds": 9999,
        })
        assert provider.validate_loaded_config() is False
        provider.config.update({"request_timeout_seconds": 20.0})
        assert provider.validate_loaded_config() is True
        assert provider.config["model"] == "qwen2.5:1.5b"


def test_persisted_config_cannot_configure_unconfigured_provider(monkeypatch):
    monkeypatch.delenv("DGM_OLLAMA_BASE_URL", raising=False)
    monkeypatch.delenv("DGM_OLLAMA_MODEL", raising=False)
    provider = OllamaProvider()
    provider.config.update({"base_url": "http://127.0.0.1:11434", "model": "qwen2.5:1.5b"})
    assert provider.validate_loaded_config() is False
