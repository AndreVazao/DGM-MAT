from __future__ import annotations

import sqlite3

import pytest

from core.conversation_intelligence.knowledge_store import ConversationKnowledgeStore
from core.conversation_intelligence.models import AIProposal, UserDecision, UserIntent, VerifiedFact
from core.conversation_intelligence.project_memory_search import ProjectScopedMemorySearch


def _fact(fact_id="fact-1", statement="Verified installer build passed"):
    return VerifiedFact(
        fact_id=fact_id, subject="DGM-MAT installer", statement=statement, scope="repository",
        source_type="git_commit", source_ref="https://github.com/AndreVazao/DGM-MAT/commit/" + "a" * 40,
        source_sha="a" * 40, observed_at="2026-12-15T10:00:00Z",
        verified_at="2026-12-15T10:01:00Z", verified_by="automation:test",
        evidence=["commit:" + "a" * 40],
    )


def test_project_search_isolation_and_unbound_legacy_exclusion(tmp_path):
    db = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(db)
    store.save_intent(UserIntent(intent_id="intent-a", statement="private alpha note"))
    store.save_intent(UserIntent(intent_id="intent-b", statement="private beta note"))
    index = ProjectScopedMemorySearch(db)
    index.bind_record("intent", "intent-a", "AndreVazao/DGM-MAT")
    index.bind_record("intent", "intent-b", "Other/Project")
    assert [x["record_id"] for x in index.search(project_id="AndreVazao/DGM-MAT", query="private alpha")["items"]] == ["intent-a"]
    assert index.search(project_id="AndreVazao/DGM-MAT", query="beta")["count"] == 0


def test_search_preserves_four_record_types_and_provenance(tmp_path):
    db = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(db)
    store.save_intent(UserIntent(intent_id="i", statement="common searchable phrase", source_conversation_id="conv-u", source_message_id="msg-u"))
    store.save_proposal(AIProposal(proposal_id="p", statement="common searchable phrase", source_conversation_id="conv-ai", source_message_id="msg-ai"))
    store.save_decision(UserDecision(decision_id="d", statement="common searchable phrase", source_conversation_id="conv-d", source_message_id="msg-d", confirmed_by_user=True, status="confirmed"))
    store.save_verified_fact(_fact(statement="common searchable phrase"))
    index = ProjectScopedMemorySearch(db)
    for kind, record_id in [("intent", "i"), ("proposal", "p"), ("decision", "d"), ("verified_fact", "fact-1")]:
        index.bind_record(kind, record_id, "AndreVazao/DGM-MAT")
    result = index.search(project_id="AndreVazao/DGM-MAT", query="common searchable", limit=10)
    assert {item["record_type"] for item in result["items"]} == {"intent", "proposal", "decision", "verified_fact"}
    by_type = {item["record_type"]: item for item in result["items"]}
    assert by_type["intent"]["provenance"]["source_message_id"] == "msg-u"
    assert by_type["proposal"]["provenance"]["kind"] == "ai_proposal"
    assert by_type["decision"]["provenance"]["confirmed_by_user"] is True
    assert by_type["verified_fact"]["provenance"]["kind"] == "verified_fact"
    assert by_type["verified_fact"]["provenance"]["source_type"] == "git_commit"
    assert by_type["proposal"]["provenance"]["kind"] != by_type["verified_fact"]["provenance"]["kind"]


def test_search_limits_empty_query_no_results_and_empty_store(tmp_path):
    db = tmp_path / "empty.sqlite3"
    index = ProjectScopedMemorySearch(db)
    assert index.search(project_id="Project/One", query="")["status"] == "empty_query"
    assert index.search(project_id="Project/One", query="not present")["status"] == "no_results"
    with pytest.raises(ValueError, match="between 1 and 50"):
        index.search(project_id="Project/One", query="x", limit=51)
    with pytest.raises(ValueError):
        index.search(project_id="Project/One", query="x", limit=0)


def test_binding_is_explicit_immutable_and_requires_existing_record(tmp_path):
    db = tmp_path / "knowledge.sqlite3"
    ConversationKnowledgeStore(db).save_intent(UserIntent(intent_id="i", statement="explicitly assigned"))
    index = ProjectScopedMemorySearch(db)
    with pytest.raises(ValueError, match="does not exist"):
        index.bind_record("intent", "missing", "Project/One")
    index.bind_record("intent", "i", "Project/One")
    index.bind_record("intent", "i", "Project/One")
    with pytest.raises(ValueError, match="immutable"):
        index.bind_record("intent", "i", "Project/Two")


