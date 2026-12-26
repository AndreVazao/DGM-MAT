# Path: C:\ProgramasGodMode\DGM-MAT\core\api\security_policy.py
"""Explicit API security inventory and reusable fail-closed auth primitives.

The inventory is enforced by LocalSessionAuthMiddleware in api_server.py.
Route classification is still not proof of security by itself; keep remote binding
prohibited until all client migration and negative enforcement tests pass.
"""
from __future__ import annotations
import hmac
from dataclasses import dataclass
from enum import Enum
from typing import Iterable

class SecurityScope(str, Enum):
    PUBLIC_HEALTH = "public-health"
    LOCAL_CLIENT = "local-client"
    OPERATOR = "operator"
    BROWSER_CAPTURE = "browser-capture"
    BROWSER_CONSULT_CONTROL = "browser-consult-control"
    PROVIDER_API = "provider-api"
    PROVIDER_OPERATOR = "provider-operator"
    LOCAL_DOCUMENTATION = "local-documentation"
    LOCAL_STATIC_CLIENT = "local-static-client"
    MOBILE_READ = "mobile-read"
    MOBILE_CHAT = "mobile-chat"
    MOBILE_MAINTENANCE = "mobile-maintenance"

@dataclass(frozen=True)
class RouteClassification:
    methods: tuple[str, ...]
    path: str
    scope: SecurityScope
    note: str

