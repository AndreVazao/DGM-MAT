from types import SimpleNamespace

import pytest

from core.api import conversation_archive_api
from core.api.security_policy import SecurityScope, classify_route


def _operator_request():
    return SimpleNamespace(state=SimpleNamespace(dgm_principal={
        "session_id": "test-session",
        "subject": "operator",
        "scopes": ["operator"],
    }))


def test_raw_vault_routes_are_operator_only():
    assert classify_route("/runtime/conversations/vault/raw-import", ("POST",)).scope is SecurityScope.OPERATOR
    assert classify_route("/runtime/conversations/vault/raw-search", ("GET",)).scope is SecurityScope.OPERATOR


def test_import_endpoint_requires_operator_scope():
    request = SimpleNamespace(state=SimpleNamespace(dgm_principal={
        "session_id": "read-session", "scopes": ["local-client"],
    }))
    with pytest.raises(Exception) as error:
        conversation_archive_api.import_vault_raw_evidence(
            conversation_archive_api.VaultRawImportRequest(project_id="project/one"),
            request,
        )
    assert getattr(error.value, "status_code", None) == 403


def test_import_endpoint_passes_explicit_project_without_inference(monkeypatch):
    captured = {}

    class FakeImporter:
        def import_project(self, project_id, *, selected_pool_source_sha256):
            captured["project_id"] = project_id
            captured["selected_pool_source_sha256"] = selected_pool_source_sha256
            return {"status": "completed", "project_id": project_id}

    monkeypatch.setattr(
        "core.conversation_intelligence.vault_raw_evidence_importer.VaultRawEvidenceImporter",
        FakeImporter,
    )
    result = conversation_archive_api.import_vault_raw_evidence(
        conversation_archive_api.VaultRawImportRequest(
            project_id="Project/One",
            selected_pool_source_sha256=["a" * 64],
        ),
        _operator_request(),
    )
    assert captured["project_id"] == "Project/One"
    assert captured["selected_pool_source_sha256"] == ["a" * 64]
    assert result["project_id"] == "Project/One"


def test_search_endpoint_passes_explicit_project_and_query(monkeypatch):
    captured = {}

    class FakeImporter:
        def search(self, **kwargs):
            captured.update(kwargs)
            return {"status": "no_results", "project_id": kwargs["project_id"]}

    monkeypatch.setattr(
        "core.conversation_intelligence.vault_raw_evidence_importer.VaultRawEvidenceImporter",
        FakeImporter,
    )
    result = conversation_archive_api.search_vault_raw_evidence(
        _operator_request(), project_id="project/one", q="original source", limit=12,
    )
    assert captured == {
        "project_id": "project/one", "query": "original source", "limit": 12,
    }
    assert result["project_id"] == "project/one"


def test_shared_pool_inventory_is_operator_only_and_read_only(monkeypatch):
    captured = {}

    class FakeImporter:
        def list_pool_sources(self):
            captured["called"] = True
            return {"read_only": True, "items": [{"source_sha256": "a" * 64}]}

    monkeypatch.setattr(
        "core.conversation_intelligence.vault_raw_evidence_importer.VaultRawEvidenceImporter",
        FakeImporter,
    )
    result = conversation_archive_api.list_vault_raw_pool_sources(_operator_request())
    assert captured["called"] is True
    assert result["read_only"] is True


def test_shared_pool_inventory_route_requires_operator_scope():
    assert classify_route(
        "/runtime/conversations/vault/raw-pool", ("GET",)
    ).scope is SecurityScope.OPERATOR
    request = SimpleNamespace(state=SimpleNamespace(dgm_principal={
        "session_id": "read-session", "scopes": ["local-client"],
    }))
    with pytest.raises(Exception) as error:
        conversation_archive_api.list_vault_raw_pool_sources(request)
    assert getattr(error.value, "status_code", None) == 403


def test_import_request_rejects_non_sha256_pool_selectors():
    with pytest.raises(Exception):
        conversation_archive_api.VaultRawImportRequest(
            project_id="alpha",
            selected_pool_source_sha256=["not-a-sha256"],
        )


