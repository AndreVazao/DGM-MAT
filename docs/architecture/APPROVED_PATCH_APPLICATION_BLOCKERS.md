# Approved patch application: composition audit and release blockers

**Decision:** a callable transactional applier now exists, but it is restricted to a brand-new plain directory outside the source checkout. It never writes to the original repository, creates a Git worktree, executes project code, or publishes changes. It remains untested in this session and awaits independent Muse E2E.

## Inspected components at base 68dd92d09fbabe2e7160d36d3f49a5743b7b955e

### SafePatchEngine (core/execution_fabric/safe_patch_engine.py)

- Requires an explicit primary checkout and a separate registered Git worktree.
- Checks clean target state, branch protection, shared Git common directory, and runs git apply --check before git apply.
- Does not itself create a backup/manifest or provide transactional rollback.
- Its diff generator explicitly supports binary diffs. The apply path relies on Git and heuristic risk scanning; that is not sufficient to enforce the proposal contract's no-delete/no-rename/no-binary/no-secret rule.
- Git worktree creation/registration changes the primary repository's shared .git metadata even when the primary working tree remains byte-for-byte unchanged. This distinction must be explicit in any future approval scope.

### BackupFirstPatchExecutor (core/execution/backup_first_patch_executor.py)

- Provides a strong per-file backup/manifest/hash/rollback primitive using guarded native Windows handles.
- POSIX apply and rollback deliberately fail closed. Do not bypass this.
- Applies one text replacement/create operation at a time; it is not a multi-file unified-diff transaction.
- Its rollback refuses to overwrite content that cannot be proven to be the original or expected result. A future orchestrator must preserve that fail-closed behaviour.

### WorktreeManager / WorktreeRuntime

- WorktreeManager pins a full commit SHA, requires a clean primary checkout, and creates a separate task worktree. It still updates shared Git worktree metadata.
- WorktreeRuntime only accepts the bounded pytest-file command shape, strips most inherited environment variables, and imposes a timeout/output cap.
- It is not an OS network sandbox. A pytest file can still open sockets, and retained OS/runtime environment variables are not proof that no credentials are reachable through files, profiles, plugins, or other local mechanisms. It also kills the direct process, not a proven isolated process tree.
- Therefore it cannot honestly satisfy "tests without network/credentials" as a hard security guarantee.

### ApprovalManager / SafeActionQueue

- Existing approval payload is {task_id, diff, risk_score, impact}; the decision records operator and timestamp.
- It does not bind approval to proposal SHA-256, base SHA-256, context SHA-256, repository identity, or an expiry.
- approve_approval(task_id) approves the first matching queued task, not a content-addressed proposal.
- It remains unchanged and is not used by the new gate.

### ContentAddressedApprovalStore — implemented first gate

- `core/execution_fabric/content_addressed_approval_store.py` stores approval metadata in dedicated tables in the existing DGM-MAT SQLite database; tests can inject a temporary database.
- Creation requires a trusted principal containing the `operator` scope and a non-empty authenticated `subject`. The caller cannot supply or override the stored operator identity.
- Each record binds `proposal_sha256`, `base_sha256`, `context_sha256`, explicit `project_id`, repository identity and operator identity. Expiry is UTC and bounded to 1–900 seconds (default 300).
- `consume()` uses SQLite `BEGIN IMMEDIATE`, revalidates every binding, and conditionally transitions only `PENDING` to `CONSUMED`. Concurrent/replayed calls cannot both win.
- `revoke()` is limited to the creating operator and only a pending approval. Expired records transition to `EXPIRED`; divergent/replayed attempts are rejected and produce content-minimized audit events.
- Audit rows contain event type, actor, UTC timestamp and a reason code only. No diff, prompt, token, credential or secret is stored.
- Schema creation is transactional. Partial, unknown-version or structurally incomplete schemas fail closed; no automatic destructive migration is attempted.
- This is a service-level gate only: no HTTP/UI route is wired. A caller must pass the authenticated principal supplied by the existing local-session middleware; constructing a principal from request payload is forbidden.

### TransactionalIsolatedPatchApplier — implemented, not yet independently tested