# Explicit inventory: update this table when registering routes.
ROUTE_CLASSIFICATIONS: tuple[RouteClassification, ...] = (
    RouteClassification(("GET", "HEAD"), "/openapi.json", SecurityScope.LOCAL_DOCUMENTATION, "OpenAPI schema; local development only."),
    RouteClassification(("GET", "HEAD"), "/docs", SecurityScope.LOCAL_DOCUMENTATION, "Interactive API docs; local development only."),
    RouteClassification(("GET", "HEAD"), "/docs/oauth2-redirect", SecurityScope.LOCAL_DOCUMENTATION, "Swagger OAuth redirect helper."),
    RouteClassification(("GET", "HEAD"), "/redoc", SecurityScope.LOCAL_DOCUMENTATION, "ReDoc; local development only."),
    RouteClassification(("WS",), "/ws", SecurityScope.LOCAL_CLIENT, "Realtime stream; currently unauthenticated."),
    RouteClassification(("WS",), "/runtime/ws", SecurityScope.LOCAL_CLIENT, "Compatibility realtime stream; currently unauthenticated."),
    RouteClassification(("GET",), "/health", SecurityScope.PUBLIC_HEALTH, "Minimal process health check."),
    RouteClassification(("POST",), "/operator/patch-proposals", SecurityScope.OPERATOR, "Creates and durably stores a read-only proposal from host-allowlisted project files."),
    RouteClassification(("GET",), "/operator/patch-proposals", SecurityScope.OPERATOR, "Lists only the authenticated operator's recent proposals; read-only."),
    RouteClassification(("POST",), "/operator/patch-proposals/{proposal_id}/reject", SecurityScope.OPERATOR, "Records an explicit owner rejection; a rejected proposal cannot be confirmed."),
    RouteClassification(("GET",), "/operator/review", SecurityScope.LOCAL_STATIC_CLIENT, "Serves a loopback-only static review page; all data and actions use authenticated local API routes."),
    RouteClassification(("GET",), "/operator/patch-proposals/{proposal_id}", SecurityScope.OPERATOR, "Reads the creating operator proposal, state and audit evidence."),
    RouteClassification(("POST",), "/operator/patch-proposals/{proposal_id}/confirm", SecurityScope.OPERATOR, "Confirms exact proposal/base/context hashes once; does not apply code."),
    RouteClassification(("GET",), "/operator/patch-proposals/{proposal_id}/audit", SecurityScope.OPERATOR, "Reads proposal and content-addressed approval audit evidence."),
    RouteClassification(("POST",), "/operator/patch-proposals/{proposal_id}/apply", SecurityScope.OPERATOR, "Consumes one current owner approval and applies only to a new host-allowlisted isolated copy."),
    RouteClassification(("POST",), "/operator/patch-proposals/{proposal_id}/tests", SecurityScope.OPERATOR, "Runs only host-allowlisted pytest files in the verified isolated copy."),
    RouteClassification(("GET",), "/operator/patch-proposals/{proposal_id}/execution", SecurityScope.OPERATOR, "Reads durable apply/test execution state and evidence."),
    RouteClassification(("POST",), "/operator/patch-proposals/{proposal_id}/recover", SecurityScope.OPERATOR, "Reconciles interrupted isolated apply/test execution only from verified journal, manifest and runner evidence."),


    RouteClassification(("GET",), "/recovery/status", SecurityScope.OPERATOR, "Read-only recovery ledger progress; no provider access or deletion."),
    RouteClassification(("GET",), "/recovery/github-references", SecurityScope.OPERATOR, "Read-only inventory of GitHub repository links extracted from archived conversations, with source provenance."),
    RouteClassification(("POST",), "/recovery/github-references/reindex", SecurityScope.OPERATOR, "Backfills GitHub repository references from already archived Vault and ChatGPT recovery sources without modifying source files."),
    RouteClassification(("POST",), "/recovery/github-references/verify", SecurityScope.OPERATOR, "Verifies a bounded batch of extracted repository references using public GitHub metadata only; no credentials."),
    RouteClassification(("GET",), "/recovery/browser-consult/status", SecurityScope.BROWSER_CONSULT_CONTROL, "Read-only status of free-tier browser consultations for the paired extension control surface."),
    RouteClassification(("GET",), "/recovery/browser-consult/result/{consultation_id}", SecurityScope.BROWSER_CONSULT_CONTROL, "Reads one authenticated operator-facing consultation result; provider output is explicitly untrusted."),
    RouteClassification(("GET",), "/recovery/browser-consult/peek", SecurityScope.BROWSER_CAPTURE, "Read-only peek at the next approved consultation; does not claim or release a prompt."),
    RouteClassification(("GET",), "/recovery/browser-consult/fresh-review/{review_id}", SecurityScope.BROWSER_CAPTURE, "Resumes a durable untrusted fresh-review result for the paired extension session."),
    RouteClassification(("POST",), "/recovery/browser-consult/mission-context", SecurityScope.BROWSER_CONSULT_CONTROL, "Builds a bounded redacted context from a durable mission checkpoint; does not contact a provider."),
    RouteClassification(("POST",), "/recovery/browser-consult/preview", SecurityScope.BROWSER_CONSULT_CONTROL, "Previews the exact redacted browser consultation prompt without queueing or sending it."),
    RouteClassification(("POST",), "/recovery/browser-consult/enqueue", SecurityScope.BROWSER_CONSULT_CONTROL, "Queues redacted free-tier consultation prompts; the paired popup must explicitly approve each provider request."),
    RouteClassification(("POST",), "/recovery/browser-consult/approve/{consultation_id}", SecurityScope.BROWSER_CONSULT_CONTROL, "Explicit per-request approval from the paired browser consultation control surface; not a general operator session."),
    RouteClassification(("POST",), "/recovery/browser-consult/next", SecurityScope.BROWSER_CAPTURE, "Claims one approved free-tier consultation for the paired extension; prompt release is audited."),
    RouteClassification(("POST",), "/recovery/browser-consult/result", SecurityScope.BROWSER_CAPTURE, "Stores a bounded untrusted provider answer from the paired extension."),
    RouteClassification(("POST",), "/recovery/browser-consult/block", SecurityScope.BROWSER_CAPTURE, "Records provider login, challenge, rate-limit or UI failure without bypass or automatic retry."),
    RouteClassification(("GET",), "/recovery/browser-capture/status", SecurityScope.BROWSER_CAPTURE, "Aggregate visible-UI browser capture progress; no transcript bodies."),
    RouteClassification(("POST",), "/recovery/browser-capture/discover", SecurityScope.BROWSER_CAPTURE, "Registers provider conversation links discovered in visible authenticated UI."),
    RouteClassification(("POST",), "/recovery/browser-capture/next", SecurityScope.BROWSER_CAPTURE, "Claims the next discovered conversation for sequential local UI capture."),
    RouteClassification(("POST",), "/recovery/browser-capture/capture", SecurityScope.BROWSER_CAPTURE, "Archives visible conversation messages locally with SHA-256 integrity verification."),
    RouteClassification(("POST",), "/recovery/browser-capture/block", SecurityScope.BROWSER_CAPTURE, "Records a provider login, challenge, rate-limit or capture failure without bypassing it."),
    RouteClassification(("POST",), "/recovery/browser-capture/retry", SecurityScope.BROWSER_CAPTURE, "Queues one explicitly selected browser conversation for retry."),
    RouteClassification(("POST",), "/recovery/chrome/import", SecurityScope.OPERATOR, "Archives local Chrome extension exports; source downloads remain untouched."),
    RouteClassification(("POST",), "/browser-operator/tasks", SecurityScope.OPERATOR, "Creates an auditable browser task for a local mission; approval is required by default."),
    RouteClassification(("POST",), "/browser-operator/tasks/{task_id}/approve", SecurityScope.OPERATOR, "Explicit operator approval before an authenticated browser session can send a mission instruction."),
    RouteClassification(("GET",), "/browser-operator/next", SecurityScope.BROWSER_CAPTURE, "Claims one approved browser task for the paired extension session."),
    RouteClassification(("POST",), "/browser-operator/tasks/{task_id}/result", SecurityScope.BROWSER_CAPTURE, "Stores the browser task result against its single-use claim."),
    RouteClassification(("POST",), "/browser-operator/tasks/{task_id}/fail", SecurityScope.BROWSER_CAPTURE, "Records a browser task failure without automatic replay."),
    RouteClassification(("GET",), "/browser-operator/tasks", SecurityScope.OPERATOR, "Lists bounded browser mission task status and audit evidence."),
    RouteClassification(("GET",), "/recovery/sources", SecurityScope.OPERATOR, "Read-only paginated recovery source inventory."),
    RouteClassification(("GET",), "/recovery/local-ai-sources", SecurityScope.OPERATOR, "Read-only local AI application and browser-history metadata; no transcript or credential access."),
    RouteClassification(("GET",), "/recovery/search", SecurityScope.MOBILE_READ, "Bounded search over imported recovery metadata and indexed ChatGPT message text."),
    RouteClassification(("GET",), "/recovery/sources/{provider}/{source_id}/messages", SecurityScope.MOBILE_READ, "Paginated read of imported messages after archive integrity verification."),
    RouteClassification(("POST",), "/recovery/import/chatgpt", SecurityScope.OPERATOR, "Imports a user-supplied ChatGPT export into the local recovery archive; bounded upload, no provider access or deletion."),
    RouteClassification(("GET",), "/recovery/inbox", SecurityScope.LOCAL_CLIENT, "Lists only local conversation-export filenames and sizes; does not read provider content."),
    RouteClassification(("POST",), "/recovery/import/inbox", SecurityScope.OPERATOR, "Imports bounded local conversation exports; never accesses provider accounts or deletes source files."),
    RouteClassification(("GET",), "/runtime/conversations/telescope/status", SecurityScope.LOCAL_CLIENT, "Reads redacted Telescope archive coverage metadata."),
    RouteClassification(("POST",), "/runtime/conversations/telescope/import", SecurityScope.OPERATOR, "Explicit operator-triggered, bounded local Telescope transcript import with secret redaction."),
    RouteClassification(("POST",), "/auth/session", SecurityScope.OPERATOR, "Loopback-only bootstrap exchange; issues short-lived local session."),
    RouteClassification(("GET",), "/auth/pairing-code", SecurityScope.OPERATOR, "Issues one-time mobile pairing code to loopback PC clients only."),
    RouteClassification(("POST",), "/auth/pair", SecurityScope.OPERATOR, "Exchanges one-time pairing code for a short-lived operator session."),
    RouteClassification(("GET",), "/runtime/health", SecurityScope.LOCAL_CLIENT, "Runtime health."),
    RouteClassification(("GET",), "/runtime/status", SecurityScope.LOCAL_CLIENT, "Runtime status and telemetry."),
    RouteClassification(("POST",), "/runtime/shutdown", SecurityScope.OPERATOR, "Requests an orderly local runtime shutdown; no process termination or provider call."),
    RouteClassification(("GET",), "/runtime/state", SecurityScope.LOCAL_CLIENT, "Runtime state snapshot."),
    RouteClassification(("GET",), "/runtime/truth", SecurityScope.LOCAL_CLIENT, "Runtime truth snapshot."),
    RouteClassification(("GET",), "/runtime/reality", SecurityScope.LOCAL_CLIENT, "Reality/provider observations."),
    RouteClassification(("GET",), "/runtime/degradation", SecurityScope.LOCAL_CLIENT, "Degradation details."),
    RouteClassification(("GET",), "/runtime/repo_scan", SecurityScope.OPERATOR, "Filesystem/repository scan."),
    RouteClassification(("GET",), "/runtime/memory/stats", SecurityScope.LOCAL_CLIENT, "Memory statistics."),
    RouteClassification(("GET",), "/runtime/memory", SecurityScope.LOCAL_CLIENT, "Memory subsystem status."),
    RouteClassification(("GET",), "/runtime/providers", SecurityScope.LOCAL_CLIENT, "Provider status."),
    RouteClassification(("GET",), "/runtime/governance", SecurityScope.LOCAL_CLIENT, "Governance status."),
    RouteClassification(("GET",), "/runtime/autonomy", SecurityScope.LOCAL_CLIENT, "Autonomy/task status."),
    RouteClassification(("GET",), "/runtime/repository-learning", SecurityScope.LOCAL_CLIENT, "Persistent incremental repository-learning progress, metadata index and evidence-based project groups."),
    RouteClassification(("GET",), "/runtime/repository-learning/tree", SecurityScope.LOCAL_CLIENT, "Reads only a bounded tree artifact indexed for a known repository."),
    RouteClassification(("GET",), "/runtime/repository-learning/dossier", SecurityScope.OPERATOR, "Returns a bounded, read-only evidence-linked project dossier from the local Vault; no transcript bodies or inferred decisions."),
    RouteClassification(("POST",), "/runtime/repository-learning/start", SecurityScope.OPERATOR, "Starts or resumes bounded read-only repository learning."),
    RouteClassification(("POST",), "/runtime/repository-learning/stop", SecurityScope.OPERATOR, "Pauses repository learning without discarding its durable cursor."),
    RouteClassification(("GET",), "/runtime/auto-help", SecurityScope.LOCAL_CLIENT, "Durable free-only external-help status and bounded request history."),
    RouteClassification(("POST",), "/runtime/auto-help/start", SecurityScope.OPERATOR, "Starts the bounded free-only external help worker."),
    RouteClassification(("POST",), "/runtime/auto-help/stop", SecurityScope.OPERATOR, "Pauses external help without retrying in-flight requests."),
    RouteClassification(("GET",), "/runtime/workspace/scan", SecurityScope.MOBILE_READ, "Read-only workspace scan for paired mobile cockpit."),
    RouteClassification(("GET",), "/runtime/obsidian/index", SecurityScope.OPERATOR, "Indexes local vault."),
    RouteClassification(("POST",), "/runtime/missions", SecurityScope.OPERATOR, "Creates a mission."),
    RouteClassification(("POST",), "/runtime/missions/{mission_id}/browser-task", SecurityScope.OPERATOR, "Queues one visible-UI task for an existing mission; approval is required by default."),
    RouteClassification(("GET",), "/runtime/missions", SecurityScope.LOCAL_CLIENT, "Mission details/logs."),
    RouteClassification(("GET",), "/runtime/missions/page", SecurityScope.LOCAL_CLIENT, "Bounded, paginated durable mission summaries."),
    RouteClassification(("GET",), "/runtime/verified-facts", SecurityScope.LOCAL_CLIENT, "Bounded read-only verified-fact ledger query."),
    RouteClassification(("GET",), "/runtime/memory/search", SecurityScope.LOCAL_CLIENT, "Bounded read-only lexical search restricted to explicitly project-bound knowledge records."),
    RouteClassification(("GET",), "/runtime/memory/unified-search", SecurityScope.LOCAL_CLIENT, "Bounded read-only unified search across project-scoped raw evidence, explicit classifications and typed knowledge stores."),
    RouteClassification(("POST",), "/runtime/memory/bind", SecurityScope.OPERATOR, "Explicit operator-authenticated project binding for one existing typed knowledge record."),
    RouteClassification(("POST",), "/runtime/conversations/vault/raw-import", SecurityScope.OPERATOR, "Imports bounded local Vault messages as raw project-scoped evidence; no classification, providers or network."),
    RouteClassification(("POST",), "/runtime/memory/raw-import/recovery-domain", SecurityScope.OPERATOR, "Imports bounded local RecoveryLedger and legacy domain-memory records as raw project-scoped evidence; no classification or network."),
    RouteClassification(("GET",), "/runtime/conversations/chatgpt-export/preview", SecurityScope.OPERATOR, "Lists bounded conversation metadata from an operator-selected allowlisted local ChatGPT export; no message bodies, provider, network or project inference."),
    RouteClassification(("POST",), "/runtime/conversations/chatgpt-export/raw-import", SecurityScope.OPERATOR, "Atomically imports only explicitly selected conversations from an allowlisted local ChatGPT JSON/ZIP export as raw project evidence; no provider, network, classification or verification."),
    RouteClassification(("POST",), "/runtime/conversations/transcripts/raw-import", SecurityScope.OPERATOR, "Atomically imports one explicitly selected allowlisted local Markdown/text/JSON transcript as raw project evidence; provider is explicitly selected; no provider, network, classification or verification."),
    RouteClassification(("GET",), "/runtime/conversations/vault/raw-pool", SecurityScope.OPERATOR, "Lists bounded shared-pool source digests for explicit operator selection; no transcript bodies."),
    RouteClassification(("GET",), "/runtime/conversations/vault/raw-search", SecurityScope.OPERATOR, "Read-only local search over raw Vault messages bound to one explicit project."),
    RouteClassification(("POST",), "/runtime/conversations/vault/raw-classifications", SecurityScope.OPERATOR, "Explicit bounded operator classification of immutable raw Vault messages; no verified facts."),
    RouteClassification(("GET",), "/runtime/conversations/vault/raw-unclassified", SecurityScope.OPERATOR, "Read-only paginated project-scoped raw evidence queue with bounded excerpts and provenance; no mutation."),
    RouteClassification(("POST",), "/runtime/conversations/vault/raw-classification-batches/preview", SecurityScope.OPERATOR, "Read-only full preflight of explicit record_id/kind pairs; no classification writes."),
    RouteClassification(("POST",), "/runtime/conversations/vault/raw-classification-batches", SecurityScope.OPERATOR, "Atomically applies a fully preflighted explicit batch of user_intent, ai_proposal or user_decision classifications; no verified facts or raw mutation."),
    RouteClassification(("GET",), "/runtime/conversations/vault/classified-search", SecurityScope.OPERATOR, "Read-only classified raw evidence search by explicit project, kind and provenance."),
    RouteClassification(("GET",), "/runtime/missions/{mission_id}", SecurityScope.LOCAL_CLIENT, "One durable mission checkpoint and result; read-only."),
    RouteClassification(("GET",), "/runtime/office/telemetry", SecurityScope.LOCAL_CLIENT, "Content-minimized read-only mission/queue telemetry for the virtual office."),
    RouteClassification(("GET",), "/runtime/office/roster", SecurityScope.LOCAL_CLIENT, "Read-only derived agent readiness, exact blockers and coherent counts; never activates workers."),
    RouteClassification(("POST",), "/runtime/organization/tasks", SecurityScope.OPERATOR, "Issues one fixed read-only task to a host-allowlisted specialist and persists its receipt."),
    RouteClassification(("GET",), "/runtime/organization/tasks/{task_id}", SecurityScope.LOCAL_CLIENT, "Reads task status, durable worker result and SHA-256 digest."),
    RouteClassification(("POST",), "/runtime/organization/tasks/{task_id}/dispatch", SecurityScope.OPERATOR, "Resumes one assigned typed task using its deterministic durable message identity."),
    RouteClassification(("POST",), "/runtime/organization/tasks/{task_id}/approval", SecurityScope.OPERATOR, "Requests operator review of the exact durable worker-result digest."),
    RouteClassification(("POST",), "/runtime/organization/tasks/{task_id}/decision", SecurityScope.OPERATOR, "Approves or rejects only the exact previously reviewed worker-result digest."),
    RouteClassification(("POST",), "/runtime/approvals/{request_id}", SecurityScope.OPERATOR, "Mission approval decision."),
    RouteClassification(("GET",), "/runtime/approvals", SecurityScope.MOBILE_READ, "Read-only pending approval inventory for paired mobile cockpit."),
    RouteClassification(("GET",), "/runtime/queue", SecurityScope.MOBILE_READ, "Read-only action queue view for paired mobile cockpit."),
    RouteClassification(("POST",), "/runtime/queue/actions/{action_id}/approve", SecurityScope.OPERATOR, "Explicit operator approval of one durable queue action."),
    RouteClassification(("POST",), "/runtime/queue/actions/{action_id}/reject", SecurityScope.OPERATOR, "Explicit operator rejection of one durable queue action."),
    RouteClassification(("GET",), "/mobile/status", SecurityScope.LOCAL_CLIENT, "Mobile service status."),
    RouteClassification(("GET",), "/mobile/usb-recovery/diagnose", SecurityScope.MOBILE_MAINTENANCE, "Read-only USB/ADB diagnostics for paired mobile maintenance client."),
    RouteClassification(("GET",), "/mobile/usb-recovery/state", SecurityScope.MOBILE_MAINTENANCE, "Automatic USB/ADB recovery monitor state for paired mobile maintenance client."),
    RouteClassification(("POST",), "/mobile/usb-recovery/repair", SecurityScope.MOBILE_MAINTENANCE, "Allowlisted USB/ADB recovery; APK reinstall requires explicit confirmation."),
    RouteClassification(("GET",), "/mobile/threads", SecurityScope.LOCAL_CLIENT, "Conversation list."),
    RouteClassification(("GET",), "/mobile/threads/search", SecurityScope.MOBILE_READ, "Bounded search across the paired mobile conversation history."),
    RouteClassification(("POST",), "/mobile/threads", SecurityScope.MOBILE_CHAT, "Creates a conversation from the paired mobile chat client."),
    RouteClassification(("GET",), "/mobile/threads/{thread_id}", SecurityScope.LOCAL_CLIENT, "Conversation content/history."),
    RouteClassification(("POST",), "/mobile/threads/{thread_id}/messages", SecurityScope.MOBILE_CHAT, "Writes a message; mission governance still applies."),
    RouteClassification(("POST",), "/mobile/threads/{thread_id}/entries", SecurityScope.OPERATOR, "Persists a desktop transcript entry without interpreting it or creating a mission."),
    RouteClassification(("POST",), "/mobile/threads/{thread_id}/rename", SecurityScope.MOBILE_CHAT, "Renames a conversation."),
    RouteClassification(("POST",), "/mobile/threads/{thread_id}/archive", SecurityScope.MOBILE_CHAT, "Archives a conversation without deleting its messages."),
    RouteClassification(("POST",), "/mobile/threads/{thread_id}/restore", SecurityScope.MOBILE_CHAT, "Restores an archived conversation for continued use."),
    RouteClassification(("GET",), "/mobile/capabilities", SecurityScope.LOCAL_CLIENT, "Capability inventory."),
    RouteClassification(("POST",), "/mobile/capability-scout", SecurityScope.MOBILE_CHAT, "Requests bounded capability discovery; mission governance still applies."),
    RouteClassification(("GET",), "/governance/audit/workspace", SecurityScope.OPERATOR, "Workspace audit."),
    RouteClassification(("GET",), "/governance/audit/self", SecurityScope.OPERATOR, "Self audit."),
    RouteClassification(("GET",), "/governance/repair/self/plan", SecurityScope.OPERATOR, "Self-repair plan."),
    RouteClassification(("POST",), "/governance/repair/self/apply", SecurityScope.OPERATOR, "Potentially mutating repair."),
    RouteClassification(("POST",), "/governance/conversations/analyze", SecurityScope.OPERATOR, "Processes submitted conversation content."),
    RouteClassification(("GET",), "/governance/runtime-capabilities", SecurityScope.OPERATOR, "Read-only observed host capability snapshot."),
    RouteClassification(("GET",), "/governance/agents/readiness", SecurityScope.OPERATOR, "Read-only external agent authentication, FCC listener and cost-policy readiness; no model calls."),
    RouteClassification(("GET",), "/governance/agents/hub/status", SecurityScope.OPERATOR, "Read-only loopback DGM-HUB MultiChat provider status; no model calls."),
    RouteClassification(("POST",), "/governance/agents/hub/consult", SecurityScope.OPERATOR, "Operator-confirmed free-only consultation; persists external answers as untrusted for independent review."),
    RouteClassification(("GET",), "/governance/commands/catalog", SecurityScope.OPERATOR, "Lists allowlisted read-only local diagnostics."),
    RouteClassification(("POST",), "/governance/commands/run", SecurityScope.OPERATOR, "Runs one allowlisted read-only local diagnostic."),
    RouteClassification(("GET",), "/governance/meetings", SecurityScope.OPERATOR, "Lists persistent central governance meetings."),
    RouteClassification(("GET",), "/governance/approvals/pending", SecurityScope.OPERATOR, "Lists durable pending governance approvals for the cockpit."),
    RouteClassification(("POST",), "/governance/meetings", SecurityScope.OPERATOR, "Creates a governance meeting record."),
    RouteClassification(("GET",), "/governance/meetings/{meeting_id}", SecurityScope.OPERATOR, "Reads one governance meeting and its audit history."),
    RouteClassification(("POST",), "/governance/meetings/{meeting_id}/contributions", SecurityScope.OPERATOR, "Records a participant contribution, risk, alternative, or evidence."),
    RouteClassification(("POST",), "/governance/meetings/{meeting_id}/decision", SecurityScope.OPERATOR, "Records a decision; high-impact changes require CEO approval."),
    RouteClassification(("POST",), "/governance/meetings/{meeting_id}/approval", SecurityScope.OPERATOR, "Records explicit CEO approval or rejection; does not execute actions."),
    RouteClassification(("POST",), "/governance/meetings/{meeting_id}/owner-approval", SecurityScope.OPERATOR, "Records authenticated system-owner final approval for critical structural changes."),
    RouteClassification(("POST",), "/governance/trust/feedback", SecurityScope.OPERATOR, "Records owner-attributed decision feedback for progressive trust."),
    RouteClassification(("POST",), "/governance/trust/delegations", SecurityScope.OPERATOR, "Creates a narrow owner-granted decision delegation; never executes actions."),
    RouteClassification(("POST",), "/governance/trust/delegations/{delegation_id}/revoke", SecurityScope.OPERATOR, "Revokes an owner-granted decision delegation."),
    RouteClassification(("POST",), "/governance/trust/evaluate", SecurityScope.OPERATOR, "Read-only progressive-trust policy evaluation; execution remains separately gated."),
    RouteClassification(("POST",), "/provider-execution/requests", SecurityScope.PROVIDER_API, "Provider request intake."),
    RouteClassification(("GET",), "/provider-execution/approvals", SecurityScope.PROVIDER_OPERATOR, "Provider approvals."),
    RouteClassification(("POST",), "/provider-execution/approvals/{approval_task_id}/decision", SecurityScope.PROVIDER_OPERATOR, "Provider approval decision."),
    RouteClassification(("POST",), "/provider-execution/execute", SecurityScope.PROVIDER_API, "Executes stored approved provider envelope."),
    RouteClassification(("GET",), "/governance/agents/hub/observer/status", SecurityScope.OPERATOR, "Read-only status of passive local Hub meeting capture."),
    RouteClassification(("POST",), "/governance/agents/hub/observer/capture", SecurityScope.OPERATOR, "One bounded GET-only Hub history capture; no messages or provider calls."),
    RouteClassification(("POST",), "/governance/agents/hub/observer/start", SecurityScope.OPERATOR, "Starts passive read-only local Hub history polling."),
    RouteClassification(("POST",), "/governance/agents/hub/observer/stop", SecurityScope.OPERATOR, "Stops passive Hub history polling; does not stop providers."),
    RouteClassification(("GET",), "/governance/agents/hub/meetings", SecurityScope.OPERATOR, "Lists captured Hub meetings and correlation quality."),
    RouteClassification(("GET",), "/governance/agents/hub/meetings/{conversation_id}", SecurityScope.OPERATOR, "Reads captured Hub events and linked decision memory."),
    RouteClassification(("POST",), "/governance/agents/hub/meetings/{conversation_id}/proposals", SecurityScope.OPERATOR, "Records a human-identified agent proposal linked to source evidence."),
    RouteClassification(("POST",), "/governance/agents/hub/meetings/{conversation_id}/decision", SecurityScope.OPERATOR, "Records an explicitly confirmed operator decision and rationale."),
    RouteClassification(("MOUNT",), "/app", SecurityScope.LOCAL_STATIC_CLIENT, "Optional mobile static client."),
    RouteClassification(("MOUNT",), "/cockpit", SecurityScope.LOCAL_STATIC_CLIENT, "Optional PC chat cockpit; static shell only, API routes remain protected."),
)

