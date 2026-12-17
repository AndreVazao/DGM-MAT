from __future__ import annotations

import hashlib
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.api import runtime_api
from core.api.auth_middleware import LocalSessionAuthMiddleware
from core.api.local_auth_api import extension_session_manager, session_manager
from core.conversation_intelligence.recovery_domain_raw_evidence_importer import (
    RecoveryDomainImportConflict,
    RecoveryDomainRawEvidenceImporter,
)
from core.conversation_intelligence.unified_project_memory_search import UnifiedProjectMemorySearch
from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawEvidenceImporter
from core.recovery.recovery_ledger import RecoveryLedger, RecoverySource


def _sources(tmp_path):
    ledger_path = tmp_path / "recovery-ledger.sqlite3"
    ledger = RecoveryLedger(ledger_path)
    ledger.register(RecoverySource(
        provider="chatgpt",
        source_id="conversation-17",
        title="Raw recovery source",
        source_date="2026-12-17",
        original_location="local-export",
        capture_status="captured",
        raw_sha256="a" * 64,
    ))
    ledger.checkpoint("chatgpt", "conversation-17", capture_status="captured")
    ledger.request_retry("chatgpt", "conversation-17", "operator retry")
    memory = tmp_path / "memory"
    memory.mkdir()
    # The current MemoryEngine writes Python str(dict) to a .json filename.
    (memory / "episodic_1765958400000.json").write_text(
        "{'event': 'kept exactly', 'note': 'not parsed'}", encoding="utf-8"
    )
    return ledger_path, memory


def _importer(tmp_path, ledger_path, memory, vault=None):
    raw = VaultRawEvidenceImporter(vault_root=vault or (tmp_path / "vault"))
    return RecoveryDomainRawEvidenceImporter(
        recovery_ledger_path=ledger_path,
        memory_directory=memory,
        raw_importer=raw,
    )


def test_imports_recovery_ledger_tables_and_domain_file_as_raw_unclassified(tmp_path):
    ledger, memory = _sources(tmp_path)
    importer = _importer(tmp_path, ledger, memory)
    sidecars_before = {
        suffix: (tmp_path / f"recovery-ledger.sqlite3{suffix}").exists()
        for suffix in ("-wal", "-shm")
    }
    result = importer.import_sources(project_id="DGM-MAT", operator_subject="trusted-operator")
    # Reading the ledger must not create WAL sidecars beside the source.
    assert {
        suffix: (tmp_path / f"recovery-ledger.sqlite3{suffix}").exists()
        for suffix in ("-wal", "-shm")
    } == sidecars_before
    assert result["status"] == "completed"
    assert result["classification"] == "raw_unclassified"
    assert result["kind"] is None
    assert result["verified"] is False
    assert result["sources"]["recovery_ledger"]["records_seen"] >= 3
    assert result["sources"]["domain_memory"]["files_seen"] == 1

    found = importer.raw_importer.search(
        project_id="dgm-mat", query="kept exactly", limit=20
    )
    assert found["count"] == 1
    item = found["items"][0]
    assert item["text"] == "{'event': 'kept exactly', 'note': 'not parsed'}"
    assert item["project_id"] == "dgm-mat"
    assert item["provenance"]["source_kind"] == "legacy_domain_memory"
    assert item["provenance"]["source_record_id"] == "episodic_1765958400000.json"
    assert item["provenance"]["source_sha256"] == hashlib.sha256(item["text"].encode()).hexdigest()
    assert item["provenance"]["project_id"] == "dgm-mat"
    assert item["provenance"]["imported_by"] == "trusted-operator"
    assert item["classification"] == "unclassified"
    assert item["verified_fact"] is False

    ledger_hits = importer.raw_importer.search(
        project_id="dgm-mat", query="Raw recovery source", limit=20
    )["items"]
    # Raw search is token-OR: cursor/event rows also match some tokens, so
    # select the recovery_sources record explicitly instead of assuming order.
    ledger_hit = next(
        hit for hit in ledger_hits
        if hit["provenance"]["source_ref"].endswith("#recovery_sources")
    )
    assert ledger_hit["provenance"]["source_kind"] == "recovery_ledger"
    assert ledger_hit["provenance"]["source_ref"].endswith("#recovery_sources")
    assert ledger_hit["provenance"]["source_record_id"] == "chatgpt:conversation-17"
    assert len(ledger_hit["provenance"]["record_sha256"]) == 64
    assert ledger_hit["verified_fact"] is False


def test_project_id_is_required_and_invalid_value_writes_nothing(tmp_path):
    ledger, memory = _sources(tmp_path)
    importer = _importer(tmp_path, ledger, memory)
    with pytest.raises(ValueError):
        importer.import_sources(project_id="", operator_subject="trusted-operator")
    with pytest.raises(ValueError):
        importer.import_sources(project_id="../guess", operator_subject="trusted-operator")
    assert not importer.raw_importer.database_path.exists()


def test_importer_rejects_missing_operator_subject_before_any_write(tmp_path):
    ledger, memory = _sources(tmp_path)
    importer = _importer(tmp_path, ledger, memory)
    with pytest.raises(PermissionError):
        importer.import_sources(project_id="explicit-project", operator_subject="")
    assert not importer.raw_importer.database_path.exists()


def test_same_project_reimport_is_idempotent_and_does_not_change_existing_record(tmp_path):
    ledger, memory = _sources(tmp_path)
    importer = _importer(tmp_path, ledger, memory)
    first = importer.import_sources(project_id="project-a", operator_subject="operator")
    before = importer.raw_importer.search(project_id="project-a", query="kept exactly")["items"][0]
    second = importer.import_sources(project_id="project-a", operator_subject="operator")
    after = importer.raw_importer.search(project_id="project-a", query="kept exactly")["items"][0]
    assert first["records_imported"] > 0
    assert second["records_imported"] == 0
    assert second["records_duplicate"] == first["records_seen"]
    assert before == after


