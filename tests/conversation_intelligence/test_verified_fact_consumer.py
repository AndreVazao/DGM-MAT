import json
from datetime import datetime, timezone

from core.conversation_intelligence.knowledge_store import ConversationKnowledgeStore
from core.conversation_intelligence.verified_fact_consumer import record_completed_readonly_mission
from core.conversation_intelligence.project_memory_search import ProjectScopedMemorySearch


def _checkpoint(path, *, status="COMPLETED", handler="architecture_summary", **result_updates):
    result = {"handler": handler, "read_only": True, "external_calls": 0, "output": "summary"}
    result.update(result_updates)
    payload = {
        "mission_id": "mission_1234abcd",
        "goal": "summarize architecture" if handler == "architecture_summary" else "inventory python tests in repository DGM-MAT",
        "status": status,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "metadata": {"action_id": 41, "result": result},
    }
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    return payload


def test_completed_readonly_mission_records_one_idempotent_fact(tmp_path):
    checkpoint = tmp_path / "mission_1234abcd.json"
    knowledge = tmp_path / "knowledge.sqlite3"
    _checkpoint(checkpoint)
    assert record_completed_readonly_mission(checkpoint, knowledge_database=knowledge) is True
    assert record_completed_readonly_mission(checkpoint, knowledge_database=knowledge) is False
    facts = ConversationKnowledgeStore(knowledge).list_verified_facts(scope="runtime")
    assert len(facts) == 1
    assert facts[0]["subject"] == "mission:mission_1234abcd"
    assert facts[0]["source_ref"] == "mission:mission_1234abcd"
    assert any("#probe:receipt-sha256:" in item for item in facts[0]["evidence"])
    assert facts[0]["verified_by"] == "dgm-mat.runtime.mission-engine"
    payload = json.loads(checkpoint.read_text(encoding="utf-8"))
    payload["metadata"]["result"]["output"] = "untrusted conversation or model text"
    checkpoint.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    assert record_completed_readonly_mission(checkpoint, knowledge_database=knowledge) is False


def test_organization_trio_requires_its_durable_readonly_receipt(tmp_path):
    checkpoint = tmp_path / "mission_1234abcd.json"
    knowledge = tmp_path / "knowledge.sqlite3"
    _checkpoint(
        checkpoint, handler="organization_python_test_inventory",
        durable_receipt=True, message_id="msg:durable-worker-receipt",
        task_id="task:python-test-inventory", repository_id="DGM-MAT",
        read_only=True, code_mutation=False,
    )
    assert record_completed_readonly_mission(checkpoint, knowledge_database=knowledge) is True
    facts = ConversationKnowledgeStore(knowledge).list_verified_facts(scope="runtime")
    assert len(facts) == 1
    assert "worker-receipt:msg:durable-worker-receipt" in facts[0]["evidence"]


def test_laundered_or_unlinked_evidence_is_rejected(tmp_path):
    checkpoint = tmp_path / "mission_1234abcd.json"
    knowledge = tmp_path / "knowledge.sqlite3"
    _checkpoint(checkpoint, handler="assistant_response", read_only=True)
    assert record_completed_readonly_mission(checkpoint, knowledge_database=knowledge) is False
    _checkpoint(checkpoint, handler="architecture_summary", read_only=False)
    assert record_completed_readonly_mission(checkpoint, knowledge_database=knowledge) is False
    _checkpoint(
        checkpoint, handler="organization_repository_inventory",
        durable_receipt=False, message_id="", task_id="task:missing-receipt",
        repository_id="DGM-MAT", read_only=True, code_mutation=False,
    )
    assert record_completed_readonly_mission(checkpoint, knowledge_database=knowledge) is False
    assert ConversationKnowledgeStore(knowledge).list_verified_facts() == []


def test_mission_without_executor_or_terminal_success_records_nothing(tmp_path):
    checkpoint = tmp_path / "mission_1234abcd.json"
    knowledge = tmp_path / "knowledge.sqlite3"
    _checkpoint(checkpoint, status="WAITING_FOR_CAPABILITY")
    assert record_completed_readonly_mission(checkpoint, knowledge_database=knowledge) is False
    _checkpoint(checkpoint, status="FAILED")
    assert record_completed_readonly_mission(checkpoint, knowledge_database=knowledge) is False
    assert ConversationKnowledgeStore(knowledge).list_verified_facts() == []


def test_consumer_rejects_missing_durable_checkpoint_and_action_link(tmp_path):
    checkpoint = tmp_path / "mission_1234abcd.json"
    knowledge = tmp_path / "knowledge.sqlite3"
    _checkpoint(checkpoint)
    payload = json.loads(checkpoint.read_text(encoding="utf-8"))
    payload["metadata"].pop("action_id")
    checkpoint.write_text(json.dumps(payload), encoding="utf-8")
    assert record_completed_readonly_mission(checkpoint, knowledge_database=knowledge) is False
    assert ConversationKnowledgeStore(knowledge).list_verified_facts() == []


def test_production_mission_consumer_binds_fact_to_explicit_project(tmp_path):
    checkpoint = tmp_path / "mission_1234abcd.json"
    knowledge = tmp_path / "knowledge.sqlite3"
    payload = _checkpoint(checkpoint)
    payload["metadata"]["project_id"] = "AndreVazao/DGM-MAT"
    checkpoint.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    assert record_completed_readonly_mission(checkpoint, knowledge_database=knowledge) is True
    result = ProjectScopedMemorySearch(knowledge, read_only=True).search(
        project_id="andrevazao/dgm-mat", query="architecture_summary"
    )
    assert result["count"] == 1
    assert result["items"][0]["record_type"] == "verified_fact"
    assert result["items"][0]["provenance"]["kind"] == "verified_fact"
    assert ProjectScopedMemorySearch(knowledge, read_only=True).search(
        project_id="Other/Project", query="architecture_summary"
    )["count"] == 0
