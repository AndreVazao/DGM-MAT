# Path: C:\ProgramasGodMode\DGM-MAT\core\api\mobile_bridge.py
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from core.mobile_runtime import MobileConversationService
from core.mobile_runtime.auto_help import AutoHelpWorker
from core.organization import CapabilityScout


router = APIRouter(prefix="/mobile", tags=["mobile"])
service = MobileConversationService()
auto_help_worker = AutoHelpWorker(conversation_store=service.store)
service.auto_help_worker = auto_help_worker
capability_scout = CapabilityScout()


class ThreadCreateRequest(BaseModel):
    title: str = "Nova conversa"
    project: str | None = None
    repository: str | None = None


class MessageRequest(BaseModel):
    content: str


class TranscriptEntryRequest(BaseModel):
    role: str
    content: str


class RenameRequest(BaseModel):
    title: str


class CapabilityScoutRequest(BaseModel):
    capability: str
    reason: str
    mission_id: str = "mission:mobile-capability-scout"
    required_skills: list[str] = []


def _tailscale_identity() -> dict:
    try:
        raw = subprocess.check_output(
            ["tailscale", "status", "--json"],
            text=True,
            timeout=3,
        )
        payload = json.loads(raw)
        self_node = payload.get("Self", {})
        dns_name = str(self_node.get("DNSName") or "").rstrip(".")
        ips = self_node.get("TailscaleIPs") or []
        ipv4 = next((ip for ip in ips if "." in str(ip)), None)
        return {
            "online": bool(self_node.get("Online")),
            "hostname": self_node.get("HostName"),
            "dns_name": dns_name,
            "ipv4": ipv4,
            "https_endpoint": f"https://{dns_name}" if dns_name else None,
        }
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"online": False, "hostname": None, "dns_name": None, "ipv4": None, "https_endpoint": None}


def _ollama_status() -> dict:
    """Report only the explicitly enabled/configured model's observed readiness."""
    from core.providers.local.ollama_adapter import (
        OllamaNotConfiguredError,
        OllamaProvider,
    )

    try:
        provider = OllamaProvider.from_environment()
    except OllamaNotConfiguredError as exc:
        reason = "disabled" if "ENABLED" in str(exc) else "configuration_incomplete"
        return {
            "provider": "ollama", "available": False, "status": "not_configured",
            "model": None, "models": [], "reason": reason,
            "error": str(exc), "provenance": None,
        }
    except (TypeError, ValueError) as exc:
        return {
            "provider": "ollama", "available": False, "status": "invalid_configuration",
            "model": None, "models": [], "reason": "invalid_configuration",
            "error": str(exc), "provenance": None,
        }

    health = provider.check_health()
    available = health.get("available") is True
    model = provider.config.get("model")
    return {
        "provider": "ollama",
        "available": available,
        "status": "ready" if available else "unavailable",
        "model": model,
        "models": health.get("models", []),
        "reason": "ready" if available else health.get("error_code") or "provider_unavailable",
        "error": health.get("error"),
        "provenance": {
            "provider": "ollama", "model": model,
            "transport": "http", "scope": "loopback_only",
        } if available else None,
    }

@router.get("/status")
def get_mobile_status():
    tailscale = _tailscale_identity()
    ollama = _ollama_status()
    governed_chat = service.governed_chat_status()
    ai_ready = bool(ollama.get("available") or governed_chat.get("available"))
    return {
        "status": "ready" if ai_ready else "degraded",
        "api_status": "ready",
        "bridge": "active",
        "chat": "continuous-thread",
        "intent": "enabled",
        "storage": "local-durable",
        "ai_ready": ai_ready,
        "ai_mode": "ollama" if ollama.get("available") else "governed-provider" if governed_chat.get("available") else "not-configured",
        "tailscale": tailscale,
        "ollama": ollama,
        "governed_chat": governed_chat,
        "source_of_truth": "authorized-dgm-mat-pc",
        "conversation_store": service.conversation_store_diagnostic(),
    }


@router.get("/threads")
def list_threads():
    return {"threads": service.list_threads(), "conversation_store": service.conversation_store_diagnostic()}


@router.post("/threads")
def create_thread(request: ThreadCreateRequest):
    return service.create_thread(
        request.title,
        project=request.project,
        repository=request.repository,
    )


@router.get("/threads/search")
def search_threads(
    q: str = Query(min_length=2, max_length=200),
    limit: int = Query(default=25, ge=1, le=50),
    offset: int = Query(default=0, ge=0, le=100000),
):
    """Search local conversations with stable offset pagination and provenance."""
    query = q.strip()
    if len(query) < 2:
        raise HTTPException(status_code=422, detail="q must contain at least two non-space characters")
    page = service.store.search_threads_page(query, limit=limit, offset=offset)
    return {"query": query, **page}


@router.get("/threads/{thread_id}")
def get_thread(thread_id: str):
    thread = service.get_thread(thread_id)
    if thread is None:
        raise HTTPException(status_code=404, detail="Conversation thread not found")
    return thread


@router.post("/threads/{thread_id}/entries")
def append_transcript_entry(thread_id: str, request: TranscriptEntryRequest):
    """Persist a transcript entry that was already produced by the desktop mission flow."""
    try:
        return service.append_transcript_entry(thread_id, request.role, request.content)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Conversation thread not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/threads/{thread_id}/messages")
def append_message(thread_id: str, request: MessageRequest):
    content = request.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="Message content is required")
    try:
        return service.append_user_message(thread_id, content)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Conversation thread not found") from exc


@router.post("/threads/{thread_id}/archive")
def archive_thread(thread_id: str):
    try:
        return service.set_thread_status(thread_id, "archived")
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Conversation thread not found") from exc


@router.post("/threads/{thread_id}/restore")
def restore_thread(thread_id: str):
    try:
        return service.set_thread_status(thread_id, "active")
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Conversation thread not found") from exc


@router.post("/threads/{thread_id}/rename")
def rename_thread(thread_id: str, request: RenameRequest):
    title = request.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Title is required")
    try:
        return service.rename(thread_id, title)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Conversation thread not found") from exc


@router.get("/capabilities")
def mobile_capabilities():
    return {
        "schema": "dgm-mat.mobile-capabilities.v1",
        "features": [
            "continuous-conversations",
            "thread-history",
            "rename-conversation",
            "intent-understanding",
            "governed-free-provider-chat-opt-in",
            "mission-status-follow-up",
            "durable-local-history",
            "tailscale-direct",
            "vercel-discovery",
            "offline-pwa-shell",
            "local-ollama-assist",
        ],
        "execution_authority": "dgm-mat-pc",
        "cloud_role": "rendezvous-only",
    }

@router.post("/capability-scout")
def capability_scout_discover(request: CapabilityScoutRequest):
    capability = request.capability.strip()
    reason = request.reason.strip()
    if not capability or not reason:
        raise HTTPException(status_code=400, detail="Capability and reason are required")
    return capability_scout.discover(
        capability,
        reason,
        mission_id=request.mission_id,
        required_skills=request.required_skills,
    )
