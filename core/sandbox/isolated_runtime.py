"""Fail-closed adapter over the bounded Git worktree validation runtime."""
from __future__ import annotations

from dataclasses import asdict
from typing import Any, Sequence

from core.execution_fabric.worktree_runtime import WorktreeRuntime


class IsolatedRuntime:
    """Compatibility adapter; this is Git isolation, not OS process sandboxing."""

    def __init__(self, worktree_runtime: WorktreeRuntime | None = None):
        self.worktree_runtime = worktree_runtime or WorktreeRuntime()
        self.active_processes: dict[str, Any] = {}

    def create_sandbox(self, task_id: str) -> str:
        worktree_path = self.worktree_runtime.create_sandbox(task_id)
        if worktree_path is None:
            raise RuntimeError("Unable to create a registered isolated Git worktree; no temporary-directory fallback is allowed.")
        return str(worktree_path)

    def run_safe(self, sandbox_path: str, command: Sequence[str], task_id: str) -> dict[str, Any]:
        """Legacy worktree execution is disabled because it cannot prove network isolation."""
        return {
            "status": "rejected",
            "error_code": "network_isolation_unavailable",
            "error": "Tests may run only in a verified APPLIED isolated copy.",
        }

    def run_applied_copy_tests(
        self,
        evidence_directory: str,
        test_paths: Sequence[str],
        *,
        expected_proposal_sha256: str,
        expected_file_sha256: dict[str, str],
        expected_source_root: str,
        expected_destination: str,
    ) -> dict[str, Any]:
        """Run closed pytest paths against trusted in-memory #441 apply digests."""
        result = self.worktree_runtime.execute_in_isolated_copy(
            evidence_directory,
            test_paths,
            expected_proposal_sha256=expected_proposal_sha256,
            expected_file_sha256=expected_file_sha256,
            expected_source_root=expected_source_root,
            expected_destination=expected_destination,
        )
        return asdict(result)

    def terminate_task(self, task_id: str) -> bool:
        # Validation currently runs synchronously; there is no detached process handle.
        return False

    def rollback_sandbox(self, task_id: str) -> bool:
        return self.worktree_runtime.cleanup_sandbox(task_id)