def test_additive_project_binding_migration_preserves_legacy_rows_fail_closed(tmp_path):
    db = tmp_path / "legacy.sqlite3"
    store = ConversationKnowledgeStore(db)
    store.save_intent(UserIntent(intent_id="legacy", statement="legacy content must remain preserved"))
    index = ProjectScopedMemorySearch(db)
    assert index.search(project_id="Project/One", query="legacy content")["count"] == 0
    with sqlite3.connect(db) as connection:
        assert connection.execute("SELECT statement FROM user_intents WHERE intent_id='legacy'").fetchone()[0] == "legacy content must remain preserved"
        columns = {row[1] for row in connection.execute("PRAGMA table_info(knowledge_project_bindings)")}
        assert {"record_type", "record_id", "project_id"}.issubset(columns)


def test_unicode_portuguese_terms_and_explicit_reindex_after_record_update(tmp_path):
    db = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(db)
    store.save_intent(UserIntent(intent_id="pt", statement="memória pesquisável com decisão explícita"))
    index = ProjectScopedMemorySearch(db)
    index.bind_record("intent", "pt", "AndreVazao/DGM-MAT")
    assert index.search(project_id="AndreVazao/DGM-MAT", query="memória pesquisável")["count"] == 1
    store.save_intent(UserIntent(intent_id="pt", statement="memória pesquisável com evidência atualizada"))
    index.bind_record("intent", "pt", "AndreVazao/DGM-MAT")
    assert index.search(project_id="AndreVazao/DGM-MAT", query="decisão explícita")["count"] == 0
    assert index.search(project_id="AndreVazao/DGM-MAT", query="evidência atualizada")["count"] == 1


def test_stale_index_entry_never_returns_updated_record_under_old_terms(tmp_path):
    db = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(db)
    store.save_intent(UserIntent(intent_id="i", statement="zebra original wording"))
    index = ProjectScopedMemorySearch(db)
    index.bind_record("intent", "i", "Project/One")
    # Record updated without explicit reindexing: old terms must not
    # surface the new text as a match.
    store.save_intent(UserIntent(intent_id="i", statement="giraffe replaced wording"))
    result = index.search(project_id="Project/One", query="zebra original")
    assert result["count"] == 0
    assert result["status"] == "no_results"


def test_read_only_search_does_not_create_index_tables_or_directories(tmp_path):
    db = tmp_path / "existing.sqlite3"
    ConversationKnowledgeStore(db)
    with sqlite3.connect(db) as connection:
        before = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
    result = ProjectScopedMemorySearch(db, read_only=True).search(
        project_id="Project/One", query="anything"
    )
    with sqlite3.connect(db) as connection:
        after = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
    assert result["status"] == "index_unavailable"
    assert before == after


def test_single_character_tokens_and_case_insensitive_project_identity(tmp_path):
    db = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(db)
    store.save_intent(UserIntent(intent_id="one", statement="A x 7"))
    index = ProjectScopedMemorySearch(db)
    index.bind_record("intent", "one", "AndreVazao/DGM-MAT")
    result = index.search(project_id="andrevazao/dgm-mat", query="x")
    assert result["count"] == 1
    assert result["items"][0]["record_id"] == "one"


def test_binding_table_schema_collision_fails_closed(tmp_path):
    db = tmp_path / "collision.sqlite3"
    ConversationKnowledgeStore(db)
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE knowledge_project_bindings (wrong TEXT)")
    with pytest.raises(RuntimeError, match="incompatible"):
        ProjectScopedMemorySearch(db)


def test_production_mission_api_passes_explicit_project_id(monkeypatch):
    from types import SimpleNamespace
    from core.api import runtime_api

    captured = {}
    def fake_create_mission(goal, description, repository_page=None, project_id=None):
        captured["project_id"] = project_id
        return SimpleNamespace(mission_id="mission_test1234", status=SimpleNamespace(value="CREATED"), metadata={})
    monkeypatch.setattr(runtime_api.mission_engine, "create_mission", fake_create_mission)
    result = runtime_api.create_mission(runtime_api.MissionCreate(
        goal="summarize architecture", project_id="AndreVazao/DGM-MAT"
    ))
    assert result["status"] == "success"
    assert captured["project_id"] == "andrevazao/dgm-mat"


