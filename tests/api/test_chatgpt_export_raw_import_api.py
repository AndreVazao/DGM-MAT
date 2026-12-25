from types import SimpleNamespace
import pytest
from core.api import runtime_api
from core.api.security_policy import SecurityScope, classify_route


def _operator_request():
    return SimpleNamespace(state=SimpleNamespace(dgm_principal={
        "session_id": "test-session", "subject": "operator-user", "scopes": ["operator"],
    }))


def test_chatgpt_preview_and_import_routes_are_operator_only():
    preview = classify_route("/runtime/conversations/chatgpt-export/preview", ("GET",))
    importer = classify_route("/runtime/conversations/chatgpt-export/raw-import", ("POST",))
    assert preview is not None and preview.scope is SecurityScope.OPERATOR
    assert importer is not None and importer.scope is SecurityScope.OPERATOR


def test_chatgpt_preview_endpoint_requires_operator_scope():
    request = SimpleNamespace(state=SimpleNamespace(dgm_principal={
        "session_id": "reader", "subject": "reader", "scopes": ["local-client"],
    }))
    with pytest.raises(Exception) as error:
        runtime_api.preview_chatgpt_export_raw_evidence(
            request, source_path="/allowed/conversations.json"
        )
    assert getattr(error.value, "status_code", None) == 403


def test_chatgpt_preview_endpoint_passes_only_allowlisted_source_and_bounds(monkeypatch):
    captured = {}
    class FakeImporter:
        def preview_file(self, **kwargs):
            captured.update(kwargs)
            return {"status": "preview", "project_assignment_required": True}
    monkeypatch.setattr(
        "core.conversation_intelligence.chatgpt_export_raw_evidence_importer.ChatGPTExportRawEvidenceImporter",
        FakeImporter,
    )
    result = runtime_api.preview_chatgpt_export_raw_evidence(
        _operator_request(), source_path="/allowlisted/conversations.json", limit=20, offset=10
    )
    assert captured == {
        "source_path": "/allowlisted/conversations.json",
        "operator_subject": "operator-user", "limit": 20, "offset": 10,
    }
    assert result["project_assignment_required"] is True


def test_chatgpt_import_endpoint_requires_operator_scope():
    request = SimpleNamespace(state=SimpleNamespace(dgm_principal={
        "session_id": "reader", "subject": "reader", "scopes": ["local-client"],
    }))
    payload = runtime_api.ChatGPTExportRawImportRequest(
        project_id="project-a", source_path="/allowed/conversations.json",
        conversation_ids=["conversation-a"],
    )
    with pytest.raises(Exception) as error:
        runtime_api.import_chatgpt_export_raw_evidence(payload, request)
    assert getattr(error.value, "status_code", None) == 403


def test_chatgpt_import_endpoint_passes_explicit_project_path_and_ids(monkeypatch):
    captured = {}
    class FakeImporter:
        def import_file(self, **kwargs):
            captured.update(kwargs)
            return {"status": "completed", "classification": "raw_unclassified"}
    monkeypatch.setattr(
        "core.conversation_intelligence.chatgpt_export_raw_evidence_importer.ChatGPTExportRawEvidenceImporter",
        FakeImporter,
    )
    payload = runtime_api.ChatGPTExportRawImportRequest(
        project_id="Project-A", source_path="/allowlisted/conversations.json",
        conversation_ids=["conversation-a", "conversation-b"],
    )
    result = runtime_api.import_chatgpt_export_raw_evidence(payload, _operator_request())
    assert captured == {
        "source_path": "/allowlisted/conversations.json",
        "project_id": "project-a", "conversation_ids": ["conversation-a", "conversation-b"],
        "operator_subject": "operator-user",
    }
    assert result["classification"] == "raw_unclassified"


def test_chatgpt_import_request_requires_explicit_nonempty_selection():
    with pytest.raises(Exception):
        runtime_api.ChatGPTExportRawImportRequest(
            project_id="project-a", source_path="/allowed/conversations.json", conversation_ids=[]
        )
