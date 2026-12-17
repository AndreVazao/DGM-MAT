from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest

from core.conversation_intelligence.knowledge_store import ConversationKnowledgeStore
from core.conversation_intelligence.models import AIProposal, UserDecision, UserIntent, VerifiedFact
from core.conversation_intelligence.project_memory_search import ProjectScopedMemorySearch
from core.conversation_intelligence.unified_project_memory_search import UnifiedProjectMemorySearch
from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawEvidenceImporter


def _seed_raw(root):
    path = root / "projects" / "alpha" / "conversations" / "source.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "dgm-mat.vault-conversation.v1",
        "provider": "chatgpt",
        "conversation_id": "unified-conversation",
        "messages": [
            {"message_id": "classified-message", "role": "user", "content": "Unified phrase shared evidence", "sequence": 0},
            {"message_id": "raw-message", "role": "assistant", "content": "Unified phrase raw only evidence", "sequence": 1},
        ],
    }
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    path.write_bytes(encoded)
    return hashlib.sha256(encoded).hexdigest()


def _seed_knowledge(database):
    store = ConversationKnowledgeStore(database)
    project = "alpha"
    store.save_intent(UserIntent(
        intent_id="typed-intent", statement="Unified phrase typed intent",
        source_conversation_id="typed-conversation", source_message_id="typed-intent-message",
    ), project_id=project)
    store.save_intent(UserIntent(
        intent_id="legacy-unbound", statement="Unified phrase legacy unscoped",
    ))
    store.save_proposal(AIProposal(
        proposal_id="typed-proposal", statement="Unified phrase typed proposal",
        source_conversation_id="typed-conversation", source_message_id="typed-proposal-message",
    ), project_id=project)
    store.save_decision(UserDecision(
        decision_id="typed-decision", statement="Unified phrase typed decision",
        status="confirmed", source_conversation_id="typed-conversation",
        source_message_id="typed-decision-message", confirmed_by_user=True,
    ))
    ProjectScopedMemorySearch(database).bind_record("decision", "typed-decision", project)
    sha = "a" * 40
    store.save_verified_fact(VerifiedFact(
        fact_id="typed-fact",
        subject="Unified phrase",
        statement="Unified phrase technically verified",
        scope="repository",
        source_type="git_commit",
        source_ref=f"https://github.com/AndreVazao/DGM-MAT/commit/{sha}",
        source_sha=sha,
        observed_at="2026-12-01T00:00:00Z",
        verified_at="2026-12-02T00:00:00Z",
        verified_by="test-fixture",
        evidence=[f"commit:{sha}", f"https://github.com/AndreVazao/DGM-MAT/commit/{sha}"],
    ), project_id=project)


def _search(root, database):
    importer = VaultRawEvidenceImporter(root)
    source_sha = _seed_raw(root)
    importer.import_project("alpha")
    importer.classify_messages(project_id="alpha", items=[{
        "source_sha256": source_sha,
        "conversation_id": "unified-conversation",
        "message_id": "classified-message",
        "kind": "user_intent",
    }], operator_subject="unit-test-operator")
    _seed_knowledge(database)
    return UnifiedProjectMemorySearch(
        knowledge_stores=[("cognition", database)],
        raw_importer=importer,
    )


def test_unified_search_covers_raw_classified_typed_and_verified_without_category_conflation(tmp_path):
    root = tmp_path / "vault"
    database = tmp_path / "knowledge.sqlite3"
    search = _search(root, database)

    result = search.search(project_id="alpha", query="Unified phrase", limit=20)
    assert result["status"] == "ok"
    assert result["count"] == 6
    assert {item["kind"] for item in result["items"]} == {
        "raw_source_evidence", "user_intent", "ai_proposal", "user_decision", "verified_fact",
    }
    assert len([item for item in result["items"] if item["category"] == "raw_classification"]) == 1
    assert len([item for item in result["items"] if item["category"] == "raw_evidence"]) == 1
    assert len([item for item in result["items"] if item["category"] == "project_knowledge"]) == 4
    assert not any(item.get("record_id") == "legacy-unbound" for item in result["items"])
    verified = [item for item in result["items"] if item["kind"] == "verified_fact"]
    assert len(verified) == 1 and verified[0]["verified_fact"] is True
    assert all(item["verified_fact"] is False for item in result["items"] if item["kind"] != "verified_fact")

    classified = [item for item in result["items"] if item["category"] == "raw_classification"][0]
    assert classified["source_sha256"]
    assert classified["provenance"]["raw_source_link"]["message_id"] == "classified-message"
    assert classified["provenance"]["raw_provenance"]["archive_relpath"].endswith("source.json")

    # The same source message exists in both raw and classified tables, but only
    # its classified representation is counted. An unclassified sibling remains raw.
    assert not any(
        item.get("message_id") == "classified-message" and item["kind"] == "raw_source_evidence"
        for item in result["items"]
    )
    assert any(item.get("message_id") == "raw-message" and item["kind"] == "raw_source_evidence" for item in result["items"])


