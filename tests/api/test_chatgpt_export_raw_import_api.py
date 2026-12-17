from types import SimpleNamespace
import pytest
from core.api import runtime_api
from core.api.security_policy import SecurityScope, classify_route


def _operator_request():
    return SimpleNamespace(state=SimpleNamespace(dgm_principal={
        "session_id": "test-session", "subject": "operator-user", "scopes": ["operator"],
    }))


def test_chatgpt_raw_import_route_is_operator_only():
    route = classify_route("/runtime/conversations/chatgpt-export/raw-import", ("POST",))
    assert route is not None and route.scope is SecurityScope.OPERATOR


def test_chatgpt_raw_import_endpoint_requires_operator_scope():
    request = SimpleNamespace(state=SimpleNamespace(dgm_principal={
        "session_id": "reader", "subject": "reader", "scopes": ["local-client"],
    }))
    payload = runtime_api.ChatGPTExportRawImportRequest(project_id="project-a", source_path="/allowed/conversations.json")
    with pytest.raises(Exception) as error:
        runtime_api.import_chatgpt_export_raw_evidence(payload, request)
    assert getattr(error.value, "status_code", None) == 403


def test_chatgpt_raw_import_endpoint_passes_explicit_project_and_path(monkeypatch):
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
        project_id="Project-A", source_path="/allowlisted/conversations.json"
    )
    result = runtime_api.import_chatgpt_export_raw_evidence(payload, _operator_request())
    assert captured == {
        "source_path": "/allowlisted/conversations.json",
        "project_id": "project-a", "operator_subject": "operator-user",
    }
    assert result["classification"] == "raw_unclassified"
