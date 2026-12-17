from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.api import runtime_api
from core.api.auth_middleware import LocalSessionAuthMiddleware
from core.api.local_auth_api import extension_session_manager, session_manager
from core.conversation_intelligence.knowledge_store import ConversationKnowledgeStore
from core.conversation_intelligence.models import UserIntent
from core.conversation_intelligence.project_memory_search import ProjectScopedMemorySearch


def test_project_memory_http_auth_and_operator_binding_are_enforced(monkeypatch, tmp_path):
    database = tmp_path / "knowledge.sqlite3"
    knowledge = ConversationKnowledgeStore(database)
    knowledge.save_intent(UserIntent(intent_id="http-intent", statement="HTTP authenticated project memory"))
    monkeypatch.setattr(
        "core.conversation_intelligence.project_memory_search.project_memory_store_paths",
        lambda: [("cognition", database)],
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

    assert client.get(
        "/runtime/memory/search", params={"project_id": "Project/One", "q": "HTTP"}
    ).status_code == 401

    local_token, _ = session_manager.create_session(
        subject="memory-reader", scopes={"local-client"}
    )
    local_headers = {"Authorization": "Bearer " + local_token}
    readable = client.get(
        "/runtime/memory/search",
        params={"project_id": "Project/One", "q": "HTTP"},
        headers=local_headers,
    )
    assert readable.status_code == 200
    assert readable.json()["count"] == 0

    denied_bind = client.post(
        "/runtime/memory/bind",
        headers=local_headers,
        json={
            "store": "cognition",
            "record_type": "intent",
            "record_id": "http-intent",
            "project_id": "Project/One",
        },
    )
    assert denied_bind.status_code == 403

    extension_token, _ = extension_session_manager.create_session(
        subject="paired-extension", scopes={"browser-capture"}
    )
    extension_denied = client.post(
        "/runtime/memory/bind",
        headers={"Authorization": "Bearer " + extension_token},
        json={
            "store": "cognition",
            "record_type": "intent",
            "record_id": "http-intent",
            "project_id": "Project/One",
        },
    )
    assert extension_denied.status_code == 403

    operator_token, _ = session_manager.create_session(
        subject="memory-operator", scopes={"local-client", "operator"}
    )
    operator_headers = {"Authorization": "Bearer " + operator_token}
    from core.api.security_policy import SecurityScope, classify_request_path
    assert classify_request_path("/runtime/memory/bind", "POST").scope is SecurityScope.OPERATOR
    bound = client.post(
        "/runtime/memory/bind",
        headers=operator_headers,
        json={
            "store": "cognition",
            "record_type": "intent",
            "record_id": "http-intent",
            "project_id": "Project/One",
        },
    )
    assert bound.status_code == 201, bound.text
    assert bound.json()["project_id"] == "project/one"

    found = client.get(
        "/runtime/memory/search",
        params={"project_id": "Project/One", "q": "HTTP authenticated"},
        headers=operator_headers,
    )
    assert found.status_code == 200, found.text
    assert found.json()["count"] == 1
    assert ProjectScopedMemorySearch(database, read_only=True).search(
        project_id="Project/Two", query="HTTP authenticated"
    )["count"] == 0


def test_unified_project_memory_search_requires_authenticated_local_client(monkeypatch, tmp_path):
    app = FastAPI()
    app.include_router(runtime_api.router)
    app.add_middleware(
        LocalSessionAuthMiddleware,
        routes=app.router.routes,
        session_manager=session_manager,
        additional_session_managers=(extension_session_manager,),
    )
    client = TestClient(app)
    assert client.get(
        "/runtime/memory/unified-search",
        params={"project_id": "Project/One", "q": "scope"},
    ).status_code == 401

    extension_token, _ = extension_session_manager.create_session(
        subject="paired-extension", scopes={"browser-capture"}
    )
    denied = client.get(
        "/runtime/memory/unified-search",
        params={"project_id": "Project/One", "q": "scope"},
        headers={"Authorization": "Bearer " + extension_token},
    )
    assert denied.status_code == 403

    local_token, _ = session_manager.create_session(
        subject="memory-reader", scopes={"local-client"}
    )
    from core.api.security_policy import SecurityScope, classify_request_path
    assert classify_request_path("/runtime/memory/unified-search", "GET").scope is SecurityScope.LOCAL_CLIENT
    response = client.get(
        "/runtime/memory/unified-search",
        params={"project_id": "Project/One", "q": "scope"},
        headers={"Authorization": "Bearer " + local_token},
    )
    assert response.status_code == 200, response.text
    assert response.json()["read_only"] is True