def test_operator_binding_surface_is_classified_as_operator():
    from core.api.security_policy import SecurityScope, classify_route
    route = classify_route("/runtime/memory/bind", ("POST",))
    assert route is not None
    assert route.scope is SecurityScope.OPERATOR


def test_operator_binding_surface_binds_existing_record_without_inference(tmp_path, monkeypatch):
    from core.api import runtime_api
    from core.conversation_intelligence import project_memory_search as search_module

    db = tmp_path / "knowledge.sqlite3"
    ConversationKnowledgeStore(db).save_intent(
        UserIntent(intent_id="operator-bound", statement="explicitly reviewed content")
    )
    monkeypatch.setattr(search_module, "project_memory_store_paths", lambda: [("cognition", db)])
    response = runtime_api.bind_project_memory_record(runtime_api.ProjectMemoryBindRequest(
        store="cognition", record_type="intent", record_id="operator-bound",
        project_id="AndreVazao/DGM-MAT",
    ))
    assert response["status"] == "bound"
    assert ProjectScopedMemorySearch(db, read_only=True).search(
        project_id="andrevazao/dgm-mat", query="reviewed content"
    )["count"] == 1


def test_sql_injection_shaped_query_remains_data_and_cannot_escape_project_filter(tmp_path):
    db = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(db)
    store.save_intent(UserIntent(intent_id="secret", statement="private project content"))
    index = ProjectScopedMemorySearch(db)
    index.bind_record("intent", "secret", "Project/One")
    result = index.search(project_id="Project/Two", query="' OR 1=1 --")
    assert result["count"] == 0
    assert result["status"] == "no_results"


def test_search_requires_matching_binding_even_if_index_has_cross_project_row(tmp_path):
    db = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(db)
    store.save_intent(UserIntent(intent_id="bound-b", statement="private indexed text"))
    index = ProjectScopedMemorySearch(db)
    index.bind_record("intent", "bound-b", "Project/Two")
    with sqlite3.connect(db) as connection:
        connection.execute(
            "INSERT INTO knowledge_search_terms(project_id,record_type,record_id,token) VALUES(?,?,?,?)",
            ("project/one", "intent", "bound-b", "private"),
        )
    result = ProjectScopedMemorySearch(db, read_only=True).search(
        project_id="Project/One", query="private"
    )
    assert result["count"] == 0


def test_read_only_wal_store_without_existing_shm_is_skipped_without_mutation(tmp_path):
    db = tmp_path / "wal-knowledge.sqlite3"
    ConversationKnowledgeStore(db)
    wal = db.with_name(db.name + "-wal")
    shm = db.with_name(db.name + "-shm")
    wal.write_bytes(b"existing wal marker")
    # Simulate a WAL database without its pre-existing shared-memory sidecar.
    shm.unlink(missing_ok=True)
    assert not shm.exists()
    assert ProjectScopedMemorySearch.store_has_knowledge(db) is False
    assert not shm.exists()
    with pytest.raises(sqlite3.OperationalError, match="shared-memory"):
        ProjectScopedMemorySearch(db, read_only=True)._connect()
    assert not shm.exists()


def test_matched_terms_are_exact_tokens_not_substrings(tmp_path):
    db = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(db)
    store.save_intent(UserIntent(intent_id="i1", statement="alpha beta"))
    index = ProjectScopedMemorySearch(db)
    index.bind_record("intent", "i1", "Proj/One")
    result = index.search(project_id="Proj/One", query="alpha alp et a")
    assert result["count"] == 1
    assert result["items"][0]["matched_terms"] == ["alpha"]


