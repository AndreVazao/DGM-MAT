# Conversation intelligence — evidence-aware model v1

Date: 2026-10-10
Status: feature branch `feat/conversation-turn-semantics-v1`; validation not confirmed in this environment; do not merge yet.

## Purpose and operating rule

The archive is institutional memory, not an endless task queue. Process new conversations incrementally. Do not re-audit an unchanged, successfully processed conversation. Revisit old material only when the fingerprint changes, processing was incomplete/failed, relevant new evidence appears, or the user explicitly requests a review. A review task must not force rereading the whole conversation when its imported evidence is already available.

The system must separate:
1. actual user instructions and later changes;
2. assistant proposals;
3. decisions explicitly confirmed by the user;
4. facts verified against repository, tests or runtime.

## Evidence-aware ingestion

- `ConversationMessage` retains message ID, normalized role, content, sequence, timestamp, source path and source metadata.
- JSON ingestion preserves explicit message arrays and the common OpenAI-style `mapping` shape. Unknown roles stay `unknown`; no speaker attribution is guessed.
- Typed models separate `UserIntent`, `AIProposal`, `UserDecision`, `ConversationRelation`, `ImportCoverage` and `ArtifactProvenance`.
- Intent/decision defaults remain unverified. AI proposals are not user decisions.
- Coverage validation rejects impossible counts and a false `complete` label.
- Extracted code artifacts carry conversation/provider/URL/path/fingerprint provenance.

## Incremental progress ledger

`core/conversation_intelligence/progress_store.py` uses SQLite/WAL to persist conversation fingerprints/status and source coverage/checkpoints. Database creation is opt-in through an explicit path.

`core/conversation_intelligence/pipeline.py`:
- skips unchanged conversations only when a reusable audit snapshot exists;
- rebuilds legacy counter-only ledger entries once, instead of treating them as complete knowledge;
- stores reusable audit snapshots including derived findings, project suggestion, artifacts/code and provenance, without storing the full transcript in the snapshot;
- returns cached audits to callers and supports archive-wide `load_saved_audits()`, `summarize()` and `consolidate()`;
- records source failure if an audit raises, retaining a checkpoint/count for completed items.

The source ledger and audit snapshot are derived processing state. Full raw history needs its own private archive and access/retention policy.

`ConversationIntelligencePipeline.build_delegation_context()` now exposes the saved archive summary, reusable conversation/artifact snapshots with provenance, current intents/proposals/decisions/relations, and open review tasks in one local data-layer call. It loads cached snapshots rather than reopening source exports. This is an API foundation for specialist delegations, not yet an end-to-end agent scheduler or cockpit integration.

## Temporal knowledge persistence

`core/conversation_intelligence/knowledge_store.py` adds a SQLite/WAL current projection and append-only event history for intents, AI proposals, decisions and conversation relations. Each event may carry evidence references such as conversation ID and message ID. Identical evidence events are idempotent. A confirmed/accepted item cannot be silently downgraded; an explicit transition is required and the previous state remains in history.

This is a persistence primitive, not an automated semantic extractor or review UI. It does implement a separate review-task lifecycle (open/resolved/cancelled) so a pending human decision can be tracked without reimporting the source conversation. The append-only `knowledge_history` table preserves snapshots for future state changes and review-task transitions; it does not reconstruct changes that happened before this history table was introduced. Relation candidates still require evidence and review; no relation graph is inferred automatically by this store.

## Important limitations

- No authenticated provider history has been imported by this code.
- No login, CAPTCHA/MFA bypass, rate-limit bypass, external rename/group operation, automatic script execution, network exposure or live Core restart is performed.
- Lexical project suggestions are suggestions, not verified project facts.
- HTML/text sources without reliable message structure do not get invented speaker roles.
- Local data-store primitives are not yet connected to the office cockpit or authenticated provider session manager.
- Feature branch commits and test files do not prove tests pass. No successful current CI run has been verified. Run the focused tests and broader regression suite in a controlled checkout before changing this status.

## Test coverage authored in this branch

- `tests/conversation_intelligence/test_evidence_aware_models.py`: message roles/order, unknown role preservation, mapping extraction, unverified defaults and coverage invariants.
- `tests/conversation_intelligence/test_progress_store.py`: idempotent reuse, changed-content reprocessing, source checkpoints, cache round-trip, archive-wide summaries/consolidation and legacy snapshot rebuild.
- `tests/conversation_intelligence/test_knowledge_store.py`: separate intent/proposal types, confirmed decision transitions, idempotent evidence and persistence across reopening.

## Gate before merge

1. Run the focused suite and full relevant regression suite; record exact command and exit code.
2. Inspect PR diff and workflow results.
3. Test snapshot serialization for representative imported formats and legacy rows.
4. Confirm database location/ACLs and ensure raw transcripts/secrets never enter Git.
5. Keep the PR draft until these checks pass. Do not merge based on successful file commits alone.


## Validation checkpoint — 2026-10-10 (local Windows checkout)

- Updated the local feature branch to remote commit `dc8c2e3b79a699a78f743942066909d235d8e3c0`.
- `python -m pytest tests\conversation_intelligence -q`: exit code 0; focused tests passed (27 tests indicated by pytest progress).
- `python -m pytest tests/conversation_intelligence tests/contracts tests/organization tests/autonomy tests/security tests/cockpit -q`: exit code 0; combined regression suite passed. Pytest output displayed progress through 100%; the remote terminal omitted the final numeric summary line.
- `python -m compileall -q core\conversation_intelligence`: exit code 0.
- `git diff --check`: exit code 0; working tree clean after syncing the feature branch.
- Existing deprecation warnings appeared from Starlette/httpx TestClient integration and FastAPI `on_event`; no test failures were reported.
- The checked commit had no PR-triggered GitHub Actions workflow runs returned by the available lookup. CI status is therefore **not verified**.

