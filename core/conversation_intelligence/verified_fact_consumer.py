from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.conversation_intelligence.knowledge_store import ConversationKnowledgeStore
from core.conversation_intelligence.models import VerifiedFact
from core.storage.storage_manager import storage_manager
from core.autonomy.mission_intent_router import classify_mission_intent


_READ_ONLY_HANDLERS = frozenset({
    "list_repositories",
    "architecture_summary",
    "repository_status",
    "local_research",
    "system_summary",
    "engines_inventory",
    "ollama_status",
    "claude_status",
    "organization_repository_inventory",
    "organization_python_source_analysis",
    "organization_python_test_inventory",
})
_ORGANIZATION_HANDLERS = frozenset({
    "organization_repository_inventory",
    "organization_python_source_analysis",
    "organization_python_test_inventory",
})
_MISSION_ID = re.compile(r"^mission_[0-9a-f]{8}$")


def verified_fact_database_path() -> Path:
    return storage_manager.get_path("cognition") / "conversation_intelligence" / "knowledge.sqlite3"


def record_completed_readonly_mission(
    mission_checkpoint: str | Path,
    *,
    knowledge_database: str | Path | None = None,
) -> bool:
    """Record only a completed, durable, governed read-only mission checkpoint.

    This adapter is the sole runtime writer. It hashes a bounded receipt
    projection of the persisted checkpoint, never consumes conversation/AI
    prose as evidence, and treats verified_by as
    attribution metadata (not authenticated identity). The underlying store validates
    provenance shape; this adapter supplies the independently persisted receipt.
    """
    checkpoint_path = Path(mission_checkpoint)
    try:
        raw = checkpoint_path.read_bytes()
        checkpoint = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False

    if not isinstance(checkpoint, dict):
        return False
    mission_id = checkpoint.get("mission_id")
    if not isinstance(mission_id, str) or not _MISSION_ID.fullmatch(mission_id):
        return False
    if checkpoint.get("status") != "COMPLETED":
        return False
    checkpoint_updated_at = checkpoint.get("updated_at")
    if not isinstance(checkpoint_updated_at, str) or not checkpoint_updated_at.strip():
        return False
    goal = checkpoint.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        return False
    intent = classify_mission_intent(goal)
    if not intent.supported or intent.requires_approval is not False:
        return False

    metadata = checkpoint.get("metadata")
    if not isinstance(metadata, dict):
        return False
    action_id = metadata.get("action_id")
    if type(action_id) is not int or action_id < 1:
        return False
    result = metadata.get("result")
    if not isinstance(result, dict):
        return False
    handler = result.get("handler")
    if not isinstance(handler, str) or handler not in _READ_ONLY_HANDLERS:
        return False
    if intent.intent != handler:
        return False

    if handler in _ORGANIZATION_HANDLERS:
        if (
            result.get("durable_receipt") is not True
            or not isinstance(result.get("message_id"), str)
            or not result["message_id"].strip()
            or not isinstance(result.get("task_id"), str)
            or not result["task_id"].strip()
            or not isinstance(result.get("repository_id"), str)
            or not result["repository_id"].strip()
            or result.get("read_only") is not True
            or result.get("code_mutation") is not False
        ):
            return False
    elif handler in {"system_summary", "engines_inventory", "ollama_status", "claude_status"}:
        command_ids = {
            "system_summary": "system.summary",
            "engines_inventory": "engines.inventory",
            "ollama_status": "ollama.status",
            "claude_status": "claude.status",
        }
        if (
            result.get("command_id") != command_ids[handler]
            or result.get("risk") != "READ"
            or result.get("returncode") != 0
            or result.get("elevated") is not False
        ):
            return False
    elif handler in {
        "list_repositories",
        "architecture_summary",
        "repository_status",
        "local_research",
    }:
        # These handlers have no typed worker/command receipt, so require the
        # explicit read-only, no-external-call guarantees their real results
        # carry. list_repositories does not emit them yet (its portfolio
        # inventory may call GitHub), so it fails closed until it does.
        if result.get("read_only") is not True or result.get("external_calls") != 0:
            return False

    # Hash only the fixed receipt envelope, never free-form goal/output or any
    # conversation/model text that may also be present in the mission checkpoint.
    receipt = {
        "schema": "dgm-mat.readonly-mission-receipt.v1",
        "mission_id": mission_id,
        "status": "COMPLETED",
        "updated_at": checkpoint_updated_at,
        "action_id": action_id,
        "handler": handler,
    }
    if handler in _ORGANIZATION_HANDLERS:
        receipt.update({
            "task_id": result["task_id"],
            "repository_id": result["repository_id"],
            "worker_message_id": result["message_id"],
            "read_only": True,
            "code_mutation": False,
        })
    elif handler in {"system_summary", "engines_inventory", "ollama_status", "claude_status"}:
        receipt.update({
            "command_id": result["command_id"],
            "risk": "READ",
            "returncode": 0,
            "elevated": False,
        })
    digest = hashlib.sha256(
        json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    observed_at = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    fact_id = f"runtime-{mission_id}"
    evidence = [
        f"mission:{mission_id}#probe:receipt-sha256:{digest}",
        "checkpoint:status=COMPLETED",
        f"handler:{handler}",
        f"queue-action:{action_id}",
    ]
    if handler in _ORGANIZATION_HANDLERS:
        evidence.append(f"worker-receipt:{result['message_id']}")
    store = ConversationKnowledgeStore(knowledge_database or verified_fact_database_path())
    existing = store.get_verified_fact(fact_id)
    fact = VerifiedFact(
        fact_id=fact_id,
        subject=f"mission:{mission_id}",
        statement=f"Governed read-only handler {handler} completed with a durable mission checkpoint.",
        scope="runtime",
        source_type="runtime_probe",
        source_ref=f"mission:{mission_id}",
        source_sha=None,
        observed_at=observed_at if existing is None else existing["observed_at"],
        verified_at=observed_at if existing is None else existing["verified_at"],
        verified_by="dgm-mat.runtime.mission-engine",
        evidence=evidence,
        confidence=1.0,
    )
    store.save_verified_fact(fact)
    project_id = metadata.get("project_id")
    if project_id is not None:
        try:
            from core.conversation_intelligence.project_memory_search import ProjectScopedMemorySearch
            ProjectScopedMemorySearch(store.database_path).bind_record("verified_fact", fact_id, project_id)
        except ValueError:
            # Invalid explicit attribution never changes the durable fact; it remains unbound.
            return False
    return existing is None