def test_cross_project_conflict_rejects_entire_batch_without_new_rows(tmp_path):
    ledger, memory = _sources(tmp_path)
    importer = _importer(tmp_path, ledger, memory)
    importer.import_sources(project_id="project-a", operator_subject="operator")
    (memory / "semantic_1765958400001.json").write_text("new unique raw record", encoding="utf-8")
    with pytest.raises(RecoveryDomainImportConflict):
        importer.import_sources(project_id="project-b", operator_subject="operator")
    assert importer.raw_importer.search(
        project_id="project-b", query="new unique raw"
    )["count"] == 0


def test_malformed_domain_utf8_fails_before_creating_evidence_store(tmp_path):
    ledger, memory = _sources(tmp_path)
    (memory / "execution_1765958400002.json").write_bytes(b"\xff\xfe")
    importer = _importer(tmp_path, ledger, memory)
    with pytest.raises(ValueError, match="UTF-8"):
        importer.import_sources(project_id="project-a", operator_subject="operator")
    assert not importer.raw_importer.database_path.exists()


def test_mid_transaction_error_rolls_back_all_inserted_records(tmp_path):
    ledger, memory = _sources(tmp_path)
    importer = _importer(tmp_path, ledger, memory)
    importer.raw_importer._ensure_schema()
    with importer.raw_importer._connect() as db:
        db.execute(
            "CREATE TRIGGER reject_raw_insert BEFORE INSERT ON raw_source_messages "
            "BEGIN SELECT RAISE(ABORT, 'forced atomicity test'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        importer.import_sources(project_id="project-a", operator_subject="operator")
    with importer.raw_importer._connect(read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM raw_evidence_sources").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM raw_source_messages").fetchone()[0] == 0


def test_exceeded_domain_file_limit_fails_without_partial_records(tmp_path):
    ledger, memory = _sources(tmp_path)
    (memory / "semantic_1765958400003.json").write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    importer = _importer(tmp_path, ledger, memory)
    with pytest.raises(ValueError, match="2 MiB"):
        importer.import_sources(project_id="project-a", operator_subject="operator")
    assert not importer.raw_importer.database_path.exists()


def test_unified_search_is_project_scoped_and_keeps_raw_provenance(tmp_path):
    ledger, memory = _sources(tmp_path)
    importer = _importer(tmp_path, ledger, memory)
    importer.import_sources(project_id="project-a", operator_subject="operator")
    search = UnifiedProjectMemorySearch(
        knowledge_stores=[], raw_importer=importer.raw_importer
    )
    own = search.search(project_id="project-a", query="kept exactly")
    other = search.search(project_id="project-b", query="kept exactly")
    assert own["count"] == 1
    assert own["items"][0]["kind"] == "raw_source_evidence"
    assert own["items"][0]["category"] == "raw_evidence"
    assert own["items"][0]["verified_fact"] is False
    assert own["items"][0]["provenance"]["source_record_id"] == "episodic_1765958400000.json"
    assert other["count"] == 0


def test_unscoped_legacy_typed_records_remain_excluded(tmp_path):
    from core.conversation_intelligence.knowledge_store import ConversationKnowledgeStore
    from core.conversation_intelligence.models import UserIntent

    ledger, memory = _sources(tmp_path)
    importer = _importer(tmp_path, ledger, memory)
    importer.import_sources(project_id="project-a", operator_subject="operator")
    knowledge_db = tmp_path / "knowledge.sqlite3"
    knowledge = ConversationKnowledgeStore(knowledge_db)
    knowledge.save_intent(UserIntent(intent_id="legacy-unscoped", statement="kept exactly legacy intent"))
    search = UnifiedProjectMemorySearch(
        knowledge_stores=[("cognition", knowledge_db)],
        raw_importer=importer.raw_importer,
    )
    result = search.search(project_id="project-a", query="legacy intent")
    assert result["count"] == 0


def test_import_endpoint_requires_operator_scope_and_explicit_project(tmp_path, monkeypatch):
    ledger, memory = _sources(tmp_path)
    importer = _importer(tmp_path, ledger, memory)
    monkeypatch.setattr(
        "core.conversation_intelligence.recovery_domain_raw_evidence_importer.RecoveryDomainRawEvidenceImporter",
        lambda: importer,
    )
    app = FastAPI()
    app.include_router(runtime_api.router)
    app.add_middleware(
        LocalSessionAuthMiddleware,
        routes=app.router.routes,
        session_manager=session_manager,
        additional_session_managers=(extension_session_manager,),
    )
    client = TestClient(app)
    operator_token, _ = session_manager.create_session(
        subject="operator-user", scopes={"operator", "local-client"}
    )
    operator_headers = {"Authorization": "Bearer " + operator_token}
    assert client.post(
        "/runtime/memory/raw-import/recovery-domain", headers=operator_headers
    ).status_code == 422

    local_token, _ = session_manager.create_session(
        subject="reader", scopes={"local-client"}
    )
    denied = client.post(
        "/runtime/memory/raw-import/recovery-domain?project_id=project-a",
        headers={"Authorization": "Bearer " + local_token},
    )
    assert denied.status_code == 403
    assert not importer.raw_importer.database_path.exists()

    accepted = client.post(
        "/runtime/memory/raw-import/recovery-domain?project_id=project-a",
        headers=operator_headers,
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["classification"] == "raw_unclassified"
