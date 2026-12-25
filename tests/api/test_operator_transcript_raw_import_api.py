from types import SimpleNamespace

import pytest

from core.api import conversation_archive_api
from core.api.security_policy import SecurityScope, classify_route


def _operator_request():
    return SimpleNamespace(state=SimpleNamespace(dgm_principal={
        "session_id": "test-session", "subject": "operator-1", "scopes": ["operator"],
    }))


def test_transcript_raw_import_route_is_operator_only():
    route = classify_route("/runtime/conversations/transcripts/raw-import", ("POST",))
    assert route.scope is SecurityScope.OPERATOR


def test_transcript_import_requires_operator_session():
    request = SimpleNamespace(state=SimpleNamespace(dgm_principal={
        "session_id": None, "scopes": ["local-client"],
    }))
    payload = conversation_archive_api.OperatorTranscriptRawImportRequest(
        source_path="C:/allowed/transcript.md", project_id="alpha", provider="claude",
    )
    with pytest.raises(Exception) as error:
        conversation_archive_api.import_operator_selected_transcript(payload, request)
    assert getattr(error.value, "status_code", None) == 403


def test_transcript_import_passes_only_explicit_operator_values(monkeypatch):
    captured = {}

    class FakeImporter:
        def import_file(self, **kwargs):
            captured.update(kwargs)
            return {"status": "completed", "project_id": kwargs["project_id"]}

    monkeypatch.setattr(
        "core.conversation_intelligence.operator_transcript_raw_importer.OperatorTranscriptRawImporter",
        FakeImporter,
    )
    payload = conversation_archive_api.OperatorTranscriptRawImportRequest(
        source_path="C:/allowed/transcript.md",
        project_id="Project/One",
        provider="gemini",
        conversation_id="operator-conversation",
        title="Operator title",
    )
    result = conversation_archive_api.import_operator_selected_transcript(payload, _operator_request())
    assert captured == {
        "source_path": "C:/allowed/transcript.md",
        "project_id": "Project/One",
        "provider": "gemini",
        "conversation_id": "operator-conversation",
        "title": "Operator title",
        "operator_subject": "operator-1",
    }
    assert result["project_id"] == "Project/One"


def test_transcript_request_rejects_unknown_provider_and_extra_fields():
    with pytest.raises(Exception):
        conversation_archive_api.OperatorTranscriptRawImportRequest(
            source_path="C:/allowed/transcript.md", project_id="alpha", provider="chatgpt",
        )
    with pytest.raises(Exception):
        conversation_archive_api.OperatorTranscriptRawImportRequest(
            source_path="C:/allowed/transcript.md", project_id="alpha", provider="other",
            infer_project=True,
        )


def test_transcript_import_maps_cross_project_conflict_to_409(monkeypatch):
    from core.conversation_intelligence.operator_transcript_raw_importer import TranscriptProjectConflict

    class FakeImporter:
        def import_file(self, **kwargs):
            raise TranscriptProjectConflict("already assigned")

    monkeypatch.setattr(
        "core.conversation_intelligence.operator_transcript_raw_importer.OperatorTranscriptRawImporter",
        FakeImporter,
    )
    payload = conversation_archive_api.OperatorTranscriptRawImportRequest(
        source_path="C:/allowed/transcript.md", project_id="beta", provider="other",
    )
    with pytest.raises(Exception) as error:
        conversation_archive_api.import_operator_selected_transcript(payload, _operator_request())
    assert getattr(error.value, "status_code", None) == 409