- `core/execution_fabric/transactional_isolated_patch_applier.py` accepts the immutable proposal object from #439 and a trusted host project allowlist. It requires exact project/repository identity, source root and selected file set.
- Recomputes `proposal_sha256` from the exact UTF-8 diff, `base_sha256` using the same canonical sorted path-to-file-hash JSON as #439, and checks every actual source-file SHA-256 before approval consumption.
- #439 does not emit a separate `context_sha256`. This applier defines it as SHA-256 of canonical UTF-8 JSON containing `project_id`, `repository_id`, and the sorted `source_sha256` mapping. The approval must be created with this exact digest via `TransactionalIsolatedPatchApplier.context_sha256()`.
- Revalidates source hashes immediately before consuming the #440 approval. The approval is consumed once only after the proposal, source content, allowlist and every unified-diff hunk have passed validation. A consumed approval is never restored or reused after later failure.
- The strict parser accepts modifications to existing files only; it rejects path traversal, protected/secret/binary paths or content, symlinks, duplicate/out-of-allowlist paths, metadata/mode changes, create/delete/rename/copy, malformed or nonmatching hunks, unsupported no-final-newline markers and trailing data.
- Copies only the explicitly selected allowlisted regular UTF-8 files. It does not copy `.git`, unselected repository content, secrets, symlinks or binary files. The destination and evidence directory must be new, non-overlapping paths outside the source checkout.
- Writes a durable evidence manifest and complete byte-for-byte backup (with hashes and original permission bits) before creating the destination copy or making the first patch write. File contents are flushed; directory metadata is flushed on POSIX and through Windows directory handles. If the Windows filesystem/API refuses directory flush, the operation fails closed. The original source is re-hashed after backup and after apply.
- Applies to the disposable copy only, using per-file temporary files, fsync, atomic replace, final SHA-256 verification and a write-ahead `APPLYING` manifest. Any caught failure restores every copied file from the backup and verifies hashes/modes.
- A hard-interruption journal remains in `APPLYING`; `recover_interrupted()` validates the destination directory identity and restores only that copy. It never opens or writes the source checkout. If recovery cannot prove the rollback, the copy and evidence are retained and status remains `ROLLBACK_FAILED`.
- Failure after approval consumption is reported as `approval_consumed_apply_failed` (or `approval_consumed_interrupted_recovery_required`); the approval is not reusable. Failure before consumption creates no copy or evidence directory.
- This module is not wired into an API/UI or autonomous agent. It has no test runner, Git integration, commit, push, merge, or project-code execution path.

- Focused tests in `tests/execution_fabric/test_transactional_isolated_patch_applier.py` cover multi-file application, context-only files, mismatched hunks, stale base, symlink/secret rejection, pre-existing destination, mid-apply byte-for-byte rollback, simulated hard interruption/recovery, and original-checkout integrity. They were authored but deliberately not run in this pass.

## Required implementation gates

1. **Content-addressed approval — service implemented, integration pending:** a durable approval record binds exact proposal_sha256, base_sha256, context_sha256, explicit project_id, repository identity, operator identity and UTC creation/expiry. Creation requires OPERATOR principal. Consumption/revocation are transactional and single-use; the acceptance suite covers lifecycle, divergence, expiry, authorization and concurrency. The service is not yet exposed through an HTTP/UI route or connected to an executor.
2. **Immutable base — implemented in the applier:** recompute actual file hashes, the canonical #439 base digest and the project/repository-bound context digest before approval consumption; stale input is rejected with no copy or evidence write.
3. **Strict diff validator — implemented in the applier:** parse each hunk, verify old-side bytes against the real source and enforce exact selected-file allowlist; reject metadata changes, unsupported newline markers and nonmatching hunks.
4. **Transaction/backup — implemented, Muse E2E pending:** durable manifest and full backup precede destination copy and patch writes; multi-file failure restores and verifies each copied file. Failed verification retains copy and evidence.
5. **Isolation semantics — implemented as a plain copy:** no Git worktree or shared .git metadata is created or modified. Only selected allowlisted files are copied to a new directory outside the source root.
6. **Network-denied test runner:** provide an actual OS-enforced network-denied execution boundary (not just environment filtering), a fixed command catalogue, pinned interpreter, bounded timeout/output, process-tree termination, and no credentials/profile mounts. If this cannot be established, tests must be reported not_run: isolation_unavailable; do not run them as if offline.
7. **Evidence:** return final diff and SHA-256, per-file hashes, backup/manifest identifiers, approval provenance, exact test command/results, timeout/failure state, and retained-copy location. No commit, push, merge, or publication from the executor.

## Acceptance tests required before implementation can be enabled

- absent approval, wrong proposal SHA, wrong base/context SHA, wrong operator, expired approval, replayed approval: assert no worktree/copy or backup write is created;
- base changes after approval: assert zero writes;
- allowlist escape, symlink, secret, binary, delete, rename, mode change, malformed hunk: reject before backup/apply;
- backup/manifest failure: no patch write;
- multi-file apply failure: all files restored and hashes match, or preserve isolated copy with explicit rollback failure; primary checkout unchanged;
- test failure: retain isolated copy and evidence; primary checkout unchanged;
- timeout: stop process tree and retain copy; no cleanup of dirty work;
- network-denied proof: assert socket attempts fail inside the actual OS isolation boundary;
- repository primary bytes, HEAD, branch, index and working-tree status remain unchanged throughout.

## Current outcome

The approval ledger and transactional isolated-copy applier are implemented as callable services. No test was executed in this session, by explicit instruction; the focused test suite is authored and awaits independent Muse E2E. No worktree, Git operation, source checkout write, code execution, commit, push or merge was performed. The applier does not execute tests or project code. OS-enforced network-denied test isolation remains a separate gate and must be solved before any test runner is introduced. The applier itself is not wired to HTTP/UI or autonomous execution. This is not a claim of operational readiness until Muse verifies the complete success, failure and interruption paths.
