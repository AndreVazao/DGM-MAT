from __future__ import annotations

import json

from core.organization.configured_readonly_workers import (
    REPOSITORIES_ENV, WORKSPACE_ROOT_ENV, register_configured_readonly_workers,
)
from core.organization.delegation import DelegationEngine, DelegationError
from core.organization.message_bus import InternalMessageBus
from core.organization.models import Task
from core.organization.office import bootstrap_full_office, OFFICE_AGENTS
from core.organization.readiness import build_office_readiness_snapshot, evaluate_agent_readiness
from core.organization.registry import AgentRegistry
from core.organization.task_manager import OrganizationTaskManager
from core.organization.worker_runtime import WorkerRuntime


def _configuration(root):
    return {WORKSPACE_ROOT_ENV: str(root), REPOSITORIES_ENV: json.dumps({"demo": "demo"})}


def _snapshot(registry, runtime, tasks, registration):
    return build_office_readiness_snapshot(
        declared_agents=OFFICE_AGENTS, registry=registry, worker_runtime=runtime,
        task_manager=tasks, configuration=registration,
    )


def test_readonly_roster_without_allowlist_never_marks_repository_agents_ready(tmp_path):
    registry = bootstrap_full_office(AgentRegistry())
    runtime = WorkerRuntime(InternalMessageBus())
    tasks = OrganizationTaskManager()
    registration = register_configured_readonly_workers(runtime, environ={}, registry=registry)
    before = registry.snapshot()
    roster = _snapshot(registry, runtime, tasks, registration)
    by_id = {item["agent_id"]: item for item in roster["agents"]}
    for agent_id in (
        "agent:repository-cartographer", "agent:python-source-analyst",
        "agent:python-test-inventory",
    ):
        assert by_id[agent_id]["state"] == "ROLE_DEFINED_ONLY"
        assert {"no_registered_handler", "not_configured", "no_task_evidence"}.issubset(by_id[agent_id]["reasons"])
    assert roster["read_only"] is True
    assert registry.snapshot() == before  # roster serialization itself is read-only


def test_readonly_roster_with_allowlist_reports_only_qualified_handlers_ready(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "demo").mkdir(parents=True)
    registry = bootstrap_full_office(AgentRegistry())
    runtime = WorkerRuntime(InternalMessageBus())
    tasks = OrganizationTaskManager()
    registration = register_configured_readonly_workers(
        runtime, environ=_configuration(workspace), registry=registry,
    )
    roster = _snapshot(registry, runtime, tasks, registration)
    by_id = {item["agent_id"]: item for item in roster["agents"]}
    for agent_id in (
        "agent:repository-cartographer", "agent:python-source-analyst",
        "agent:python-test-inventory",
    ):
        assert by_id[agent_id]["state"] == "READY"
        assert by_id[agent_id]["reasons"] == ["no_task_evidence"]
        assert by_id[agent_id]["delegable_now"] is True
    assert sum(roster["counts"][state] for state in (
        "ROLE_DEFINED_ONLY", "CONFIGURED", "READY", "TASK_VALIDATED"
    )) == roster["counts"]["total"]


def test_handler_capability_mismatch_and_bug_hunter_fallback_are_closed():
    registry = bootstrap_full_office(AgentRegistry())
    runtime = WorkerRuntime(InternalMessageBus())
    runtime.register_handler("agent:bug-hunter", lambda message: {}, capabilities=("qa-intake",))
    tasks = OrganizationTaskManager()
    bug_hunter = registry.get_agent("agent:bug-hunter")
    declared = next(item for item in OFFICE_AGENTS if item.agent_id == "agent:bug-hunter")
    evaluated = evaluate_agent_readiness(
        agent=bug_hunter, declared_profile=declared,
        department=registry.get_department(bug_hunter.department_id),
        worker_runtime=runtime, task_manager=tasks,
    )
    assert evaluated["state"] == "CONFIGURED"
    assert "capability_mismatch" in evaluated["reasons"]
    task = Task(
        "task:bug-hunter-fallback", "Independent bug hunt", "mission:test", "Review",
        metadata={"required_skills": ["reproduction", "fault-isolation"], "required_permissions": ["repo:read"]},
    )
    tasks.create(task)
    try:
        DelegationEngine(registry, tasks, runtime).delegate(task.task_id)
    except DelegationError as exc:
        assert exc.reason in {"no_registered_handler", "capability_mismatch"}
        assert "agent:bug-hunter=capability_mismatch" in str(exc)
    else:
        raise AssertionError("Bug hunter QA-intake handler must not receive incompatible bug-hunt work.")
    assert tasks.get(task.task_id).assigned_agent is None