def test_unified_kind_filter_project_isolation_and_deterministic_order(tmp_path):
    search = _search(tmp_path / "vault", tmp_path / "knowledge.sqlite3")
    first = search.search(project_id="alpha", query="Unified phrase", limit=20)
    second = search.search(project_id="alpha", query="Unified phrase", limit=20)
    assert first["items"] == second["items"]

    intent = search.search(project_id="alpha", query="Unified phrase", kind="user_intent")
    assert intent["count"] == 2
    assert {item["category"] for item in intent["items"]} == {"raw_classification", "project_knowledge"}

    only_raw = search.search(project_id="alpha", query="Unified phrase", kind="raw_source_evidence")
    assert only_raw["count"] == 1
    assert only_raw["items"][0]["message_id"] == "raw-message"

    facts = search.search(project_id="alpha", query="Unified phrase", kind="verified_fact")
    assert facts["count"] == 1
    assert facts["items"][0]["verified_fact"] is True

    other = search.search(project_id="beta", query="Unified phrase")
    assert other["count"] == 0
    assert other["items"] == []


def test_unified_search_is_bounded_and_reports_unavailable_store(tmp_path):
    root = tmp_path / "vault"
    database = tmp_path / "corrupt.sqlite3"
    database.write_bytes(b"not sqlite database")
    search = UnifiedProjectMemorySearch(
        knowledge_stores=[("cognition", database)],
        raw_importer=VaultRawEvidenceImporter(root),
    )
    result = search.search(project_id="alpha", query="bounded query", limit=3)
    assert result["status"] == "store_unavailable"
    assert result["stores_unavailable"] == ["cognition"]
    assert any(store["name"] == "cognition" and store["status"] == "unavailable" for store in result["stores"])

    with pytest.raises(ValueError, match="between 1 and 50"):
        search.search(project_id="alpha", query="bounded", limit=51)
    with pytest.raises(ValueError, match="unsupported"):
        search.search(project_id="alpha", query="bounded", kind="unknown")


def test_unified_search_does_not_create_or_mutate_store_schema(tmp_path):
    database = tmp_path / "knowledge.sqlite3"
    _seed_knowledge(database)
    raw_root = tmp_path / "vault"
    importer = VaultRawEvidenceImporter(raw_root)
    _seed_raw(raw_root)
    importer.import_project("alpha")

    def snapshot(path):
        with sqlite3.connect(path) as db:
            return db.execute(
                "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
            ).fetchall()

    before = snapshot(database)
    raw_before = snapshot(importer.database_path)
    archive_before = (raw_root / "projects" / "alpha" / "conversations" / "source.json").read_bytes()
    result = UnifiedProjectMemorySearch(
        knowledge_stores=[("cognition", database)],
        raw_importer=importer,
    ).search(project_id="alpha", query="Unified phrase")
    after = snapshot(database)
    raw_after = snapshot(importer.database_path)
    archive_after = (raw_root / "projects" / "alpha" / "conversations" / "source.json").read_bytes()
    assert result["read_only"] is True
    assert before == after
    assert raw_before == raw_after
    assert archive_before == archive_after
    assert ProjectScopedMemorySearch(database, read_only=True).search(
        project_id="beta", query="Unified phrase"
    )["count"] == 0


def test_unified_matched_terms_are_words_not_characters(tmp_path):
    search = _search(tmp_path / "vault", tmp_path / "knowledge.sqlite3")
    result = search.search(project_id="alpha", query="Unified phrase", limit=20)
    for item in result["items"]:
        assert item["matched_terms"] == ["unified", "phrase"], item
    # Raw/classified must not outrank typed knowledge through inflated
    # per-character matched-term counts.
    assert [len(item["matched_terms"]) for item in result["items"]] == [2] * result["count"]


