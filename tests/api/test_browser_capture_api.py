from __future__ import annotations

import hashlib
import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.api import browser_capture_api
from core.api.security_policy import SecurityScope, classify_request_path
from core.recovery.recovery_ledger import RecoveryLedger
from core.vault import VaultCatalog


def _client(monkeypatch, tmp_path):
    ledger = RecoveryLedger(tmp_path / "ledger.sqlite3")
    monkeypatch.setattr(browser_capture_api, "_ledger", lambda: ledger)
    monkeypatch.setenv("DGM_RECOVERY_ARCHIVE_ROOT", str(tmp_path / "archive"))
    monkeypatch.setenv("DGM_VAULT_PATH", str(tmp_path / "vault"))
    from core.conversation_intelligence import pipeline as pipeline_module
    from core.storage.storage_manager import storage_manager

    class FakePipeline:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            from core.conversation_intelligence.knowledge_store import ConversationKnowledgeStore
            self.knowledge_store = ConversationKnowledgeStore(kwargs["knowledge_store_path"])

        def ingest_file(self, path, provider=None):
            self.path = Path(path)
            self.provider = provider
            return []

        def summarize(self, audits):
            return {"conversation_count": 1, "artifact_count": 0, "projects": [], "errors": 0, "warnings": 0}

    monkeypatch.setattr(pipeline_module, "ConversationIntelligencePipeline", FakePipeline)
    monkeypatch.setattr(storage_manager, "get_path", lambda name: tmp_path / "storage" / name)
    app = FastAPI()
    app.include_router(browser_capture_api.router)
    return TestClient(app), ledger


def _discovery(provider="chatgpt", source_id="conversation-1", url=None):
    if url is None:
        url = {
            "chatgpt": "https://chatgpt.com/c/conversation-1",
            "gemini": "https://gemini.google.com/app/conversation-1",
            "grok": "https://grok.com/chat/conversation-1",
            "deepseek": "https://chat.deepseek.com/a/chat/s/conversation-1",
            "qwen": "https://chat.qwen.ai/chat/conversation-1",
            "claude": "https://claude.ai/chat/conversation-1",
        }[provider]
    return {
        "provider": provider,
        "items": [{
            "source_id": source_id,
            "title": "A real project discussion",
            "url": url,
            "source_date": "unknown-date",
        }],
    }


def _capture(provider="chatgpt", source_id="conversation-1", url=None, content="Keep the source intact"):
    if url is None:
        url = {
            "chatgpt": "https://chatgpt.com/c/conversation-1",
            "gemini": "https://gemini.google.com/app/conversation-1",
            "grok": "https://grok.com/chat/conversation-1",
            "deepseek": "https://chat.deepseek.com/a/chat/s/conversation-1",
            "qwen": "https://chat.qwen.ai/chat/conversation-1",
            "claude": "https://claude.ai/chat/conversation-1",
        }[provider]
    return {
        "provider": provider,
        "source_id": source_id,
        "title": "A real project discussion",
        "url": url,
        "messages": [
            {"message_id": "m1", "role": "user", "content": content, "sequence": 0},
            {"message_id": "m2", "role": "assistant", "content": "Acknowledged.", "sequence": 1},
        ],
        "truncated": False,
        "history_start_reached": False,
        "adapter_version": "test",
    }


def test_browser_capture_routes_use_narrow_extension_scope():
    for path, method in (
        ("/recovery/browser-capture/status", "GET"),
        ("/recovery/browser-capture/discover", "POST"),
        ("/recovery/browser-capture/next", "POST"),
        ("/recovery/browser-capture/capture", "POST"),
        ("/recovery/browser-capture/block", "POST"),
        ("/recovery/browser-capture/retry", "POST"),
    ):
        route = classify_request_path(path, method)
        assert route is not None
        assert route.scope is SecurityScope.BROWSER_CAPTURE