def test_stale_candidates_do_not_hide_valid_record_beyond_first_page(tmp_path):
    db = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(db)
    for n in range(20):
        store.save_intent(UserIntent(intent_id=f"a{n:02d}", statement="commonterm stale"))
    store.save_intent(UserIntent(intent_id="zz-valid", statement="commonterm valid"))
    index = ProjectScopedMemorySearch(db)
    for n in range(20):
        index.bind_record("intent", f"a{n:02d}", "Proj/One")
    index.bind_record("intent", "zz-valid", "Proj/One")
    for n in range(20):
        store.save_intent(UserIntent(intent_id=f"a{n:02d}", statement="rewritten entirely"))
    result = index.search(project_id="Proj/One", query="commonterm", limit=1)
    assert [item["record_id"] for item in result["items"]] == ["zz-valid"]


def test_unreadable_store_is_reported_unavailable_not_silently_skipped(tmp_path, monkeypatch):
    from core.api import runtime_api
    from core.conversation_intelligence import project_memory_search as search_module

    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"not a database at all" * 10)
    assert ProjectScopedMemorySearch.store_is_unreadable(corrupt) is True
    assert ProjectScopedMemorySearch.store_is_unreadable(tmp_path / "missing.sqlite3") is False
    monkeypatch.setattr(
        search_module, "project_memory_store_paths", lambda: [("cognition", corrupt)]
    )
    response = runtime_api.search_project_memory(
        project_id="AndreVazao/DGM-MAT", q="anything", limit=20
    )
    assert response["status"] == "store_unavailable"
    assert response["stores_unavailable"] == ["cognition"]
    assert response["project_id"] == "andrevazao/dgm-mat"


def test_bind_response_echoes_canonical_project_id(tmp_path, monkeypatch):
    from core.api import runtime_api
    from core.conversation_intelligence import project_memory_search as search_module

    db = tmp_path / "knowledge.sqlite3"
    ConversationKnowledgeStore(db).save_intent(
        UserIntent(intent_id="legacy", statement="canonical echo check")
    )
    monkeypatch.setattr(search_module, "project_memory_store_paths", lambda: [("cognition", db)])
    response = runtime_api.bind_project_memory_record(runtime_api.ProjectMemoryBindRequest(
        store="cognition", record_type="intent", record_id="legacy",
        project_id="AndreVazao/DGM-MAT",
    ))
    assert response["project_id"] == "andrevazao/dgm-mat"



def test_intent_save_and_project_binding_roll_back_together_on_conflict(tmp_path):
    db = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(db)
    store.save_intent(UserIntent(intent_id="atomic-intent", statement="original project alpha"), project_id="Project/One")
    with pytest.raises(ValueError, match="immutable"):
        store.save_intent(UserIntent(intent_id="atomic-intent", statement="partial rewrite beta"), project_id="Project/Two")
    saved = store.get_intent("atomic-intent")
    assert saved["statement"] == "original project alpha"
    index = ProjectScopedMemorySearch(db, read_only=True)
    assert index.search(project_id="Project/One", query="original alpha")["count"] == 1
    assert index.search(project_id="Project/Two", query="partial rewrite")["count"] == 0


def test_proposal_save_and_project_binding_roll_back_together_on_conflict(tmp_path):
    db = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(db)
    proposal = AIProposal(proposal_id="atomic-proposal", statement="proposal original", source_conversation_id="meeting")
    store.save_proposal(proposal, project_id="Project/One")
    changed = AIProposal(proposal_id="atomic-proposal", statement="proposal changed", source_conversation_id="meeting")
    with pytest.raises(ValueError, match="immutable"):
        store.save_proposal(changed, project_id="Project/Two")
    saved = {item["proposal_id"]: item for item in store.list_proposals()}["atomic-proposal"]
    assert saved["statement"] == "proposal original"
    assert ProjectScopedMemorySearch(db, read_only=True).search(
        project_id="Project/One", query="proposal original"
    )["count"] == 1


def test_hub_decision_and_accepted_proposal_binding_are_one_transaction(tmp_path):
    db = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(db)
    proposal = AIProposal(proposal_id="hub-proposal", statement="hub proposal", source_conversation_id="meeting")
    store.save_proposal(proposal, project_id="Project/Other")
    decision = UserDecision(
        decision_id="hub-decision", statement="APPROVED: decision", status="confirmed",
        source_conversation_id="meeting", confirmed_by_user=True,
    )
    with pytest.raises(ValueError, match="immutable"):
        store.save_decision_with_proposals(
            decision, accepted_proposal_ids=["hub-proposal"], project_id="Project/One"
        )
    assert store.get_decision("hub-decision") is None
    saved_proposal = {item["proposal_id"]: item for item in store.list_proposals()}["hub-proposal"]
    assert saved_proposal["accepted"] is None
    assert saved_proposal["decision_id"] is None


