from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.api import runtime_api
from core.api.security_policy import SecurityScope, classify_request_path
from core.organization.message_bus import InternalMessageBus
from core.organization.office import bootstrap_full_office
from core.organization.registry import AgentRegistry
from core.organization.task_manager import OrganizationTaskManager
from core.organization.worker_runtime import WorkerRuntime


def test_roster_api_is_read_only_and_returns_coherent_state_counts(monkeypatch):
    registry = bootstrap_full_office(AgentRegistry())
    runtime = WorkerRuntime(InternalMessageBus())
    tasks = OrganizationTaskManager()

    class Engine:
        organization_registry = registry
        worker_runtime = runtime
        organization_tasks = tasks
        readonly_worker_registration = {"status": "DISABLED", "registered_agents": []}

    monkeypatch.setattr(runtime_api, "mission_engine", Engine())
    before_registry = registry.snapshot()
    before_tasks = tasks.list_tasks()
    app = FastAPI()
    app.include_router(runtime_api.router)
    response = TestClient(app).get("/runtime/office/roster")

    assert response.status_code == 200
    body = response.json()
    assert body["read_only"] is True
    assert body["counts"]["total"] == len(body["agents"])
    assert sum(body["counts"][state] for state in (
        "ROLE_DEFINED_ONLY", "CONFIGURED", "READY", "TASK_VALIDATED"
    )) == body["counts"]["total"]
    assert body["counts"]["reason_counts"]["no_registered_handler"] > 0
    assert registry.snapshot() == before_registry
    assert tasks.list_tasks() == before_tasks


def test_roster_route_requires_local_client_scope_in_security_inventory():
    route = classify_request_path("/runtime/office/roster", "GET")
    assert route is not None
    assert route.scope is SecurityScope.LOCAL_CLIENT


def test_roster_reason_counts_are_per_agent(monkeypatch):
    registry = bootstrap_full_office(AgentRegistry())
    runtime = WorkerRuntime(InternalMessageBus())
    tasks = OrganizationTaskManager()

    class Engine:
        organization_registry = registry
        worker_runtime = runtime
        organization_tasks = tasks
        readonly_worker_registration = {"status": "DISABLED", "registered_agents": []}

    monkeypatch.setattr(runtime_api, "mission_engine", Engine())
    roster = runtime_api.get_office_roster()
    assert roster["counts"]["total"] == len(roster["agents"])
    for reason, count in roster["counts"]["reason_counts"].items():
        assert count == sum(reason in item["reasons"] for item in roster["agents"])