This is meaningful local validation, not production validation. The current data layer still lacks provider-history authentication/import, UI review tasks, automatic evidence mining, and end-to-end office/delegation integration. Keep the PR unmerged until those boundaries and compatibility are reviewed.


## Latest regression checkpoint — 2026-10-10

After adding temporal snapshots to `knowledge_history`, preserving review-task transitions, and making identical knowledge writes idempotent, the local Windows checkout was fast-forwarded to code/test commit `506c6349a8e82745b85fa51197133e2255952f60`.

- `python -m pytest tests\conversation_intelligence tests\contracts tests\organization tests\autonomy tests\security tests\cockpit -q`: exit code 0 after the latest code and test changes.
- `python -m compileall -q core\conversation_intelligence`: exit code 0.
- `git diff --check`: exit code 0.
- Only the previously noted FastAPI/Starlette/httpx deprecation warnings were displayed. No test failures were reported.
- No PR-triggered GitHub Actions runs were returned for the checked code commit; CI is still unverified.

The history table preserves state snapshots from the moment it was introduced forward; it cannot recreate prior transitions that were never recorded. Keep the PR in draft pending final diff review and a clean CI/compatibility decision.


## Delegation context checkpoint — 2026-10-10

Added `ConversationIntelligencePipeline.build_delegation_context(provider=None)`. It returns saved conversation/artifact snapshots with provenance, archive summary, current intent/proposal/decision/relation records, and open review tasks. The implementation uses the local ledgers and does not reread original exports. The pipeline can be configured with separate explicit progress and knowledge database paths; omitting them creates neither database.

Validation after this addition:
- Focused `tests\conversation_intelligence`: exit code 0 (28 test progress markers).
- Combined suite `tests\conversation_intelligence tests\contracts tests\organization tests\autonomy tests\security tests\cockpit`: exit code 0 after the latest code changes.
- `compileall` and `git diff --check`: exit code 0.
- Existing deprecation warnings only; no failures reported.
- This API has not been connected to the live Core/cockpit or exposed over the API. No production restart or external provider import occurred.

## Verified reality observations — additive v1

The knowledge store now has a separate `VerifiedFact` record for point-in-time technical observations. It is deliberately distinct from `UserIntent`, `AIProposal` and `UserDecision`:

- Allowed evidence sources are Git commit, workflow run, test run, runtime probe and repository file snapshot. Conversation/AI text is not an allowed source type.
- Repository/CI/test/file-snapshot observations require a full 40- or 64-character source SHA. Runtime observations require an explicit probe reference and evidence reference.
- Each observation records subject, scope, statement, source reference, source SHA where applicable, observation/verification timestamps, verifier, confidence and evidence links.
- Facts are immutable by `fact_id`. A later observation uses a new ID and may link the prior observation through `supersedes`; the original record and its creation event remain available.
- The additive SQLite tables are created with `CREATE TABLE IF NOT EXISTS`; existing intent/proposal/decision/relation rows and the existing history-table constraint are untouched.
- A successful CI workflow is evidence only for its recorded commit/workflow. It cannot be used to assert that a local runtime is healthy. Runtime observations require a separately identified runtime probe.

This is a persistence primitive only. It does not infer facts, mark old facts current forever, create operator decisions, or expose a new API/UI. Human review and current-state reconciliation remain separate steps.


## Verified reality trust boundary and schema v2 — 2026-12-14

The \`VerifiedFact\` store validates internal shape and cross-reference consistency only. It does **not** call GitHub, resolve commit/run identifiers, execute a runtime probe, inspect a file, or authenticate \`verified_by\`. A caller can still fabricate a mutually consistent source reference and evidence string. This is not a cryptographic or external attestation boundary.

Only a trusted operator workflow or trusted evidence adapter that independently retrieved the source and verified the result may call \`save_verified_fact\`. Conversation text, model output, and untrusted callers must not be allowed to invoke it directly. The \`verified_by\` value is attribution metadata supplied by that trusted caller, not an authenticated identity.

The store rejects inconsistent provenance laundering by requiring source-specific reference formats and evidence links:
- Git commits bind \`source_ref\` to the same SHA and require that SHA in evidence.
- Workflow/test runs bind a canonical run reference and the full source commit SHA in evidence.
- File snapshots bind the file reference and digest in evidence.
- Runtime probes require a canonical mission ID and a probe-specific evidence reference; a placeholder such as \`mission:1\` is rejected.

Schema version 2 uses \`PRAGMA user_version\`. A v1 database is upgraded additively while preserving existing records. Existing \`verified_facts\` and \`verified_fact_history\` tables are checked before \`CREATE TABLE IF NOT EXISTS\`; an incompatible pre-existing table causes a clear \`RuntimeError\` rather than silent reuse. Newer schema versions are rejected. This migration adds the verified-fact tables and does not rewrite legacy intent/decision records.

Timestamps are normalized to UTC with fixed microsecond precision before persistence and ordering. Future timestamps are rejected. A successor cannot be observed before its predecessor. \`BEGIN IMMEDIATE\` serializes writes so concurrent exact retries remain idempotent and conflicting mutations are rejected cleanly.

The added negative tests cover source laundering and SHA/evidence binding, malformed digests and evidence types, strict confidence/limit/supersedes types, timestamp and supersession chronology, same-second ordering, runtime mission shape, file/test source types, concurrent writes, and legacy/incompatible schema handling.