def test_import_request_rejects_duplicate_pool_selectors():
    with pytest.raises(Exception):
        conversation_archive_api.VaultRawImportRequest(
            project_id="alpha",
            selected_pool_source_sha256=["a" * 64, "A" * 64],
        )


def test_import_endpoint_maps_invalid_source_to_422(monkeypatch):
    class FakeImporter:
        def import_project(self, project_id, *, selected_pool_source_sha256):
            raise ValueError("Vault source is not valid UTF-8 JSON")

    monkeypatch.setattr(
        "core.conversation_intelligence.vault_raw_evidence_importer.VaultRawEvidenceImporter",
        FakeImporter,
    )
    with pytest.raises(Exception) as error:
        conversation_archive_api.import_vault_raw_evidence(
            conversation_archive_api.VaultRawImportRequest(project_id="alpha"),
            _operator_request(),
        )
    assert getattr(error.value, "status_code", None) == 422


def test_import_endpoint_maps_explicit_assignment_conflict_to_409(monkeypatch):
    from core.conversation_intelligence.vault_raw_evidence_importer import VaultProjectAssignmentConflict

    class FakeImporter:
        def import_project(self, project_id, *, selected_pool_source_sha256):
            raise VaultProjectAssignmentConflict("source explicitly belongs to beta")

    monkeypatch.setattr(
        "core.conversation_intelligence.vault_raw_evidence_importer.VaultRawEvidenceImporter",
        FakeImporter,
    )
    with pytest.raises(Exception) as error:
        conversation_archive_api.import_vault_raw_evidence(
            conversation_archive_api.VaultRawImportRequest(project_id="alpha"),
            _operator_request(),
        )
    assert getattr(error.value, "status_code", None) == 409


def test_classification_routes_are_operator_only():
    assert classify_route("/runtime/conversations/vault/raw-classifications", ("POST",)).scope is SecurityScope.OPERATOR
    assert classify_route("/runtime/conversations/vault/classified-search", ("GET",)).scope is SecurityScope.OPERATOR


def test_classification_endpoint_requires_authenticated_operator_and_maps_conflicts(monkeypatch):
    from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawClassificationConflict

    payload = conversation_archive_api.VaultRawClassificationRequest(project_id="alpha", items=[{
        "source_sha256": "a" * 64, "conversation_id": "c", "message_id": "m", "kind": "user_decision",
    }])
    denied = SimpleNamespace(state=SimpleNamespace(dgm_principal={
        "session_id": "reader-session", "scopes": ["local-client"],
    }))
    with pytest.raises(Exception) as error:
        conversation_archive_api.classify_vault_raw_evidence(payload, denied)
    assert getattr(error.value, "status_code", None) == 403

    class FakeImporter:
        def classify_messages(self, **kwargs):
            assert kwargs["project_id"] == "alpha"
            assert kwargs["operator_subject"] == "operator"
            raise VaultRawClassificationConflict("role/kind contradiction")

    monkeypatch.setattr(
        "core.conversation_intelligence.vault_raw_evidence_importer.VaultRawEvidenceImporter",
        FakeImporter,
    )
    with pytest.raises(Exception) as error:
        conversation_archive_api.classify_vault_raw_evidence(payload, _operator_request())
    assert getattr(error.value, "status_code", None) == 409


def test_classified_search_endpoint_passes_project_kind_and_is_operator_only(monkeypatch):
    captured = {}

    class FakeImporter:
        def search_classified(self, **kwargs):
            captured.update(kwargs)
            return {"status": "ok", "count": 0, "items": []}

    monkeypatch.setattr(
        "core.conversation_intelligence.vault_raw_evidence_importer.VaultRawEvidenceImporter",
        FakeImporter,
    )
    result = conversation_archive_api.search_classified_vault_evidence(
        _operator_request(), project_id="alpha", kind="user_intent", q="scope", limit=7,
    )
    assert captured == {
        "project_id": "alpha", "kind": "user_intent", "query": "scope", "limit": 7,
    }
    assert result["count"] == 0
    with pytest.raises(Exception) as error:
        conversation_archive_api.search_classified_vault_evidence(
            SimpleNamespace(state=SimpleNamespace(dgm_principal={"session_id":"x","scopes":["local-client"]})),
            project_id="alpha", kind="user_intent",
        )
    assert getattr(error.value, "status_code", None) == 403


