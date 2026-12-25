"""Evidence-derived agent readiness; this module is observational and fail-closed."""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from typing import Any, Iterable

from .models import AgentProfile, AgentStatus, TaskStatus
from .registry import AgentRegistry
from .worker_runtime import WorkerRuntime

READINESS_STATES = ("ROLE_DEFINED_ONLY", "CONFIGURED", "READY", "TASK_VALIDATED")
READINESS_REASONS = (
    "no_registered_handler", "capability_mismatch", "missing_permission",
    "not_configured", "no_task_evidence",
)


def _normalized(values: Iterable[str] | None) -> set[str]:
    if values is None:
        return set()
    return {value.strip().casefold() for value in values if isinstance(value, str) and value.strip()}


def _configuration_satisfied(agent: AgentProfile, configuration: dict[str, Any]) -> bool:
    metadata = agent.metadata if isinstance(agent.metadata, dict) else {}
    if not metadata.get("configuration_requirement"):
        return True
    configured = set(configuration.get("registered_agents") or ())
    configured.update(configuration.get("already_registered_agents") or ())
    return configuration.get("status") in {"REGISTERED", "ALREADY_REGISTERED"} and agent.agent_id in configured


def _durable_task_evidence(agent_id: str, task_manager: Any) -> dict[str, str] | None:
    if getattr(task_manager, "durable_persistence_enabled", False) is not True:
        return None
    list_tasks = getattr(task_manager, "list_tasks", None)
    if not callable(list_tasks):
        return None
    for task in list_tasks():
        if task.assigned_agent != agent_id or task.status is not TaskStatus.COMPLETED:
            continue
        execution = task.metadata.get("worker_execution", {}) if isinstance(task.metadata, dict) else {}
        if (
            not isinstance(execution, dict)
            or execution.get("durable_receipt") is not True
            or not isinstance(execution.get("message_id"), str)
            or not execution.get("message_id").strip()
            or not isinstance(execution.get("result"), dict)
        ):
            continue
        try:
            canonical = json.dumps(
                execution["result"], ensure_ascii=False, sort_keys=True,
                separators=(",", ":"), allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError):
            continue
        result_sha256 = hashlib.sha256(canonical).hexdigest()
        stored_sha256 = execution.get("result_sha256")
        if stored_sha256 is not None and stored_sha256 != result_sha256:
            continue
        return {
            "task_id": task.task_id,
            "message_id": execution["message_id"],
            "result_sha256": result_sha256,
        }
    return None


def evaluate_agent_readiness(
    *, agent: AgentProfile, declared_profile: AgentProfile, department: Any,
    worker_runtime: WorkerRuntime, task_manager: Any,
    configuration: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate one profile without changing status, permissions, handlers or tasks."""
    configuration = configuration or {}
    reasons: list[str] = []
    has_handler = worker_runtime.has_handler(agent.agent_id)
    capabilities = worker_runtime.declared_capabilities(agent.agent_id)
    if not has_handler:
        reasons.append("no_registered_handler")
    configured = _configuration_satisfied(agent, configuration)
    if not configured:
        reasons.append("not_configured")
    if has_handler:
        declared_capabilities = _normalized(agent.skills) | _normalized(
            department.capabilities if department is not None else []
        )
        if not _normalized(capabilities) or not _normalized(capabilities).issubset(declared_capabilities):
            reasons.append("capability_mismatch")

    required_permissions = _normalized(declared_profile.permissions)
    granted_permissions = _normalized(agent.permissions)
    department_permissions = _normalized(department.allowed_scopes if department is not None else [])
    missing_permissions = required_permissions - (granted_permissions & department_permissions)
    if missing_permissions:
        reasons.append("missing_permission")
    if agent.status is not AgentStatus.AVAILABLE:
        reasons.append("not_configured")

    task_evidence = _durable_task_evidence(agent.agent_id, task_manager)
    if task_evidence is None:
        reasons.append("no_task_evidence")

    blockers = set(reasons) - {"no_task_evidence"}
    if not has_handler:
        state = "ROLE_DEFINED_ONLY"
    elif blockers:
        state = "CONFIGURED"
    elif task_evidence is not None:
        state = "TASK_VALIDATED"
    else:
        state = "READY"

    return {
        "state": state,
        "reasons": list(dict.fromkeys(reasons)),
        "registered_handler": has_handler,
        "handler_capabilities": list(capabilities),
        "configuration_requirement": (
            agent.metadata.get("configuration_requirement") if isinstance(agent.metadata, dict) else None
        ),
        "configuration_satisfied": configured,
        "missing_permission_count": len(missing_permissions),
        "task_evidence": task_evidence,
        "delegable_now": state in {"READY", "TASK_VALIDATED"} and agent.status is AgentStatus.AVAILABLE,
        "agent_status": agent.status.value,
    }


def build_office_readiness_snapshot(
    *, declared_agents: Iterable[AgentProfile], registry: AgentRegistry,
    worker_runtime: WorkerRuntime, task_manager: Any,
    configuration: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a stable roster and counts from live in-process evidence only."""
    from .office import OFFICE_DEPARTMENTS

    configuration = configuration or {}
    agents = []
    for declared in declared_agents:
        agent = registry.get_agent(declared.agent_id) or declared
        department = registry.get_department(agent.department_id)
        evaluated = evaluate_agent_readiness(
            agent=agent, declared_profile=declared, department=department,
            worker_runtime=worker_runtime, task_manager=task_manager,
            configuration=configuration,
        )
        metadata = declared.metadata if isinstance(declared.metadata, dict) else {}
        agents.append({
            "agent_id": agent.agent_id, "name": agent.name,
            "department_id": agent.department_id, "role": agent.role,
            "skills": list(agent.skills), "responsibilities": list(agent.responsibilities),
            "supervisor_id": agent.supervisor_id, "memory_scope": agent.memory_scope,
            "declared_execution_maturity": str(metadata.get("execution_maturity") or "ROLE_DEFINED_ONLY"),
            "activation_blocker": str(metadata.get("activation_blocker") or ""),
            "activity_state": "unknown",
            **evaluated, "execution_maturity": evaluated["state"],
        })
    state_counts = Counter(item["state"] for item in agents)
    reason_counts = Counter(reason for item in agents for reason in item["reasons"])
    total = len(agents)
    return {
        "source": "core.organization.office",
        "role_state": "declared_catalog",
        "readiness_model": "derived_runtime_readiness",
        "evidence_sources": ["agent_registry", "worker_runtime", "durable_task_store"],
        "activity_policy": "Read-only snapshot; no agent is activated, configured, granted permission or dispatched.",
        "states": list(READINESS_STATES), "reasons": list(READINESS_REASONS),
        "counts": {
            "total": total,
            **{state: state_counts[state] for state in READINESS_STATES},
            "delegable_now": sum(item["delegable_now"] for item in agents),
            "blocked": sum(item["state"] in {"ROLE_DEFINED_ONLY", "CONFIGURED"} for item in agents),
            "reason_counts": {reason: reason_counts[reason] for reason in READINESS_REASONS},
        },
        "departments": [{
            "department_id": item.department_id, "name": item.name, "mission": item.mission,
            "capabilities": list(item.capabilities), "role_state": "defined",
            "activity_state": "unknown",
            "activity_reason": "No department-specific activity feed is registered.",
        } for item in OFFICE_DEPARTMENTS],
        "agents": agents, "read_only": True,
    }