def test_delegation_fails_closed_when_required_skills_are_missing():
    registry = bootstrap_full_office(AgentRegistry())
    tasks = OrganizationTaskManager()
    runtime = WorkerRuntime(InternalMessageBus())
    task = Task("task:no-skills", "Generic", "mission:test", "No explicit skill contract")
    tasks.create(task)
    try:
        DelegationEngine(registry, tasks, runtime).delegate(task.task_id)
    except DelegationError as exc:
        assert exc.reason == "capability_mismatch"
        assert "required_skills is empty" in str(exc)
    else:
        raise AssertionError("Delegation without required_skills must fail closed.")


def test_missing_permission_blocks_otherwise_compatible_handler():
    registry = bootstrap_full_office(AgentRegistry())
    runtime = WorkerRuntime(InternalMessageBus())
    runtime.register_handler(
        "agent:repository-cartographer", lambda message: {},
        capabilities=("file-inventory", "project-tree"),
    )
    registration = {"status": "REGISTERED", "registered_agents": ["agent:repository-cartographer"]}
    tasks = OrganizationTaskManager()
    task = Task(
        "task:missing-permission", "Inventory", "mission:test", "Need report",
        metadata={"required_skills": ["file-inventory"], "required_permissions": ["repo:write:production"]},
    )
    tasks.create(task)
    try:
        DelegationEngine(registry, tasks, runtime, configuration=registration).delegate(task.task_id)
    except DelegationError as exc:
        assert exc.reason == "missing_permission"
    else:
        raise AssertionError("A task must not be delegated without its exact permission.")



def test_task_validated_requires_durable_completed_receipt(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "demo").mkdir(parents=True)
    registry = bootstrap_full_office(AgentRegistry())
    bus = InternalMessageBus(tmp_path / "tasks.sqlite3")
    runtime = WorkerRuntime(bus)
    tasks = OrganizationTaskManager(bus)
    registration = register_configured_readonly_workers(
        runtime, environ=_configuration(workspace), registry=registry,
    )
    task = Task(
        "task:durable-validation", "Inventory", "mission:test", "Durable proof",
        metadata={"required_skills": ["file-inventory"]},
    )
    tasks.create(task)
    tasks.assign(task.task_id, "agent:repository-cartographer")
    tasks.complete_with_result(
        task.task_id, result={"status": "COMPLETED_READ_ONLY"},
        message_id="msg:durable-validation",
    )
    roster = _snapshot(registry, runtime, tasks, registration)
    cartographer = next(
        item for item in roster["agents"]
        if item["agent_id"] == "agent:repository-cartographer"
    )
    assert cartographer["state"] == "TASK_VALIDATED"
    assert cartographer["task_evidence"]["task_id"] == task.task_id
    assert cartographer["task_evidence"]["message_id"] == "msg:durable-validation"
    assert len(cartographer["task_evidence"]["result_sha256"]) == 64
    bus.close()


def test_task_evidence_with_mismatched_stored_sha256_is_not_validated(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "demo").mkdir(parents=True)
    registry = bootstrap_full_office(AgentRegistry())
    bus = InternalMessageBus(tmp_path / "tasks.sqlite3")
    runtime = WorkerRuntime(bus)
    tasks = OrganizationTaskManager(bus)
    registration = register_configured_readonly_workers(
        runtime, environ=_configuration(workspace), registry=registry,
    )
    from core.organization.models import TaskStatus

    tasks.create(Task(
        "task:forged-hash", "Inventory", "mission:test", "Forged proof",
        status=TaskStatus.COMPLETED,
        assigned_agent="agent:repository-cartographer",
        metadata={"worker_execution": {
            "message_id": "msg:forged-hash",
            "durable_receipt": True,
            "result": {"status": "COMPLETED_READ_ONLY"},
            "result_sha256": "0" * 64,
        }},
    ))
    roster = _snapshot(registry, runtime, tasks, registration)
    cartographer = next(
        item for item in roster["agents"]
        if item["agent_id"] == "agent:repository-cartographer"
    )
    assert cartographer["state"] == "READY"
    assert cartographer["task_evidence"] is None
    assert "no_task_evidence" in cartographer["reasons"]
    bus.close()