def classify_route(path: str, methods: Iterable[str] | None = None, route_type: str = "http") -> RouteClassification | None:
    """Return exact route classification, or None if not inventoried."""
    normalized = tuple(sorted({str(method).upper() for method in (methods or ())}))
    if route_type.casefold() == "websocket":
        normalized = ("WS",)
    elif route_type.casefold() == "mount":
        normalized = ("MOUNT",)
    for entry in ROUTE_CLASSIFICATIONS:
        if entry.path == path and entry.methods == normalized:
            return entry
    return None

def classify_request_path(path: str, method: str, route_type: str = "http") -> RouteClassification | None:
    """Classify a concrete request path against the explicit route inventory.

    This fallback handles framework route wrappers that do not expose their
    canonical template consistently. It requires exact segment counts and
    treats a whole {parameter} segment as one non-empty path segment.
    """
    normalized_method = str(method).upper()
    if route_type.casefold() == "websocket":
        normalized_method = "WS"
    elif route_type.casefold() == "mount":
        normalized_method = "MOUNT"

    request_parts = path.strip("/").split("/")
    for entry in ROUTE_CLASSIFICATIONS:
        if entry.methods != (normalized_method,):
            continue
        template_parts = entry.path.strip("/").split("/")
        if len(template_parts) != len(request_parts):
            continue
        matched = all(
            (part.startswith("{") and part.endswith("}") and bool(actual))
            or part == actual
            for part, actual in zip(template_parts, request_parts)
        )
        if matched:
            return entry
    return None


def bearer_matches(authorization: str | None, expected_token: str | None) -> bool:
    """Strict constant-time bearer comparison; missing config fails closed."""
    if not isinstance(expected_token, str) or not expected_token or not isinstance(authorization, str):
        return False
    scheme, separator, supplied = authorization.partition(" ")
    if not separator or scheme.casefold() != "bearer" or not supplied:
        return False
    if supplied.strip() != supplied or " " in supplied or "\t" in supplied:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected_token.encode("utf-8"))
