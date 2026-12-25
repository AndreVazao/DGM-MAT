# Approved patch application: composition audit and release blockers

**Decision:** patch application remains disabled. This PR now implements the first real gate: a dedicated durable content-addressed approval ledger. It does not add an executor or activate any repository/worktree mutation path.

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
- This is a service-level gate only in this checkpoint: no HTTP/UI route, patch consumer, worktree, repository writer or executor is wired to it. A caller must pass the authenticated principal supplied by the existing local-session middleware; constructing a principal from request payload is forbidden.

## Required implementation gates

1. **Content-addressed approval — service implemented, integration pending:** a durable approval record binds exact proposal_sha256, base_sha256, context_sha256, explicit project_id, repository identity, operator identity and UTC creation/expiry. Creation requires OPERATOR principal. Consumption/revocation are transactional and single-use; the acceptance suite covers lifecycle, divergence, expiry, authorization and concurrency. The service is not yet exposed through an HTTP/UI route or connected to an executor.
2. **Immutable base:** recompute the current base/context hashes immediately before worktree creation and compare to the approved values. A mismatch must produce zero writes.
3. **Strict diff validator:** parse every file/hunk; exact allowlist only; reject absolute/traversal paths, symlinks, special files, secrets, binary payloads, create/delete/rename/copy, mode changes, duplicate paths and malformed/trailing data. Do not rely on assess_risk() heuristics.
4. **Transaction/backup:** create a complete external backup and durable manifest for every affected file before the first patch write. Multi-file apply must either finish fully or restore every changed file with hash verification. If rollback cannot be proven, retain the isolated copy and backup for inspection; never touch the original checkout.
5. **Isolation semantics:** decide whether shared .git worktree metadata mutation is acceptable and obtain an explicit operator-approved root for disposable worktrees. Never write the primary checkout, protected refs, or main branch.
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

The first functional gate now exists as an isolated service and focused tests. Patch application remains disabled: no HTTP/UI route, approval consumer, worktree, repository write, backup, test runner or executor is connected. The multi-file transaction/rollback and OS-enforced network-denial gates remain open. No repository/worktree operations are performed by the approval service. The branch remains Draft and awaits independent Muse E2E; this is not a claim that patch application is ready.