def test_raw_review_queue_and_batch_routes_are_operator_only():
    assert classify_route(
        "/runtime/conversations/vault/raw-unclassified", ("GET",)
    ).scope is SecurityScope.OPERATOR
    assert classify_route(
        "/runtime/conversations/vault/raw-classification-batches/preview", ("POST",)
    ).scope is SecurityScope.OPERATOR
    assert classify_route(
        "/runtime/conversations/vault/raw-classification-batches", ("POST",)
    ).scope is SecurityScope.OPERATOR


def test_raw_classification_pair_request_rejects_forbidden_kind_duplicates_and_overflow():
    pair = {"record_id": "raw1_" + "A" * 24, "kind": "user_intent"}
    with pytest.raises(Exception):
        conversation_archive_api.VaultRawClassificationBatchRequest(
            project_id="alpha", items=[{**pair, "kind": "verified_fact"}],
        )
    with pytest.raises(Exception):
        conversation_archive_api.VaultRawClassificationBatchRequest(
            project_id="alpha", items=[pair, pair],
        )
    with pytest.raises(Exception):
        conversation_archive_api.VaultRawClassificationBatchRequest(
            project_id="alpha", items=[pair] * 101,
        )


def test_raw_unclassified_queue_requires_operator_and_passes_project_filters(monkeypatch):
    captured = {}

    class FakeImporter:
        def list_unclassified(self, **kwargs):
            captured.update(kwargs)
            return {"status": "ok", "project_id": kwargs["project_id"], "read_only": True}

    monkeypatch.setattr(
        "core.conversation_intelligence.vault_raw_evidence_importer.VaultRawEvidenceImporter",
        FakeImporter,
    )
    result = conversation_archive_api.list_vault_raw_unclassified(
        _operator_request(), project_id="alpha", limit=10, offset=20,
        provider="claude", source="abc12345", role="assistant", excerpt_chars=120,
    )
    assert captured == {
        "project_id": "alpha", "limit": 10, "offset": 20,
        "provider": "claude", "source": "abc12345", "role": "assistant",
        "excerpt_chars": 120,
    }
    assert result["read_only"] is True

    denied = SimpleNamespace(state=SimpleNamespace(dgm_principal={
        "session_id": "read-session", "scopes": ["local-client"],
    }))
    with pytest.raises(Exception) as error:
        conversation_archive_api.list_vault_raw_unclassified(
            denied, project_id="alpha",
        )
    assert getattr(error.value, "status_code", None) == 403


def test_raw_classification_batch_preview_and_apply_require_operator(monkeypatch):
    payload = conversation_archive_api.VaultRawClassificationBatchRequest(
        project_id="alpha",
        items=[{"record_id": "raw1_" + "A" * 24, "kind": "user_intent"}],
    )
    denied = SimpleNamespace(state=SimpleNamespace(dgm_principal={
        "session_id": "read-session", "scopes": ["local-client"],
    }))
    with pytest.raises(Exception) as error:
        conversation_archive_api.preview_vault_raw_classification_batch(payload, denied)
    assert getattr(error.value, "status_code", None) == 403
    with pytest.raises(Exception) as error:
        conversation_archive_api.apply_vault_raw_classification_batch(payload, denied)
    assert getattr(error.value, "status_code", None) == 403

    captured = {}

    class FakeImporter:
        def preview_classification_batch(self, **kwargs):
            captured["preview"] = kwargs
            return {"status": "valid", "read_only": True}

        def classify_record_batch(self, **kwargs):
            captured["apply"] = kwargs
            return {"status": "completed", "atomic": True}

    monkeypatch.setattr(
        "core.conversation_intelligence.vault_raw_evidence_importer.VaultRawEvidenceImporter",
        FakeImporter,
    )
    preview = conversation_archive_api.preview_vault_raw_classification_batch(payload, _operator_request())
    applied = conversation_archive_api.apply_vault_raw_classification_batch(payload, _operator_request())
    assert preview["read_only"] is True
    assert applied["atomic"] is True
    assert captured["preview"]["project_id"] == "alpha"
    assert captured["apply"]["operator_subject"] == "operator"
