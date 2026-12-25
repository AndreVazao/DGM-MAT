import json

import pytest

from core.conversation_intelligence.knowledge_store import ConversationKnowledgeStore
from core.conversation_intelligence.models import UserIntent
from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawEvidenceImporter
from core.memory.memory_engine import MemoryEngine
from core.storage.storage_manager import RuntimeStorageManager


def _engine(tmp_path):
    return MemoryEngine(
        storage=RuntimeStorageManager(str(tmp_path / "runtime")),
        raw_importer=VaultRawEvidenceImporter(tmp_path / "vault"),
    )


def test_project_id_is_required_for_store_and_search(tmp_path):
    engine = _engine(tmp_path)
    with pytest.raises(ValueError, match="project_id"):
        engine.store_memory("episodic", {"text": "explicit scope"})
    with pytest.raises(ValueError, match="project_id"):
        engine.search_memory("explicit scope")


def test_store_writes_valid_json_and_searchable_raw_record(tmp_path):
    engine = _engine(tmp_path)
    saved = engine.store_memory("episodic", {"text": "remember this exact observation", "count": 3}, project_id="project-alpha")
    with open(saved["path"], encoding="utf-8") as stream:
        document = json.load(stream)
    assert document["schema"] == "dgm-mat.memory-engine-record.v1"
    assert document["project_id"] == "project-alpha"
    assert document["content"] == {"text": "remember this exact observation", "count": 3}
    assert saved["kind"] == "raw_source_evidence"
    assert saved["classification"] == "raw_unclassified"
    assert saved["verified_fact"] is False
    found = engine.search_memory("exact observation", project_id="project-alpha")
    assert found["status"] == "ok"
    assert found["count"] == 1
    item = found["items"][0]
    assert item["kind"] == "raw_source_evidence"
    assert item["verified_fact"] is False
    assert item["provenance"]["domain"] == "episodic"
    assert item["provenance"]["source_sha256"] == saved["source_sha256"]


def test_search_isolates_projects_and_preserves_empty_status(tmp_path):
    engine = _engine(tmp_path)
    engine.store_memory("semantic", {"text": "isolated alpha phrase"}, project_id="alpha")
    other = engine.search_memory("isolated alpha phrase", project_id="beta")
    assert other["status"] == "no_results"
    assert other["count"] == 0
    assert engine.search_memory("isolated alpha phrase", project_id="alpha")["count"] == 1


def test_domain_filter_does_not_cross_memory_domains(tmp_path):
    engine = _engine(tmp_path)
    engine.store_memory("episodic", {"text": "same query phrase"}, project_id="alpha")
    engine.store_memory("architecture", {"text": "same query phrase"}, project_id="alpha")
    found = engine.search_memory("same query phrase", "architecture", project_id="alpha")
    assert found["count"] == 1
    assert found["items"][0]["provenance"]["domain"] == "architecture"


def test_search_preserves_existing_typed_kind_and_provenance(tmp_path, monkeypatch):
    database = tmp_path / "typed-knowledge.sqlite3"
    knowledge = ConversationKnowledgeStore(database)
    knowledge.save_intent(
        UserIntent(intent_id="intent-1", statement="explicit typed memory phrase"),
        project_id="alpha",
    )
    monkeypatch.setattr(
        "core.conversation_intelligence.unified_project_memory_search.project_memory_store_paths",
        lambda: [("cognition", database)],
    )
    engine = _engine(tmp_path)
    result = engine.search_memory("typed memory phrase", project_id="alpha")
    assert result["count"] == 1
    assert result["items"][0]["kind"] == "user_intent"
    assert result["items"][0]["category"] == "project_knowledge"
    assert result["items"][0]["verified_fact"] is False
    assert result["items"][0]["provenance"]


def test_consolidation_reports_honest_unimplemented_state(tmp_path):
    assert _engine(tmp_path).consolidate() == {
        "status": "not_implemented",
        "reason": "bounded_non_destructive_consolidation_not_implemented",
        "mutated": False,
        "history_rewritten": False,
        "provider_contacted": False,
        "network_used": False,
    }


def test_invalid_json_values_are_rejected_before_writing(tmp_path):
    engine = _engine(tmp_path)
    with pytest.raises(ValueError):
        engine.store_memory("episodic", {"not_json": object()}, project_id="alpha")
    with pytest.raises(ValueError):
        engine.store_memory("episodic", {"not_finite": float("nan")}, project_id="alpha")


def test_domain_filter_searches_beyond_caller_limit_window(tmp_path):
    engine = _engine(tmp_path)
    for index in range(5):
        engine.store_memory("episodic", {"text": f"common phrase {index}"}, project_id="alpha")
    engine.store_memory("architecture", {"text": "common phrase arch"}, project_id="alpha")
    found = engine.search_memory("common phrase", "architecture", project_id="alpha", limit=2)
    assert found["count"] == 1
    assert found["items"][0]["provenance"]["domain"] == "architecture"


def test_index_failure_rolls_back_json_file(tmp_path):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    engine = MemoryEngine(
        storage=RuntimeStorageManager(str(tmp_path / "runtime")),
        raw_importer=VaultRawEvidenceImporter(blocker),
    )
    with pytest.raises(RuntimeError):
        engine.store_memory("episodic", {"text": "orphan check"}, project_id="alpha")
    assert list((tmp_path / "runtime").rglob("*.json")) == []
