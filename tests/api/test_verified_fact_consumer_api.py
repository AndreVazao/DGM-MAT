from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.api import runtime_api
from core.conversation_intelligence.knowledge_store import ConversationKnowledgeStore
from core.conversation_intelligence.models import VerifiedFact


def test_verified_fact_query_is_readonly_bounded_and_scope_filtered(tmp_path, monkeypatch):
    cognition = tmp_path / "cognition"
    database = cognition / "conversation_intelligence" / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(database)
    now = datetime.now(timezone.utc).isoformat()
    for fact_id in ("fact-runtime-1", "fact-runtime-2"):
        mission = "mission_1234abcd" if fact_id.endswith("1") else "mission_9999aaaa"
        store.save_verified_fact(VerifiedFact(
            fact_id=fact_id, subject=f"mission:{mission}",
            statement="Completed read-only mission checkpoint.", scope="runtime",
            source_type="runtime_probe", source_ref=f"mission:{mission}",
            observed_at=now, verified_at=now, verified_by="test-adapter",
            evidence=[f"mission:{mission}#probe:checkpoint-sha256:test"],
        ))
    monkeypatch.setattr(runtime_api.storage_manager, "get_path", lambda name: cognition)
    app = FastAPI()
    app.include_router(runtime_api.router)
    response = TestClient(app).get("/runtime/verified-facts?scope=runtime&subject=1234abcd")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["items"][0]["fact_id"] == "fact-runtime-1"
    assert payload["source"] == "verified_reality_ledger"


def test_verified_fact_query_does_not_create_empty_store(tmp_path, monkeypatch):
    cognition = tmp_path / "missing-cognition"
    monkeypatch.setattr(runtime_api.storage_manager, "get_path", lambda name: cognition)
    app = FastAPI()
    app.include_router(runtime_api.router)
    response = TestClient(app).get("/runtime/verified-facts")
    assert response.status_code == 200
    assert response.json()["items"] == []
    assert not cognition.exists()


def test_verified_fact_subject_filter_applies_before_limit(tmp_path, monkeypatch):
    cognition = tmp_path / "cognition"
    database = cognition / "conversation_intelligence" / "knowledge.sqlite3"
    store = ConversationKnowledgeStore(database)
    now = datetime.now(timezone.utc)
    for fact_id, mission, observed in (
        ("fact-older-match", "mission_1234abcd", now - timedelta(days=1)),
        ("fact-newer-other", "mission_9999aaaa", now),
    ):
        stamp = observed.isoformat()
        store.save_verified_fact(VerifiedFact(
            fact_id=fact_id, subject=f"mission:{mission}",
            statement="Completed read-only mission checkpoint.", scope="runtime",
            source_type="runtime_probe", source_ref=f"mission:{mission}",
            observed_at=stamp, verified_at=stamp, verified_by="test-adapter",
            evidence=[f"mission:{mission}#probe:checkpoint-sha256:test"],
        ))
    monkeypatch.setattr(runtime_api.storage_manager, "get_path", lambda name: cognition)
    app = FastAPI()
    app.include_router(runtime_api.router)
    response = TestClient(app).get(
        "/runtime/verified-facts?scope=runtime&subject=1234ABCD&limit=1"
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["items"][0]["fact_id"] == "fact-older-match"