def test_claude_chat_and_project_conversation_urls_are_supported(monkeypatch, tmp_path):
    client, ledger = _client(monkeypatch, tmp_path)
    chat_url = "https://claude.ai/chat/claude-conversation-1"
    project_url = "https://claude.ai/project/project-123/chat/claude-project-conversation-2"

    discovered = client.post(
        "/recovery/browser-capture/discover",
        json=_discovery("claude", "claude-conversation-1", chat_url),
    )
    assert discovered.status_code == 200
    assert discovered.json()["registered"] == 1
    claimed = client.post("/recovery/browser-capture/next", json={"provider": "claude"})
    assert claimed.status_code == 200
    captured = client.post(
        "/recovery/browser-capture/capture",
        json=_capture("claude", "claude-conversation-1", chat_url),
    )
    assert captured.status_code == 200
    assert ledger.get("claude", "claude-conversation-1") is not None

    project_discovery = client.post(
        "/recovery/browser-capture/discover",
        json=_discovery("claude", "claude-project-conversation-2", project_url),
    )
    assert project_discovery.status_code == 200
    assert project_discovery.json()["registered"] == 1

    mismatch = client.post(
        "/recovery/browser-capture/discover",
        json=_discovery("claude", "wrong-id", project_url),
    )
    assert mismatch.status_code == 200
    assert mismatch.json()["registered"] == 0


def test_discover_claim_archive_and_verify_local_capture(monkeypatch, tmp_path):
    client, ledger = _client(monkeypatch, tmp_path)
    discovered = client.post("/recovery/browser-capture/discover", json=_discovery())
    assert discovered.status_code == 200
    assert discovered.json()["registered"] == 1
    assert discovered.json()["pending"] == 1

    claimed = client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"})
    assert claimed.status_code == 200
    assert claimed.json()["next"]["source_id"] == "conversation-1"

    archived = client.post("/recovery/browser-capture/capture", json=_capture())
    assert archived.status_code == 200
    result = archived.json()
    assert result["status"] == "archived_and_hash_verified"
    assert result["message_count"] == 2
    assert result["full_history_verified"] is False
    assert result["history_completeness"] == "partial_or_unknown"
    assert result["oldest_boundary"] == "unknown"

    path = Path(result["archive_path"])
    assert path.is_file()
    raw = path.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == result["sha256"]
    saved = ledger.get("chatgpt", "conversation-1")
    assert saved is not None
    assert saved.capture_status == "verified"
    assert saved.completeness == "visible_snapshot"
    assert saved.deletion_status == "not_eligible"
    record = json.loads(raw)
    assert [message["role"] for message in record["messages"]] == ["user", "assistant"]


def test_capture_is_idempotent_and_preserves_immutable_versions(monkeypatch, tmp_path):
    client, ledger = _client(monkeypatch, tmp_path)
    client.post("/recovery/browser-capture/discover", json=_discovery())
    client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"})

    first = client.post("/recovery/browser-capture/capture", json=_capture())
    second = client.post("/recovery/browser-capture/capture", json=_capture())
    changed = client.post(
        "/recovery/browser-capture/capture",
        json=_capture(content="Updated but still source-preserving"),
    )

    assert first.status_code == second.status_code == changed.status_code == 200
    assert second.json()["status"] == "already_archived"
    assert first.json()["sha256"] != changed.json()["sha256"]
    assert Path(first.json()["archive_path"]).is_file()
    assert Path(changed.json()["archive_path"]).is_file()
    assert first.json()["archive_path"] != changed.json()["archive_path"]
    assert ledger.get("chatgpt", "conversation-1").raw_sha256 == changed.json()["sha256"]


