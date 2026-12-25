"""Deterministic, policy-bounded task delegation for the DGM-MAT office."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .models import AgentProfile, AgentStatus, Task, TaskStatus
from .registry import AgentRegistry
from .task_manager import OrganizationTaskManager
from .worker_runtime import WorkerRuntime


@dataclass(frozen=True, slots=True)
class DelegationDecision:
    task_id: str
    agent_id: str
    score: float
    matched_skills: tuple[str, ...]
    reason: str


class DelegationError(RuntimeError):
    """Raised when a task cannot be safely assigned to a registered worker."""

    def __init__(self, message: str, *, reason: str = "not_configured") -> None:
        super().__init__(message)
        self.reason = reason


class DelegationEngine:
    """Assign work only to handlers with explicit compatible capabilities and scopes."""

    def __init__(
        self,
        registry: AgentRegistry,
        tasks: OrganizationTaskManager,
        worker_runtime: WorkerRuntime,
        *,
        configuration: dict[str, Any] | None = None,
    ) -> None:
        if worker_runtime is None:
            raise ValueError("worker_runtime is required for execution-aware delegation")
        self.registry = registry
        self.tasks = tasks
        self.worker_runtime = worker_runtime
        self.configuration = dict(configuration or {})

    @staticmethod
    def _strings(value: object) -> set[str]:
        if not isinstance(value, (list, tuple, set)):
            return set()
        return {item.strip().casefold() for item in value if isinstance(item, str) and item.strip()}

    def _configured(self, agent: AgentProfile) -> bool:
        metadata = agent.metadata if isinstance(agent.metadata, dict) else {}
        if not metadata.get("configuration_requirement"):
            return True
        configured = set(self.configuration.get("registered_agents") or ())
        configured.update(self.configuration.get("already_registered_agents") or ())
        return (
            self.configuration.get("status") in {"REGISTERED", "ALREADY_REGISTERED"}
            and agent.agent_id in configured
        )

    def _reasons(self, agent: AgentProfile, task: Task) -> tuple[str, ...]:
        metadata = task.metadata if isinstance(task.metadata, dict) else {}
        required_skills = self._strings(metadata.get("required_skills"))
        required_permissions = self._strings(metadata.get("required_permissions"))
        reasons: list[str] = []
        has_handler = self.worker_runtime.has_handler(agent.agent_id)
        if not has_handler:
            reasons.append("no_registered_handler")
        if not self._configured(agent):
            reasons.append("not_configured")
        department = self.registry.get_department(agent.department_id)
        handler_skills = self._strings(self.worker_runtime.declared_capabilities(agent.agent_id))
        role_skills = self._strings(agent.skills) | self._strings(
            department.capabilities if department else []
        )
        if (
            not required_skills
            or not has_handler
            or not required_skills.issubset(handler_skills)
            or not required_skills.issubset(role_skills)
        ):
            reasons.append("capability_mismatch")
        effective_permissions = self._strings(agent.permissions)
        department_scopes = self._strings(department.allowed_scopes if department else [])
        if not required_permissions.issubset(effective_permissions & department_scopes):
            reasons.append("missing_permission")
        if agent.status is not AgentStatus.AVAILABLE:
            reasons.append("not_configured")
        return tuple(dict.fromkeys(reasons))

    def candidates(self, task: Task) -> list[tuple[AgentProfile, float, tuple[str, ...]]]:
        metadata = task.metadata or {}
        required_skills = self._strings(metadata.get("required_skills"))
        if not required_skills:
            return []
        preferred_department = metadata.get("preferred_department")
        if preferred_department is not None and not isinstance(preferred_department, str):
            raise DelegationError("preferred_department must be a string.", reason="capability_mismatch")

        result = []
        for agent in self.registry.list_agents(status=AgentStatus.AVAILABLE):
            if self._reasons(agent, task):
                continue
            department = self.registry.get_department(agent.department_id)
            if department is None or not department.active:
                continue
            if task.owner_department and agent.department_id != task.owner_department:
                continue
            if preferred_department and agent.department_id != preferred_department:
                continue
            matched = required_skills.intersection(
                self._strings(agent.skills) | self._strings(department.capabilities)
            )
            metrics = [value for value in agent.performance.values() if isinstance(value, (int, float))]
            reliability = sum(metrics) / len(metrics) if metrics else 0.5
            result.append((agent, len(matched) * 10.0 + reliability, tuple(sorted(matched))))
        result.sort(key=lambda item: (-item[1], item[0].agent_id))
        return result

    def _diagnostic_summary(self, task: Task) -> tuple[str, str]:
        metadata = task.metadata if isinstance(task.metadata, dict) else {}
        if not self._strings(metadata.get("required_skills")):
            return "capability_mismatch", "required_skills is empty; delegation never falls back to a generic agent"
        diagnostics = []
        registered_reasons: set[str] = set()
        registered_reason_sets: list[set[str]] = []
        all_reasons: set[str] = set()
        registered_count = 0
        for agent in self.registry.list_agents():
            reasons = self._reasons(agent, task)
            if reasons:
                diagnostics.append(f"{agent.agent_id}={','.join(reasons)}")
                all_reasons.update(reasons)
                if self.worker_runtime.has_handler(agent.agent_id):
                    registered_count += 1
                    registered_reasons.update(reasons)
                    registered_reason_sets.append(set(reasons))
        if registered_count:
            # Prefer the exact sole blocker of an otherwise compatible handler
            # over unrelated mismatches from other registered handlers.
            sole_blockers = [next(iter(item)) for item in registered_reason_sets if len(item) == 1]
            if sole_blockers:
                priority = ("missing_permission", "not_configured", "capability_mismatch", "no_registered_handler")
                reason = next(item for item in priority if item in sole_blockers)
            else:
                priority = ("capability_mismatch", "missing_permission", "not_configured", "no_registered_handler")
                reason = next((item for item in priority if item in registered_reasons), "not_configured")
        else:
            reason = "no_registered_handler" if "no_registered_handler" in all_reasons else "not_configured"
        if not diagnostics:
            diagnostics = ["no_registered_agent"]
        return reason, "; ".join(diagnostics)

    def delegate(self, task_id: str) -> DelegationDecision:
        task = self.tasks.get(task_id)
        if task is None:
            raise DelegationError(f"Unknown task: {task_id}", reason="not_configured")
        if task.status not in {TaskStatus.CREATED, TaskStatus.QUEUED}:
            raise DelegationError(
                f"Task {task_id} is not assignable from {task.status.value}.",
                reason="not_configured",
            )
        if not self.tasks.dependencies_satisfied(task_id):
            raise DelegationError(
                f"Task {task_id} has unsatisfied dependencies.",
                reason="not_configured",
            )
        candidates = self.candidates(task)
        if not candidates:
            reason, detail = self._diagnostic_summary(task)
            legacy = (
                "required capabilities mismatch" if reason == "capability_mismatch"
                else "missing required permission" if reason == "missing_permission"
                else "host configuration missing" if reason == "not_configured"
                else "registered handler unavailable"
            )
            raise DelegationError(
                f"No available agent with a registered handler: reason={reason}; {legacy}; {detail}",
                reason=reason,
            )
        agent, score, matched = candidates[0]
        self.tasks.assign(task_id, agent.agent_id)
        return DelegationDecision(
            task_id=task_id,
            agent_id=agent.agent_id,
            score=score,
            matched_skills=matched,
            reason="Registered handler, task capabilities, configuration and permissions verified.",
        )