def test_unified_tokenless_query_is_rejected(tmp_path):
    search = _search(tmp_path / "vault", tmp_path / "knowledge.sqlite3")
    with pytest.raises(ValueError, match="searchable token"):
        search.search(project_id="alpha", query="!!!")

 
def test_unified_classification_dedup_is_independent_of_raw_and_classified_50_caps(tmp_path):
    root = tmp_path / "vault"
    importer = VaultRawEvidenceImporter(root)
    source_path = root / "projects" / "alpha" / "conversations" / "many.json"
    source_path.parent.mkdir(parents=True, exist_ok=True)
    messages = [
        {"message_id": "aaa-target" if index == 0 else f"message-{index:03d}",
         "role": "user", "content": "cap boundary target phrase", "sequence": index}
        for index in range(65)
    ]
    payload = {"schema": "dgm-mat.vault-conversation.v1", "provider": "chatgpt",
               "conversation_id": "many-conversation", "messages": messages}
    encoded = json.dumps(payload).encode("utf-8")
    source_path.write_bytes(encoded)
    source_sha = hashlib.sha256(encoded).hexdigest()
    importer.import_project("alpha")
    classifications = [{
        "source_sha256": source_sha, "conversation_id": "many-conversation",
        "message_id": f"message-{index:03d}", "kind": "user_intent",
    } for index in range(1, 65)]
    classifications.append({
        "source_sha256": source_sha, "conversation_id": "many-conversation",
        "message_id": "aaa-target", "kind": "user_intent",
    })
    importer.classify_messages(project_id="alpha", items=classifications,
                               operator_subject="test-operator")
    search = UnifiedProjectMemorySearch(knowledge_stores=[], raw_importer=importer)

    all_kinds = search.search(project_id="alpha", query="cap boundary target phrase", limit=50)
    assert all_kinds["classification_resolution"]["status"] == "complete"
    assert not any(item.get("message_id") == "aaa-target" and item["kind"] == "raw_source_evidence"
                   for item in all_kinds["items"])
    classified = [item for item in all_kinds["items"] if item.get("message_id") == "aaa-target"]
    assert len(classified) == 1 and classified[0]["kind"] == "user_intent"

    only_intent = search.search(project_id="alpha", query="cap boundary target phrase",
                                kind="user_intent", limit=50)
    assert any(item.get("message_id") == "aaa-target" and item["kind"] == "user_intent"
               for item in only_intent["items"])
    only_raw = search.search(project_id="alpha", query="cap boundary target phrase",
                             kind="raw_source_evidence", limit=50)
    assert not any(item.get("message_id") == "aaa-target" for item in only_raw["items"])


def test_unified_search_rejects_more_than_twelve_unique_query_tokens(tmp_path):
    search = _search(tmp_path / "vault", tmp_path / "knowledge.sqlite3")
    query = " ".join(f"token{index}" for index in range(13))
    with pytest.raises(ValueError, match="at most 12 unique"):
        search.search(project_id="alpha", query=query)


def test_unified_search_suppresses_raw_when_classification_resolution_is_unavailable(tmp_path):
    root = tmp_path / "vault"
    importer = VaultRawEvidenceImporter(root)
    _seed_raw(root)
    importer.import_project("alpha")
    with sqlite3.connect(importer.database_path) as db:
        db.execute("DROP TABLE raw_message_classifications")
    result = UnifiedProjectMemorySearch(knowledge_stores=[], raw_importer=importer).search(
        project_id="alpha", query="Unified phrase", limit=20
    )
    assert result["classification_resolution"]["status"] == "incomplete"
    # No other store contributes results, so this is store_unavailable, not partial.
    assert result["status"] == "store_unavailable"
    assert not any(item["kind"] == "raw_source_evidence" for item in result["items"])
    assert "raw_vault" in result["stores_unavailable"]
    fact_only = UnifiedProjectMemorySearch(knowledge_stores=[], raw_importer=importer).search(
        project_id="alpha", query="Unified phrase", kind="verified_fact"
    )
    raw_store = [store for store in fact_only["stores"] if store["name"] == "raw_vault"][0]
    assert raw_store["status"] != "searched"
    assert "raw_vault" in fact_only["stores_unavailable"]