def test_rejects_unknown_provider_hosts_and_duplicate_message_sequences(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    bad = _discovery(url="https://example.com/c/conversation-1")
    assert client.post("/recovery/browser-capture/discover", json=bad).json()["registered"] == 0

    client.post("/recovery/browser-capture/discover", json=_discovery())
    client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"})
    payload = _capture()
    payload["messages"][1]["sequence"] = 0
    response = client.post("/recovery/browser-capture/capture", json=payload)
    assert response.status_code == 422


def test_grok_x_com_is_limited_to_grok_route(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    allowed = _discovery("grok", "grok-1", "https://x.com/i/grok?conversation=grok-1")
    blocked = _discovery("grok", "grok-2", "https://x.com/home")
    assert client.post("/recovery/browser-capture/discover", json=allowed).json()["registered"] == 1
    assert client.post("/recovery/browser-capture/discover", json=blocked).json()["registered"] == 0


def test_capture_requires_discovery_and_does_not_claim_full_history(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    response = client.post("/recovery/browser-capture/capture", json=_capture())
    assert response.status_code == 404


def test_provider_block_is_checkpointed_without_retry_or_bypass(monkeypatch, tmp_path):
    client, ledger = _client(monkeypatch, tmp_path)
    client.post("/recovery/browser-capture/discover", json=_discovery())
    client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"})
    response = client.post("/recovery/browser-capture/block", json={
        "provider": "chatgpt",
        "source_id": "conversation-1",
        "status": "blocked",
        "reason": "blocked_login",
    })
    assert response.status_code == 200
    assert ledger.get("chatgpt", "conversation-1").capture_status == "blocked"
    assert client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"}).json()["status"] == "queue_empty"


def test_raw_capture_is_preserved_and_redacted_copy_is_indexed(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    client.post("/recovery/browser-capture/discover", json=_discovery())
    client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"})
    payload = _capture(content="Example configuration: api_key=sk-abcdefghijklmnopqrstuvwxyz123456")
    response = client.post("/recovery/browser-capture/capture", json=payload)
    assert response.status_code == 200
    result = response.json()
    assert result["index_status"] == "indexed"
    raw = Path(result["archive_path"]).read_text(encoding="utf-8")
    normalized = Path(result["normalized_archive_path"]).read_text(encoding="utf-8")
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" in raw
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in normalized
    assert "[REDACTED" in normalized
    normalized_record = json.loads(normalized)
    assert normalized_record["messages"][0]["role"] == "user"
    assert result["index_summary"]["conversation_count"] == 1
    assert result["index_summary"]["intent_candidates"] == 1
    assert result["index_summary"]["proposal_candidates"] == 0
    assert result["index_summary"]["confirmed_decisions_created"] == 0
    assert result["index_summary"]["knowledge"]["intents"] == 1
    assert result["index_summary"]["knowledge"]["decisions"] == 0


def test_ai_proposals_are_candidates_and_operator_confirmation_is_not_auto_decision(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    client.post("/recovery/browser-capture/discover", json=_discovery())
    client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"})
    payload = _capture()
    payload["top_load_steps"] = 7
    payload["top_load_limit_reached"] = True
    payload["truncated"] = True
    payload["messages"] = [
        {"message_id": "u1", "role": "user", "content": "Aprovo esta proposta, mas confirma primeiro o projeto.", "sequence": 0},
        {"message_id": "a1", "role": "assistant", "content": "I recommend keeping the current DGM-MAT recovery architecture.", "sequence": 1},
    ]
    response = client.post("/recovery/browser-capture/capture", json=payload)
    assert response.status_code == 200
    summary = response.json()["index_summary"]
    assert summary["intent_candidates"] == 1
    assert summary["proposal_candidates"] == 1
    assert summary["confirmed_decisions_created"] == 0
    assert summary["knowledge"]["decisions"] == 0
    assert summary["knowledge"]["proposals"] == 1
    assert summary["knowledge"]["review_tasks_open"] >= 2
    saved = json.loads(Path(response.json()["archive_path"]).read_text(encoding="utf-8"))
    assert saved["top_load_steps"] == 7
    assert saved["top_load_limit_reached"] is True
    assert saved["truncated"] is True


def test_discovery_rejects_source_id_that_does_not_match_conversation_url(monkeypatch, tmp_path):
    client, ledger = _client(monkeypatch, tmp_path)
    payload = _discovery(source_id="wrong-id", url="https://chatgpt.com/c/real-id")
    response = client.post("/recovery/browser-capture/discover", json=payload)
    assert response.status_code == 200
    assert response.json()["registered"] == 0
    assert ledger.source_count() == 0


def test_rediscovery_does_not_requeue_already_verified_conversation(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    client.post("/recovery/browser-capture/discover", json=_discovery())
    client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"})
    client.post("/recovery/browser-capture/capture", json=_capture())
    response = client.post("/recovery/browser-capture/discover", json=_discovery())
    assert response.status_code == 200
    assert response.json()["registered"] == 1
    assert response.json()["pending"] == 0
    assert response.json()["already_processed"] == 1


def test_provider_scoped_next_never_claims_another_ai_queue(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    chat = _discovery("chatgpt", "conversation-1")
    gemini = _discovery("gemini", "conversation-2", "https://gemini.google.com/app/conversation-2")
    client.post("/recovery/browser-capture/discover", json=chat)
    client.post("/recovery/browser-capture/discover", json=gemini)

    chat_next = client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"}).json()
    gemini_next = client.post("/recovery/browser-capture/next", json={"provider": "gemini"}).json()
    assert chat_next["next"]["provider"] == "chatgpt"
    assert gemini_next["next"]["provider"] == "gemini"


def test_discovery_reports_when_visible_list_scan_hits_bound(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    payload = _discovery()
    payload["truncated"] = True
    response = client.post("/recovery/browser-capture/discover", json=payload)
    assert response.status_code == 200
    assert response.json()["discovery_truncated"] is True


def test_retry_unknown_source_returns_not_found(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    response = client.post(
        "/recovery/browser-capture/retry?provider=chatgpt&source_id=missing",
        json={},
    )
    assert response.status_code == 404


def test_browser_capture_reuses_the_shared_recovery_ledger(monkeypatch, tmp_path):
    shared = RecoveryLedger(tmp_path / "shared.sqlite3")
    monkeypatch.setattr(browser_capture_api, "get_recovery_ledger", lambda: shared)
    assert browser_capture_api._ledger() is shared


def test_immutable_archive_writer_is_atomic_and_never_overwrites(tmp_path):
    destination = tmp_path / "immutable.json"
    assert browser_capture_api._write_immutable_bytes(destination, b"first-version") is True
    assert browser_capture_api._write_immutable_bytes(destination, b"second-version") is False
    assert destination.read_bytes() == b"first-version"
    assert list(tmp_path.glob(".dgm-capture-*.tmp")) == []


def test_sequence_order_conflict_is_archived_but_never_claimed_complete(monkeypatch, tmp_path):
    client, ledger = _client(monkeypatch, tmp_path)
    client.post("/recovery/browser-capture/discover", json=_discovery())
    client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"})
    payload = _capture()
    payload["sequence_order_conflict"] = True

    response = client.post("/recovery/browser-capture/capture", json=payload)

    assert response.status_code == 200
    result = response.json()
    assert result["sequence_order_conflict"] is True
    assert result["truncated"] is False
    assert result["history_completeness"] == "partial_or_unknown"
    assert result["full_history_verified"] is False
    record = json.loads(Path(result["archive_path"]).read_text(encoding="utf-8"))
    assert record["sequence_order_conflict"] is True
    assert ledger.get("chatgpt", "conversation-1").completeness == "visible_snapshot"


def test_reported_message_count_mismatch_forces_partial_history(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(
        browser_capture_api,
        "PROVIDER_OLDEST_BOUNDARY_EVIDENCE",
        {"chatgpt": {"fixture-oldest-marker"}},
    )
    client.post("/recovery/browser-capture/discover", json=_discovery())
    client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"})
    payload = _capture()
    payload["messages_total"] = 3
    payload["history_start_reached"] = True
    payload["oldest_boundary"] = "confirmed"
    payload["oldest_boundary_evidence"] = "fixture-oldest-marker"

    response = client.post("/recovery/browser-capture/capture", json=payload)

    assert response.status_code == 200
    result = response.json()
    assert result["message_count"] == 2
    assert result["messages_total"] == 3
    assert result["history_completeness"] == "partial_or_unknown"
    assert result["full_history_verified"] is False


def test_client_cannot_self_assert_unregistered_oldest_boundary(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    client.post("/recovery/browser-capture/discover", json=_discovery())
    client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"})
    payload = _capture()
    payload["messages_total"] = 2
    payload["history_start_reached"] = True
    payload["oldest_boundary"] = "confirmed"
    payload["oldest_boundary_evidence"] = "invented-dom-marker"

    response = client.post("/recovery/browser-capture/capture", json=payload)

    assert response.status_code == 200
    assert response.json()["history_completeness"] == "partial_or_unknown"
    assert response.json()["full_history_verified"] is False


def test_allowlisted_provider_boundary_evidence_can_confirm_history(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(
        browser_capture_api,
        "PROVIDER_OLDEST_BOUNDARY_EVIDENCE",
        {"chatgpt": {"fixture-oldest-marker"}},
    )
    client.post("/recovery/browser-capture/discover", json=_discovery())
    client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"})
    payload = _capture()
    payload["messages_total"] = 2
    payload["history_start_reached"] = True
    payload["oldest_boundary"] = "confirmed"
    payload["oldest_boundary_evidence"] = "fixture-oldest-marker"

    response = client.post("/recovery/browser-capture/capture", json=payload)

    assert response.status_code == 200
    assert response.json()["history_completeness"] == "oldest_boundary_confirmed"
    assert response.json()["full_history_verified"] is False


def test_deepseek_and_qwen_conversation_urls_are_provider_scoped(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    for provider in ("deepseek", "qwen"):
        discovered = client.post(
            "/recovery/browser-capture/discover",
            json=_discovery(provider),
        )
        assert discovered.status_code == 200, (provider, discovered.text)
        wrong_id = client.post(
            "/recovery/browser-capture/discover",
            json=_discovery(provider, "other-id"),
        )
        assert wrong_id.status_code == 200
        assert wrong_id.json()["registered"] == 0
        assert wrong_id.json()["rejected"] == 1


def test_deepseek_and_qwen_are_independent_visible_ui_capture_providers(monkeypatch, tmp_path):
    client, ledger = _client(monkeypatch, tmp_path)
    for provider in ("deepseek", "qwen"):
        discovered = client.post(
            "/recovery/browser-capture/discover",
            json=_discovery(provider),
        )
        assert discovered.status_code == 200, discovered.text
        assert discovered.json()["registered"] == 1
        claimed = client.post(
            "/recovery/browser-capture/next",
            json={"provider": provider},
        )
        assert claimed.status_code == 200
        assert claimed.json()["next"]["provider"] == provider
        captured = client.post(
            "/recovery/browser-capture/capture",
            json=_capture(provider),
        )
        assert captured.status_code == 200, captured.text
        result = captured.json()
        assert result["provider"] == provider
        assert result["history_completeness"] == "partial_or_unknown"
        assert Path(result["archive_path"]).is_file()
        assert ledger.get(provider, "conversation-1").capture_status == "verified"


def test_live_browser_capture_persists_raw_and_normalized_sources_to_vault(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    vault_root = tmp_path / "portable-vault"
    monkeypatch.setenv("DGM_VAULT_PATH", str(vault_root))
    response = client.post("/recovery/browser-capture/discover", json=_discovery())
    assert response.status_code == 200
    response = client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"})
    assert response.status_code == 200

    captured = client.post("/recovery/browser-capture/capture", json=_capture())

    assert captured.status_code == 200, captured.text
    result = captured.json()
    assert result["vault_status"] == "archived"
    assert Path(result["vault_raw_archive_path"]).is_file()
    assert Path(result["vault_conversation_path"]).is_file()
    vault = VaultCatalog(vault_root)
    records = vault.list_conversations()
    assert len(records) == 1
    assert records[0]["completeness"] == "partial_or_unknown"
    raw = json.loads(Path(result["vault_raw_archive_path"]).read_text(encoding="utf-8"))
    assert raw["capture_method"] == "authenticated_visible_ui"

def test_sequence_conflict_and_reported_count_mismatch_never_claim_full_history(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(
        browser_capture_api,
        "PROVIDER_OLDEST_BOUNDARY_EVIDENCE",
        {"chatgpt": {"fixture-oldest-marker"}},
    )
    client.post("/recovery/browser-capture/discover", json=_discovery())
    client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"})
    payload = _capture()
    payload.update({
        "messages_total": 3,
        "history_start_reached": True,
        "oldest_boundary": "confirmed",
        "oldest_boundary_evidence": "fixture-oldest-marker",
        "sequence_order_conflict": True,
    })

    response = client.post("/recovery/browser-capture/capture", json=payload)

    assert response.status_code == 200
    assert response.json()["messages_total"] == 3
    assert response.json()["sequence_order_conflict"] is True
    assert response.json()["history_completeness"] == "partial_or_unknown"
    assert response.json()["full_history_verified"] is False

def test_explicit_zero_reported_message_count_forces_partial_history(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(
        browser_capture_api,
        "PROVIDER_OLDEST_BOUNDARY_EVIDENCE",
        {"chatgpt": {"fixture-oldest-marker"}},
    )
    client.post("/recovery/browser-capture/discover", json=_discovery())
    client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"})
    payload = _capture()
    payload["messages_total"] = 0
    payload["history_start_reached"] = True
    payload["oldest_boundary"] = "confirmed"
    payload["oldest_boundary_evidence"] = "fixture-oldest-marker"

    response = client.post("/recovery/browser-capture/capture", json=payload)

    assert response.status_code == 200
    assert response.json()["message_count"] == 2
    assert response.json()["messages_total"] == 0
    assert response.json()["history_completeness"] == "partial_or_unknown"


def test_untrusted_oldest_boundary_claim_is_not_echoed_as_effective_evidence(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)

    for provider in ("chatgpt", "gemini", "grok", "deepseek", "qwen", "claude"):
        discovered = client.post(
            "/recovery/browser-capture/discover",
            json=_discovery(provider),
        )
        assert discovered.status_code == 200, (provider, discovered.text)
        claimed = client.post(
            "/recovery/browser-capture/next",
            json={"provider": provider},
        )
        assert claimed.status_code == 200, (provider, claimed.text)

        payload = _capture(provider)
        payload.update({
            "messages_total": 2,
            "history_start_reached": True,
            "oldest_boundary": "confirmed",
            "oldest_boundary_evidence": "invented-dom-marker",
        })
        response = client.post("/recovery/browser-capture/capture", json=payload)

        assert response.status_code == 200, (provider, response.text)
        result = response.json()
        assert result["oldest_boundary"] == "unknown", provider
        assert result["oldest_boundary_evidence"] == "", provider
        assert result["client_reported_oldest_boundary"] == "confirmed", provider
        assert result["client_reported_oldest_boundary_evidence"] == "invented-dom-marker", provider
        assert result["history_completeness"] == "partial_or_unknown", provider
        assert result["full_history_verified"] is False, provider

        archived_record = json.loads(Path(result["archive_path"]).read_text(encoding="utf-8"))
        assert archived_record["oldest_boundary"] == "unknown", provider
        assert archived_record["oldest_boundary_evidence"] == "", provider
        assert archived_record["client_reported_oldest_boundary"] == "confirmed", provider
        assert archived_record["client_reported_oldest_boundary_evidence"] == "invented-dom-marker", provider



def test_explicit_project_capture_binds_extracted_records_and_conflict_is_non_mutating(monkeypatch, tmp_path):
    from core.conversation_intelligence.knowledge_store import ConversationKnowledgeStore
    from core.conversation_intelligence.project_memory_search import ProjectScopedMemorySearch

    client, _ledger = _client(monkeypatch, tmp_path)
    assert client.post("/recovery/browser-capture/discover", json=_discovery()).status_code == 200
    assert client.post("/recovery/browser-capture/next", json={"provider": "chatgpt"}).status_code == 200
    payload = _capture(content="Please preserve this explicit project intent.")
    payload["project_id"] = "AndreVazao/DGM-MAT"
    payload["messages"][1]["content"] = "I recommend keeping the capture pipeline unchanged."

    first = client.post("/recovery/browser-capture/capture", json=payload)
    assert first.status_code == 200, first.text
    database = tmp_path / "storage" / "cognition" / "conversation_intelligence" / "knowledge.sqlite3"
    knowledge = ConversationKnowledgeStore(database)
    index = ProjectScopedMemorySearch(database, read_only=True)
    assert index.search(project_id="andrevazao/dgm-mat", query="explicit project intent")["count"] == 1
    assert index.search(project_id="andrevazao/dgm-mat", query="recommend keeping")["count"] == 1

    conflicting = dict(payload)
    conflicting["project_id"] = "Other/Project"
    rejected = client.post("/recovery/browser-capture/capture", json=conflicting)
    assert rejected.status_code == 503, rejected.text
    assert "project-scoped knowledge indexing did not complete" in rejected.json()["detail"]
    assert index.search(project_id="andrevazao/dgm-mat", query="explicit project intent")["count"] == 1
    assert index.search(project_id="other/project", query="explicit project intent")["count"] == 0
    assert knowledge.summary()["intents"] == 1
    assert knowledge.summary()["proposals"] == 1
