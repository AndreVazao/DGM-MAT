# Agent readiness truth — derived roster and fail-closed delegation

This slice does not activate workers, change permissions, or close issue #248.

## Readiness states
- ROLE_DEFINED_ONLY: the role exists in the office catalog but no handler is registered.
- CONFIGURED: a handler exists, but one or more compatibility, permission, or required host-configuration checks are not satisfied.
- READY: handler, capability contract, effective permission grant and any required host allowlist are present. This is eligibility evidence, not proof of a completed task.
- TASK_VALIDATED: READY prerequisites plus a completed task with a durable task-store receipt, message ID and result digest.

The roster always reports no_task_evidence until durable task proof exists. Task proof is not inferred from handler registration, agent status, mission text, or an in-memory result.

## Exact reasons
The read-only roster emits only these reason codes: no_registered_handler, capability_mismatch, missing_permission, not_configured, no_task_evidence. Counts are per agent and state counts sum to the roster total. The response exposes bounded metadata, capability names, blocker counts, task ID/message ID/result digest and status; no task body or result payload.

## Delegation
Delegation requires non-empty required_skills. Every required skill must be present in both the agent/department role contract and the registered handler capability declaration. Required permissions must be granted to the agent and included in the department's allowed scopes. Host-allowlist-dependent agents require a positive registration record. If no candidate qualifies, delegation raises a reason-bearing DelegationError and does not assign a task. The QA-intake handler registered under agent:bug-hunter cannot receive bug-hunt work because qa-intake is not a compatible reproduction/fault-isolation capability.

## Read-only API
GET /runtime/office/roster is classified LOCAL_CLIENT. It derives its response from in-memory registry/handler snapshots and the durable task manager's read-only list. It does not register handlers, change statuses, grant permissions, create tasks, or dispatch work.