def test_verified_fact_invalid_project_or_schema_fails_before_fact_write(tmp_path):
    db = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(db)
    with pytest.raises(ValueError, match="project_id"):
        store.save_verified_fact(_fact("invalid-scope"), project_id="../invalid")
    assert store.get_verified_fact("invalid-scope") is None

    broken = tmp_path / "broken.sqlite3"
    broken_store = ConversationKnowledgeStore(broken)
    with sqlite3.connect(broken) as connection:
        connection.execute("CREATE TABLE knowledge_project_bindings (wrong TEXT)")
    with pytest.raises(RuntimeError, match="incompatible"):
        broken_store.save_verified_fact(_fact("schema-failure"), project_id="Project/One")
    assert broken_store.get_verified_fact("schema-failure") is None


def test_verified_fact_and_project_binding_are_atomic_and_immutable(tmp_path):
    db = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(db)
    fact = _fact("atomic-fact", "verified atomic fact statement")
    store.save_verified_fact(fact, project_id="Project/One")
    with pytest.raises(ValueError, match="immutable"):
        store.save_verified_fact(fact, project_id="Project/Two")
    assert store.get_verified_fact("atomic-fact") is not None
    index = ProjectScopedMemorySearch(db, read_only=True)
    assert index.search(project_id="Project/One", query="verified atomic")["count"] == 1
    assert index.search(project_id="Project/Two", query="verified atomic")["count"] == 0



def test_multi_record_binding_preflight_rejects_all_conflicts_before_any_save(tmp_path):
    db = tmp_path / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(db)
    store.save_intent(UserIntent(intent_id="capture-intent", statement="original captured intent"), project_id="Project/One")
    store.save_proposal(AIProposal(
        proposal_id="capture-proposal", statement="original captured proposal", source_conversation_id="capture"
    ), project_id="Project/Two")
    index = ProjectScopedMemorySearch(db)
    with pytest.raises(ValueError, match="preflight rejected"):
        index.validate_bindings_available(
            [("intent", "capture-intent"), ("proposal", "capture-proposal")], "Project/One"
        )
    assert store.get_intent("capture-intent")["statement"] == "original captured intent"
    proposals = {item["proposal_id"]: item for item in store.list_proposals()}
    assert proposals["capture-proposal"]["statement"] == "original captured proposal"
    assert index.search(project_id="Project/One", query="original captured intent")["count"] == 1
    assert index.search(project_id="Project/One", query="original captured proposal")["count"] == 0



def test_runtime_search_combines_distinct_canonical_stores_without_cross_project_leakage(tmp_path, monkeypatch):
    from core.api import runtime_api

    cognition = tmp_path / "cognition.sqlite3"
    hub = tmp_path / "hub.sqlite3"
    cognition_store = ConversationKnowledgeStore(cognition)
    hub_store = ConversationKnowledgeStore(hub)
    cognition_store.save_intent(UserIntent(intent_id="runtime-intent", statement="runtime alpha evidence"))
    hub_store.save_proposal(AIProposal(
        proposal_id="hub-proposal", statement="hub beta proposal", source_conversation_id="meeting"
    ))
    ProjectScopedMemorySearch(cognition).bind_record("intent", "runtime-intent", "Project/One")
    ProjectScopedMemorySearch(hub).bind_record("proposal", "hub-proposal", "Project/One")
    monkeypatch.setattr(
        "core.conversation_intelligence.project_memory_search.project_memory_store_paths",
        lambda: [("cognition", cognition), ("dgm_hub", hub)],
    )
    result = runtime_api.search_project_memory(project_id="Project/One", q="alpha beta", limit=10)
    assert result["count"] == 2
    assert {(item["store"], item["record_type"]) for item in result["items"]} == {
        ("cognition", "intent"), ("dgm_hub", "proposal")
    }
    isolated = runtime_api.search_project_memory(project_id="Project/Two", q="alpha beta", limit=10)
    assert isolated["count"] == 0
