"""Local OPERATOR API for durable read-only patch proposals and exact-hash owner approval."""
from __future__ import annotations
import hashlib, json, os, sqlite3, threading, uuid
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from core.development.patch_proposal import PatchProposalBlocked, ReadOnlyPatchProposalEngine
from core.execution_fabric.content_addressed_approval_store import ContentAddressedApprovalStore, PatchApprovalAuthorizationError, PatchApprovalError, PatchApprovalStateError
from core.execution_fabric.transactional_isolated_patch_applier import TransactionalIsolatedPatchApplier
from core.execution_fabric.isolated_copy_test_runner import IsolatedCopyTestRunner

router = APIRouter(prefix="/operator/patch-proposals", tags=["operator-patch-proposals"])

# Executions running in this process. Recovery reconciles only interrupted
# work: a live apply/test in this process must never be "recovered" under
# itself. A crash clears the registry with the process.
_ACTIVE_EXECUTIONS: set[str] = set()
_ACTIVE_LOCK = threading.Lock()
# Durable multi-process ownership: each process instance claims the
# execution row in the ledger (owner id + pid + heartbeat + lease expiry)
# before apply/tests/recover work. Another process sees a live lease and
# gets 409; an expired lease is only taken over by recover, which still
# reconciles from evidence and never invents success.
_INSTANCE_ID = uuid.uuid4().hex
_HEARTBEATS: dict[str, threading.Event] = {}

def _lease_seconds() -> float:
    try:
        return min(600.0, max(0.3, float(os.getenv("DGM_EXECUTION_LEASE_SECONDS", "30"))))
    except ValueError:
        return 30.0

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)

def _utc_text(moment: datetime) -> str:
    return moment.isoformat(timespec="microseconds").replace("+00:00", "Z")

def _lease_live(execution) -> bool:
    try:
        owner = execution["owner_id"]; expiry = execution["lease_expires_at_utc"]
    except (KeyError, IndexError):
        return False
    return bool(owner) and bool(expiry) and expiry > _utc_text(_utc_now())

def _claim_lease(db, proposal_id: str) -> None:
    now = _utc_now()
    db.execute(
        "UPDATE dgm_owner_patch_executions SET owner_id=?,owner_pid=?,heartbeat_at_utc=?,lease_expires_at_utc=? WHERE proposal_id=?",
        (_INSTANCE_ID, os.getpid(), _utc_text(now), _utc_text(now + timedelta(seconds=_lease_seconds())), proposal_id),
    )

def _start_heartbeat(proposal_id: str) -> None:
    stop = threading.Event()
    with _ACTIVE_LOCK:
        _HEARTBEATS[proposal_id] = stop
    def beat() -> None:
        interval = max(0.05, _lease_seconds() / 3.0)
        while not stop.wait(interval):
            try:
                now = _utc_now()
                with _connect() as db:
                    db.execute(
                        "UPDATE dgm_owner_patch_executions SET heartbeat_at_utc=?,lease_expires_at_utc=? WHERE proposal_id=? AND owner_id=?",
                        (_utc_text(now), _utc_text(now + timedelta(seconds=_lease_seconds())), proposal_id, _INSTANCE_ID),
                    )
            except Exception:
                pass  # lease expiry + evidence recovery is the honest fallback
    threading.Thread(target=beat, daemon=True, name=f"dgm-lease-{proposal_id[:8]}").start()

def _stop_heartbeat(proposal_id: str) -> None:
    with _ACTIVE_LOCK:
        stop = _HEARTBEATS.pop(proposal_id, None)
    if stop is not None:
        stop.set()

def _release_lease(proposal_id: str) -> None:
    _stop_heartbeat(proposal_id)
    try:
        with _connect() as db:
            db.execute(
                "UPDATE dgm_owner_patch_executions SET owner_id=NULL,owner_pid=NULL,heartbeat_at_utc=NULL,lease_expires_at_utc=NULL WHERE proposal_id=? AND owner_id=?",
                (proposal_id, _INSTANCE_ID),
            )
    except Exception:
        pass

def _mark_active(proposal_id: str) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE_EXECUTIONS.add(proposal_id)

def _unmark_active(proposal_id: str) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE_EXECUTIONS.discard(proposal_id)

def _is_active(proposal_id: str) -> bool:
    with _ACTIVE_LOCK:
        return proposal_id in _ACTIVE_EXECUTIONS

class ProposalCreate(BaseModel):
    project_id: str = Field(min_length=1, max_length=64)
    repository_id: str = Field(min_length=1, max_length=100)
    objective: str = Field(min_length=1, max_length=2000)
    allowed_paths: list[str] = Field(min_length=1, max_length=10)
    model_config = ConfigDict(extra="forbid")

class PatchTestsRequest(BaseModel):
    test_paths: list[str] = Field(min_length=1, max_length=12)
    model_config = ConfigDict(extra="forbid")

class OwnerConfirmation(BaseModel):
    proposal_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    base_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    context_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    model_config = ConfigDict(extra="forbid")

def _operator(request: Request) -> dict[str, Any]:
    principal = getattr(request.state, "dgm_principal", None)
    if not isinstance(principal, dict) or "operator" not in principal.get("scopes", ()) or not isinstance(principal.get("subject"), str) or not principal["subject"].strip():
        raise HTTPException(status_code=403, detail="Authenticated OPERATOR principal required.")
    return principal

def _database_path(create_parent: bool = True) -> Path:
    configured = os.getenv("DGM_OWNER_PATCH_DB_PATH")
    if configured:
        path = Path(configured).expanduser()
    else:
        from shared.config.settings import DB_PATH
        path = Path(DB_PATH).expanduser()
    if path.is_symlink() or path.parent.is_symlink():
        raise RuntimeError("proposal_database_symlink_denied")
    if create_parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    return path

def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(str(_database_path()), timeout=10.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=10000")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection

def _initialize() -> None:
    try:
        with _connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS dgm_owner_patch_proposals (
                proposal_id TEXT PRIMARY KEY, operator_id TEXT NOT NULL, project_id TEXT NOT NULL,
                repository_id TEXT NOT NULL, proposal_sha256 TEXT NOT NULL CHECK(length(proposal_sha256)=64),
                base_sha256 TEXT NOT NULL CHECK(length(base_sha256)=64), context_sha256 TEXT NOT NULL CHECK(length(context_sha256)=64),
                payload_json TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('PROPOSED','CONFIRMED')),
                approval_id TEXT, created_at_utc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                confirmed_at_utc TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS dgm_owner_patch_proposal_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                proposal_id TEXT NOT NULL REFERENCES dgm_owner_patch_proposals(proposal_id),
                actor_id TEXT NOT NULL, event_type TEXT NOT NULL,
                occurred_at_utc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                reason_code TEXT NOT NULL DEFAULT '')""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_dgm_owner_patch_proposal_owner ON dgm_owner_patch_proposals(operator_id, created_at_utc)")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_dgm_owner_patch_proposal_binding
                ON dgm_owner_patch_proposals(operator_id,project_id,repository_id,proposal_sha256,base_sha256,context_sha256)""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_dgm_owner_patch_proposal_events ON dgm_owner_patch_proposal_events(proposal_id, event_id)")
            db.execute("""CREATE TABLE IF NOT EXISTS dgm_owner_patch_executions (
                proposal_id TEXT PRIMARY KEY REFERENCES dgm_owner_patch_proposals(proposal_id),
                status TEXT NOT NULL,
                destination TEXT,
                evidence_directory TEXT,
                apply_result_json TEXT,
                test_result_json TEXT,
                created_at_utc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                updated_at_utc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_dgm_owner_patch_execution_status ON dgm_owner_patch_executions(status, updated_at_utc)")
            columns = {row[1] for row in db.execute("PRAGMA table_info(dgm_owner_patch_executions)")}
            for name, kind in (("owner_id", "TEXT"), ("owner_pid", "INTEGER"),
                               ("heartbeat_at_utc", "TEXT"), ("lease_expires_at_utc", "TEXT")):
                if name not in columns:
                    db.execute(f"ALTER TABLE dgm_owner_patch_executions ADD COLUMN {name} {kind}")

    except (OSError, sqlite3.Error, RuntimeError):
        raise HTTPException(status_code=503, detail="Proposal ledger unavailable; no operation was confirmed.") from None

def _allowlisted_projects() -> dict[str, dict[str, Any]]:
    raw = os.getenv("DGM_PATCH_PROJECT_ALLOWLIST", "")
    try:
        projects = json.loads(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=503, detail="Host project allowlist is not configured as valid JSON.") from None
    if not isinstance(projects, dict) or not projects:
        raise HTTPException(status_code=503, detail="Host project allowlist is empty or unavailable.")
    for project_id, config in projects.items():
        if not isinstance(project_id, str) or not isinstance(config, dict) or not isinstance(config.get("repository_id"), str) or not isinstance(config.get("repo_root"), str) or not isinstance(config.get("files"), list):
            raise HTTPException(status_code=503, detail="Host project allowlist entry is incomplete.")
    return projects

# Captured at import: must equal the applier's canonical context exactly,
# otherwise a confirmed approval can never be consumed by the applier.
_applier_context_sha256 = TransactionalIsolatedPatchApplier.context_sha256

def _context_sha256(project_id: str, repository_id: str, objective: str, source_hashes: dict[str, str]) -> str:
    return _applier_context_sha256(
        project_id=project_id, repository_id=repository_id, source_sha256=source_hashes)

def _audit(db: sqlite3.Connection, proposal_id: str, actor: str, event: str, reason: str = "") -> None:
    db.execute("INSERT INTO dgm_owner_patch_proposal_events(proposal_id,actor_id,event_type,reason_code) VALUES(?,?,?,?)", (proposal_id, actor, event, reason[:120]))

def _approval_store() -> ContentAddressedApprovalStore:
    return ContentAddressedApprovalStore(_database_path())


def _verified_payload(row) -> dict[str, Any]:
    """Refuse to serve/confirm a stored payload whose hashes no longer match."""
    try:
        payload = json.loads(row["payload_json"])
        diff = payload["diff"]; source = payload["source_sha256"]
        ok = (
            isinstance(payload, dict) and isinstance(diff, str) and isinstance(source, dict) and bool(source)
            and payload.get("status") == "proposed" and payload.get("read_only") is True
            and payload.get("applied") is False
            and payload.get("project_id") == row["project_id"]
            and payload.get("repository_id") == row["repository_id"]
            and hashlib.sha256(diff.encode("utf-8")).hexdigest() == row["proposal_sha256"]
            and payload.get("proposal_sha256") == row["proposal_sha256"]
            and payload.get("base_sha256") == row["base_sha256"]
            and hashlib.sha256(json.dumps(source, sort_keys=True, separators=(",", ":")).encode()).hexdigest() == row["base_sha256"]
            and _context_sha256(row["project_id"], row["repository_id"], "", source) == row["context_sha256"]
        )
    except Exception:
        ok = False
    if not ok:
        raise HTTPException(status_code=503, detail="Stored proposal payload failed integrity verification; refused.")
    return payload

def _connect_read_only() -> sqlite3.Connection:
    path = _database_path(create_parent=False)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Proposal not found.")
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10.0)
    connection.row_factory = sqlite3.Row
    return connection

def _approval_audit_read_only(approval_id: str, operator_id: str) -> list[dict[str, Any]]:
    try:
        with _connect_read_only() as db:
            owner = db.execute("SELECT operator_id FROM patch_approvals WHERE approval_id=?", (approval_id,)).fetchone()
            if owner is None or owner["operator_id"] != operator_id:
                return [{"status": "unavailable", "reason": "approval_audit_unavailable"}]
            rows = db.execute("SELECT event_type,actor_id,occurred_at_utc,reason_code FROM patch_approval_events WHERE approval_id=? ORDER BY event_id", (approval_id,)).fetchall()
            return [dict(r) for r in rows]
    except (sqlite3.Error, HTTPException):
        return [{"status": "unavailable", "reason": "approval_audit_unavailable"}]

REVIEW_OPERATOR_SUBJECT = "dgm-mat-operator-review"

def _owned_proposal(db: sqlite3.Connection, proposal_id: str, operator_id: str):
    # The loopback review page is André himself: it must see proposals created
    # by any of his local operator clients, not only its own client id.
    if operator_id == REVIEW_OPERATOR_SUBJECT:
        row = db.execute("SELECT * FROM dgm_owner_patch_proposals WHERE proposal_id=?", (proposal_id,)).fetchone()
    else:
        row = db.execute("SELECT * FROM dgm_owner_patch_proposals WHERE proposal_id=? AND operator_id=?", (proposal_id, operator_id)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Proposal not found.")
    return row

@router.post("", status_code=201)
def create_patch_proposal(body: ProposalCreate, request: Request):
    principal = _operator(request)
    projects = _allowlisted_projects()
    if body.project_id not in projects:
        raise HTTPException(status_code=403, detail="project_id is not present in the host allowlist.")
    host_entry = projects[body.project_id]
    if body.repository_id != host_entry["repository_id"]:
        raise HTTPException(status_code=409, detail="repository_id does not match the host allowlist.")
    try:
        engine = ReadOnlyPatchProposalEngine(projects, ollama_base_url=os.getenv("DGM_PATCH_OLLAMA_URL"), model=os.getenv("DGM_PATCH_OLLAMA_MODEL"))
        proposal = engine.propose(project_id=body.project_id, repository_id=body.repository_id, objective=body.objective, allowed_paths=body.allowed_paths)
    except PatchProposalBlocked as exc:
        raise HTTPException(status_code=422, detail=str(exc)[:240]) from None
    except Exception as exc:
        raise HTTPException(status_code=503, detail={"status": "unavailable", "reason": type(exc).__name__}) from None
    if proposal.status != "proposed" or not proposal.diff or not proposal.proposal_sha256 or not proposal.base_sha256:
        raise HTTPException(status_code=503, detail={"status": "unavailable", "reason": proposal.reason or "proposal_engine_did_not_return_a_valid_proposal", "read_only": True, "saved": False})
    payload = proposal.to_dict()
    context_hash = _context_sha256(body.project_id, body.repository_id, body.objective, proposal.source_sha256)
    proposal_id = "patch-proposal-" + uuid.uuid4().hex
    _initialize()
    try:
        with _connect() as db:
            duplicate = db.execute("""SELECT proposal_id FROM dgm_owner_patch_proposals
                WHERE operator_id=? AND project_id=? AND repository_id=?
                AND proposal_sha256=? AND base_sha256=? AND context_sha256=?""",
                (principal["subject"], body.project_id, body.repository_id,
                 proposal.proposal_sha256, proposal.base_sha256, context_hash)).fetchone()
            if duplicate is not None:
                _audit(db, duplicate["proposal_id"], principal["subject"], "PROPOSAL_REPLAY_REJECTED", "duplicate_binding")
                db.commit()
                raise HTTPException(status_code=409, detail="Equivalent proposal already exists; duplicate request refused.")
            db.execute("""INSERT INTO dgm_owner_patch_proposals
                (proposal_id,operator_id,project_id,repository_id,proposal_sha256,base_sha256,context_sha256,payload_json,status)
                VALUES(?,?,?,?,?,?,?,?, 'PROPOSED')""",
                (proposal_id, principal["subject"], body.project_id, body.repository_id, proposal.proposal_sha256, proposal.base_sha256, context_hash, json.dumps(payload, ensure_ascii=False, sort_keys=True)))
            _audit(db, proposal_id, principal["subject"], "PROPOSAL_SAVED")
    except HTTPException:
        raise
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Equivalent proposal already exists; duplicate request refused.") from None
    except (OSError, sqlite3.Error):
        raise HTTPException(status_code=503, detail="Proposal could not be durably saved; no confirmation was created.") from None
    return {"proposal_id": proposal_id, "status": "PROPOSED", "proposal_sha256": proposal.proposal_sha256, "base_sha256": proposal.base_sha256, "context_sha256": context_hash, "proposal": payload, "saved": True, "read_only": True, "applied": False}


@router.get("")
def list_patch_proposals(request: Request, limit: int = 50):
    """List recent proposals belonging only to the authenticated local operator."""
    principal = _operator(request)
    if not 1 <= limit <= 100:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 100.")
    if not _database_path(create_parent=False).is_file():
        return {"proposals": [], "count": 0}
    try:
        with _connect_read_only() as db:
            if principal["subject"] == REVIEW_OPERATOR_SUBJECT:
                rows = db.execute(
                    "SELECT * FROM dgm_owner_patch_proposals ORDER BY created_at_utc DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = db.execute(
                    """SELECT * FROM dgm_owner_patch_proposals
                       WHERE operator_id=? ORDER BY created_at_utc DESC LIMIT ?""",
                    (principal["subject"], limit),
                ).fetchall()
            items = []
            for row in rows:
                try:
                    payload = _verified_payload(row)
                    integrity_ok = True
                except HTTPException:
                    payload = {}
                    integrity_ok = False
                events = db.execute(
                    "SELECT event_type FROM dgm_owner_patch_proposal_events WHERE proposal_id=? ORDER BY event_id",
                    (row["proposal_id"],),
                ).fetchall()
                try:
                    execution = db.execute(
                        "SELECT status FROM dgm_owner_patch_executions WHERE proposal_id=?",
                        (row["proposal_id"],),
                    ).fetchone()
                except sqlite3.Error:
                    execution = None
                rejected = any(event["event_type"] == "OWNER_REJECTED" for event in events)
                items.append({
                    "proposal_id": row["proposal_id"],
                    "status": "REJECTED" if rejected else row["status"],
                    "project_id": row["project_id"],
                    "objective": str(payload.get("objective") or "Objetivo não indicado")[:500] if integrity_ok else "Proposta com integridade falhada — não autorizar",
                    "integrity_ok": integrity_ok,
                    "files": sorted(payload.get("source_sha256", {}).keys())[:20],
                    "created_at_utc": row["created_at_utc"],
                    "execution_status": execution["status"] if execution else None,
                })
    except HTTPException:
        raise
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="Proposal ledger unavailable.") from None
    return {"proposals": items, "count": len(items)}

@router.get("/{proposal_id}")
def get_patch_proposal(proposal_id: str, request: Request):
    principal = _operator(request)
    try:
        with _connect_read_only() as db:
            row = _owned_proposal(db, proposal_id, principal["subject"])
            events = db.execute("SELECT actor_id,event_type,occurred_at_utc,reason_code FROM dgm_owner_patch_proposal_events WHERE proposal_id=? ORDER BY event_id", (proposal_id,)).fetchall()
            try:
                execution = db.execute("SELECT * FROM dgm_owner_patch_executions WHERE proposal_id=?", (proposal_id,)).fetchone()
            except sqlite3.Error:
                execution = None
    except HTTPException:
        raise
    except sqlite3.Error:
        raise HTTPException(status_code=404, detail="Proposal not found.") from None
    payload = _verified_payload(row)
    rejected = any(event["event_type"] == "OWNER_REJECTED" for event in events)
    approval_audit = _approval_audit_read_only(row["approval_id"], row["operator_id"]) if row["approval_id"] else []
    try:
        project = _allowlisted_projects().get(row["project_id"], {})
        available_test_paths = [p for p in project.get("test_files", []) if isinstance(p, str) and p in payload.get("source_sha256", {})][:20]
    except HTTPException:
        available_test_paths = []
    execution_data = dict(execution) if execution is not None else None
    if execution_data:
        for key in ("apply_result_json", "test_result_json"):
            raw = execution_data.pop(key, None)
            execution_data[key.removesuffix("_json")] = json.loads(raw) if raw else None
    applied = bool(execution_data and execution_data.get("status") in {"APPLIED", "TESTING", "TEST_PASSED", "TEST_FAILED", "TEST_UNAVAILABLE"})
    return {"proposal_id": row["proposal_id"], "status": "REJECTED" if rejected else row["status"], "proposal_sha256": row["proposal_sha256"], "base_sha256": row["base_sha256"], "context_sha256": row["context_sha256"], "proposal": payload, "approval_id": row["approval_id"], "audit": [dict(event) for event in events], "approval_audit": approval_audit, "execution": execution_data, "applied": applied, "execution_started": execution_data is not None, "available_test_paths": available_test_paths}

@router.get("/{proposal_id}/audit")
def get_patch_proposal_audit(proposal_id: str, request: Request):
    result = get_patch_proposal(proposal_id, request)
    return {"proposal_id": proposal_id, "audit": result["audit"], "approval_audit": result["approval_audit"]}


@router.post("/{proposal_id}/reject")
def reject_patch_proposal(proposal_id: str, request: Request):
    """Persist an explicit owner rejection; a rejected proposal can never be confirmed."""
    principal = _operator(request)
    _initialize()
    try:
        with _connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = _owned_proposal(db, proposal_id, principal["subject"])
            if row["status"] != "PROPOSED":
                raise HTTPException(status_code=409, detail="Only a pending proposal can be rejected.")
            existing = db.execute(
                "SELECT 1 FROM dgm_owner_patch_proposal_events WHERE proposal_id=? AND event_type='OWNER_REJECTED' LIMIT 1",
                (proposal_id,),
            ).fetchone()
            if existing:
                raise HTTPException(status_code=409, detail="Proposal was already rejected.")
            _audit(db, proposal_id, principal["subject"], "OWNER_REJECTED", "explicit_owner_decision")
            db.commit()
    except HTTPException:
        raise
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="Rejection could not be durably recorded.") from None
    return {"proposal_id": proposal_id, "status": "REJECTED", "rejected": True, "applied": False}

@router.post("/{proposal_id}/confirm", status_code=201)
def confirm_patch_proposal(proposal_id: str, body: OwnerConfirmation, request: Request):
    principal = _operator(request)
    _initialize()
    try:
        with _connect() as db:
            row = _owned_proposal(db, proposal_id, principal["subject"])
            rejected = db.execute(
                "SELECT 1 FROM dgm_owner_patch_proposal_events WHERE proposal_id=? AND event_type='OWNER_REJECTED' LIMIT 1",
                (proposal_id,),
            ).fetchone()
            if rejected:
                _audit(db, proposal_id, principal["subject"], "CONFIRM_REJECTED", "owner_rejected")
                db.commit()
                raise HTTPException(status_code=409, detail="Owner rejected this proposal; confirmation is permanently refused.")
            if row["status"] != "PROPOSED":
                _audit(db, proposal_id, principal["subject"], "CONFIRM_REJECTED", "replay")
                db.commit()
                raise HTTPException(status_code=409, detail="Proposal is no longer pending; replay refused.")
            expected = (row["proposal_sha256"], row["base_sha256"], row["context_sha256"])
            supplied = (body.proposal_sha256, body.base_sha256, body.context_sha256)
            if supplied != expected:
                _audit(db, proposal_id, principal["subject"], "CONFIRM_REJECTED", "hash_mismatch")
                db.commit()
                raise HTTPException(status_code=409, detail="Exact proposal/base/context hash mismatch.")
            try:
                _verified_payload(row)
            except HTTPException:
                _audit(db, proposal_id, principal["subject"], "CONFIRM_REJECTED", "payload_integrity")
                db.commit()
                raise HTTPException(status_code=409, detail="Stored proposal payload failed integrity verification; confirmation refused.") from None
            try:
                approval = _approval_store().create(principal={**principal, "subject": row["operator_id"]}, proposal_sha256=expected[0], base_sha256=expected[1], context_sha256=expected[2], project_id=row["project_id"], repository_identity=row["repository_id"])
            except PatchApprovalAuthorizationError:
                raise HTTPException(status_code=403, detail="Authenticated OPERATOR approval required.") from None
            except PatchApprovalStateError:
                raise HTTPException(status_code=409, detail="An equivalent pending approval already exists; replay refused.") from None
            except PatchApprovalError:
                raise HTTPException(status_code=503, detail="Approval could not be durably recorded.") from None
            changed = db.execute("""UPDATE dgm_owner_patch_proposals
                SET status='CONFIRMED',approval_id=?,confirmed_at_utc=strftime('%Y-%m-%dT%H:%M:%fZ','now')
                WHERE proposal_id=? AND operator_id=? AND status='PROPOSED'""", (approval.approval_id, proposal_id, row["operator_id"])).rowcount
            if changed != 1:
                try:
                    _approval_store().revoke(approval.approval_id, principal={**principal, "subject": row["operator_id"]})
                except Exception:
                    pass
                raise HTTPException(status_code=409, detail="Proposal state changed during confirmation; replay refused.")
            _audit(db, proposal_id, principal["subject"], "OWNER_CONFIRMED")
    except HTTPException:
        raise
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="Proposal confirmation ledger unavailable.") from None
    return {"proposal_id": proposal_id, "status": "CONFIRMED", "approval_id": approval.approval_id, "approval_status": approval.status, "confirmed_hashes": {"proposal_sha256": approval.proposal_sha256, "base_sha256": approval.base_sha256, "context_sha256": approval.context_sha256}, "applied": False, "execution_started": False}


def _strict_allowlisted_directory(value: str) -> Path:
    raw = Path(value).expanduser()
    if not raw.is_absolute():
        raw = Path.cwd() / raw
    cursor = Path(raw.anchor)
    for part in raw.parts[1:]:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError("symlink_component")
    return raw.resolve(strict=True)


def _execution_roots(project: dict[str, Any], source_root: str) -> tuple[Path, Path]:
    destination_value = project.get("destination_root")
    evidence_value = project.get("evidence_root")
    if not isinstance(destination_value, str) or not isinstance(evidence_value, str):
        raise HTTPException(status_code=503, detail="Destination/evidence roots are not configured in the host allowlist.")
    try:
        destination_root = _strict_allowlisted_directory(destination_value)
        evidence_root = _strict_allowlisted_directory(evidence_value)
        source = _strict_allowlisted_directory(source_root)
        if not destination_root.is_dir() or not evidence_root.is_dir() or not source.is_dir():
            raise ValueError("not_directory")
        if destination_root == evidence_root or destination_root in evidence_root.parents or evidence_root in destination_root.parents:
            raise ValueError("roots_overlap")
        if destination_root == source or destination_root in source.parents or source in destination_root.parents:
            raise ValueError("destination_overlaps_source")
        if evidence_root == source or evidence_root in source.parents or source in evidence_root.parents:
            raise ValueError("evidence_overlaps_source")
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(status_code=503, detail="Host destination/evidence roots are invalid, overlapping or unavailable.") from None
    return destination_root, evidence_root


def _execution_read(db: sqlite3.Connection, proposal_id: str):
    return db.execute("SELECT * FROM dgm_owner_patch_executions WHERE proposal_id=?", (proposal_id,)).fetchone()


def _expire_approval_for_reconfirmation(db: sqlite3.Connection, row, actor: str) -> bool:
    approval_id = row["approval_id"]
    if not approval_id:
        return False
    approval = db.execute("SELECT status,expires_at_utc,operator_id FROM patch_approvals WHERE approval_id=?", (approval_id,)).fetchone()
    if approval is None or approval["operator_id"] != actor:
        return False
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    expired = approval["status"] == "EXPIRED" or (
        approval["status"] == "PENDING" and approval["expires_at_utc"] <= now
    )
    if not expired:
        return False
    if approval["status"] == "PENDING":
        db.execute("UPDATE patch_approvals SET status='EXPIRED' WHERE approval_id=? AND status='PENDING'", (approval_id,))
        db.execute(
            "INSERT INTO patch_approval_events(approval_id,event_type,actor_id,occurred_at_utc,reason_code) VALUES(?,?,?,?,?)",
            (approval_id, "EXPIRED", actor, now, "expired_before_apply"),
        )
    db.execute(
        "UPDATE dgm_owner_patch_proposals SET status='PROPOSED',approval_id=NULL,confirmed_at_utc=NULL WHERE proposal_id=? AND status='CONFIRMED'",
        (row["proposal_id"],),
    )
    _audit(db, row["proposal_id"], actor, "APPROVAL_EXPIRED_RECONFIRM_REQUIRED", "new_owner_confirmation_required")
    return True


@router.post("/{proposal_id}/apply")
def apply_confirmed_patch(proposal_id: str, request: Request):
    principal = _operator(request)
    projects = _allowlisted_projects()
    _initialize()
    try:
        with _connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = _owned_proposal(db, proposal_id, principal["subject"])
            if row["status"] != "CONFIRMED" or not row["approval_id"]:
                raise HTTPException(status_code=409, detail="A current owner confirmation is required before applying.")
            if _expire_approval_for_reconfirmation(db, row, row["operator_id"]):
                db.commit()
                raise HTTPException(status_code=409, detail="The 300-second owner confirmation expired. Confirm the exact hashes again; the old approval was not reused.")
            existing_execution = _execution_read(db, proposal_id)
            if existing_execution is not None:
                if existing_execution["status"] != "REJECTED":
                    raise HTTPException(status_code=409, detail="An execution attempt already exists; replay/concurrent request refused.")
                # Rejected before consumption: the approval is still pending
                # and no copy/evidence was created, so a corrected retry
                # (e.g. source base restored) must not be a dead end.
                db.execute("DELETE FROM dgm_owner_patch_executions WHERE proposal_id=? AND status='REJECTED'", (proposal_id,))
                _audit(db, proposal_id, principal["subject"], "PATCH_APPLY_RETRY_AFTER_REJECTION")
            payload = _verified_payload(row)
            project = projects.get(row["project_id"])
            if not isinstance(project, dict) or project.get("repository_id") != row["repository_id"]:
                raise HTTPException(status_code=403, detail="Project/repository is no longer host-allowlisted.")
            destination_root, evidence_root = _execution_roots(project, project["repo_root"])
            destination = destination_root / proposal_id
            evidence = evidence_root / proposal_id
            if destination.exists() or destination.is_symlink() or evidence.exists() or evidence.is_symlink():
                raise HTTPException(status_code=409, detail="Destination/evidence already exists; no overwrite is permitted.")
            db.execute(
                "INSERT INTO dgm_owner_patch_executions(proposal_id,status,destination,evidence_directory) VALUES(?,?,?,?)",
                (proposal_id, "APPLYING", str(destination), str(evidence)),
            )
            _claim_lease(db, proposal_id)
            _audit(db, proposal_id, principal["subject"], "PATCH_APPLY_STARTED")
            db.commit()
            _mark_active(proposal_id)
            _start_heartbeat(proposal_id)
    except HTTPException:
        raise
    except (OSError, sqlite3.Error):
        raise HTTPException(status_code=503, detail="Execution ledger unavailable; application did not start.") from None

    try:
        result = TransactionalIsolatedPatchApplier().apply(
            approval_store=_approval_store(), approval_id=row["approval_id"], principal={**principal, "subject": row["operator_id"]},
            proposal=payload, project_id=row["project_id"], repository_id=row["repository_id"],
            source_root=project["repo_root"], allowed_paths=list(payload["source_sha256"]),
            project_allowlist=projects, destination=destination, evidence_directory=evidence,
        )
        result_data = asdict(result)
    except Exception as exc:
        # Unexpected applier failure: consumption state is unknown here;
        # read it back instead of claiming the approval was not consumed.
        consumed: bool | None = None
        try:
            with _connect_read_only() as db:
                state = db.execute("SELECT status FROM patch_approvals WHERE approval_id=?", (row["approval_id"],)).fetchone()
            if state is not None:
                consumed = state["status"] == "CONSUMED"
        except Exception:
            consumed = None
        result_data = {
            "status": "apply_unexpected_error", "approval_id": row["approval_id"],
            "approval_consumed": consumed, "destination": str(destination),
            "evidence_directory": str(evidence), "changed_files": [],
            "before_sha256": {}, "after_sha256": {},
            "error_code": type(exc).__name__, "rollback_verified": None,
        }
    status = result_data.get("status")
    if status == "applied_to_isolated_copy":
        execution_status = "APPLIED"
    elif result_data.get("rollback_verified") is True:
        execution_status = "ROLLED_BACK"
    elif result_data.get("rollback_verified") is False:
        execution_status = "ROLLBACK_FAILED"
    elif status == "approval_consumed_interrupted_recovery_required":
        execution_status = "RECOVERY_REQUIRED"
    elif status == "rejected_before_consumption":
        execution_status = "REJECTED"
    else:
        execution_status = "APPLY_FAILED"
    try:
        with _connect() as db:
            changed = db.execute(
                "UPDATE dgm_owner_patch_executions SET status=?,apply_result_json=?,owner_id=NULL,owner_pid=NULL,heartbeat_at_utc=NULL,lease_expires_at_utc=NULL,updated_at_utc=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE proposal_id=? AND status='APPLYING' AND owner_id=?",
                (execution_status, json.dumps(result_data, ensure_ascii=False, sort_keys=True), proposal_id, _INSTANCE_ID),
            ).rowcount
            if changed != 1:
                _unmark_active(proposal_id); _stop_heartbeat(proposal_id)
                raise HTTPException(status_code=503, detail="Execution state changed during apply; inspect evidence via recover before retrying.")
            _audit(db, proposal_id, principal["subject"], "PATCH_APPLY_" + execution_status, str(result_data.get("error_code") or ""))
            approval_state = db.execute("SELECT status FROM patch_approvals WHERE approval_id=?", (row["approval_id"],)).fetchone()
            if status == "rejected_before_consumption" and approval_state is not None and approval_state["status"] == "EXPIRED":
                db.execute("DELETE FROM dgm_owner_patch_executions WHERE proposal_id=? AND status='REJECTED'", (proposal_id,))
                db.execute("UPDATE dgm_owner_patch_proposals SET status='PROPOSED',approval_id=NULL,confirmed_at_utc=NULL WHERE proposal_id=?", (proposal_id,))
                _audit(db, proposal_id, principal["subject"], "APPROVAL_EXPIRED_RECONFIRM_REQUIRED", "expiry_race")
    except sqlite3.Error:
        _unmark_active(proposal_id); _stop_heartbeat(proposal_id)
        raise HTTPException(status_code=503, detail="Apply result could not be durably recorded; inspect the applier evidence before retrying.")
    _unmark_active(proposal_id); _stop_heartbeat(proposal_id)
    if execution_status == "APPLIED":
        return {"proposal_id": proposal_id, "status": execution_status, "apply_result": result_data, "tests_started": False}
    code = 409 if execution_status == "REJECTED" else 503
    raise HTTPException(status_code=code, detail={"status": execution_status, "apply_result": result_data})


@router.post("/{proposal_id}/tests")
def run_patch_tests(proposal_id: str, body: PatchTestsRequest, request: Request):
    principal = _operator(request)
    projects = _allowlisted_projects()
    _initialize()
    try:
        with _connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = _owned_proposal(db, proposal_id, principal["subject"])
            project = projects.get(row["project_id"])
            if not isinstance(project, dict) or project.get("repository_id") != row["repository_id"]:
                raise HTTPException(status_code=403, detail="Project/repository is no longer host-allowlisted.")
            allowed_tests = project.get("test_files")
            if not isinstance(allowed_tests, list) or not allowed_tests:
                raise HTTPException(status_code=503, detail="Test-file allowlist is not configured.")
            selected = body.test_paths
            if len(set(selected)) != len(selected) or any(path not in allowed_tests for path in selected):
                raise HTTPException(status_code=403, detail="Requested tests exceed the host test-file allowlist.")
            execution = _execution_read(db, proposal_id)
            if execution is not None and _lease_live(execution) and execution["owner_id"] != _INSTANCE_ID:
                raise HTTPException(status_code=409, detail="Execution is owned by another live process; retry after it finishes.")
            if execution is None or execution["status"] not in {"APPLIED", "TEST_UNAVAILABLE"} or not execution["apply_result_json"]:
                raise HTTPException(status_code=409, detail="Tests require an applied copy or retryable TEST_UNAVAILABLE result.")
            retrying_unavailable = execution["status"] == "TEST_UNAVAILABLE"
            apply_result = json.loads(execution["apply_result_json"])
            payload = _verified_payload(row)
            if any(path not in payload["source_sha256"] for path in selected):
                raise HTTPException(status_code=403, detail="Every selected test must be part of the verified applied-copy manifest.")
            try:
                bound_destination, bound_evidence, bound_source = _bound_execution_paths(project, proposal_id, execution)
                applied_manifest = _read_execution_json(bound_evidence / "manifest.json")
                verified_apply = _verify_applied_manifest(row, project, execution, applied_manifest)
                if verified_apply["after_sha256"] != apply_result.get("after_sha256"):
                    raise ValueError("execution_apply_hashes_disagree")
            except Exception as exc:
                raise HTTPException(status_code=409, detail={"status": "TEST_RECOVERY_REQUIRED", "reason": type(exc).__name__}) from None
            changed = db.execute(
                "UPDATE dgm_owner_patch_executions SET status='TESTING',updated_at_utc=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE proposal_id=? AND status=?",
                (proposal_id, execution["status"]),
            ).rowcount
            if changed == 1:
                _claim_lease(db, proposal_id)
            if changed != 1:
                raise HTTPException(status_code=409, detail="A test run already exists or another request claimed it.")
            _audit(db, proposal_id, principal["subject"], "PATCH_TESTS_RETRY_STARTED" if retrying_unavailable else "PATCH_TESTS_STARTED", ",".join(selected))
            db.commit()
            _mark_active(proposal_id)
            _start_heartbeat(proposal_id)
    except HTTPException:
        raise
    except (OSError, sqlite3.Error):
        raise HTTPException(status_code=503, detail="Test execution ledger unavailable; tests did not start.") from None

    try:
        runner = IsolatedCopyTestRunner(timeout_seconds=int(project.get("test_timeout_seconds", 120)))
        # A recovered run may already have persisted a result file that was
        # not adopted; never overwrite evidence, pick the first free name.
        result_filename = None
        for attempt in range(0, 101):
            candidate = "test-run-result.json" if attempt == 0 else f"test-run-result-retry-{attempt}.json"
            candidate_path = bound_evidence / candidate
            if not candidate_path.exists() and not candidate_path.is_symlink():
                result_filename = candidate
                break
        if result_filename is None:
            raise RuntimeError("test_result_retry_budget_exhausted")
        result = runner.run(
            bound_evidence, selected,
            expected_proposal_sha256=row["proposal_sha256"],
            expected_file_sha256=apply_result["after_sha256"],
            expected_source_root=bound_source,
            expected_destination=bound_destination,
            result_filename=result_filename,
        )
        result_data = asdict(result)
    except Exception as exc:
        result_data = {
            "status": "runner_unavailable", "proposal_sha256": row["proposal_sha256"],
            "copy_sha256": "", "post_run_copy_sha256": None, "test_paths": selected,
            "exit_code": None, "stdout": "", "stderr": "",
            "output_truncated": False, "duration_ms": 0,
            "network_isolation": "not_proven", "result_file": None,
            "error_code": type(exc).__name__,
        }
    if result_data.get("status") == "passed":
        final_status = "TEST_PASSED"
    elif result_data.get("status") == "failed":
        final_status = "TEST_FAILED"
    else:
        final_status = "TEST_UNAVAILABLE"
    try:
        with _connect() as db:
            changed = db.execute(
                "UPDATE dgm_owner_patch_executions SET status=?,test_result_json=?,owner_id=NULL,owner_pid=NULL,heartbeat_at_utc=NULL,lease_expires_at_utc=NULL,updated_at_utc=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE proposal_id=? AND status='TESTING' AND owner_id=?",
                (final_status, json.dumps(result_data, ensure_ascii=False, sort_keys=True), proposal_id, _INSTANCE_ID),
            ).rowcount
            if changed != 1:
                _unmark_active(proposal_id); _stop_heartbeat(proposal_id)
                raise HTTPException(status_code=503, detail="Execution state changed during tests; inspect evidence via recover before retrying.")
            _audit(db, proposal_id, principal["subject"], "PATCH_" + final_status, str(result_data.get("error_code") or ""))
    except sqlite3.Error:
        _unmark_active(proposal_id); _stop_heartbeat(proposal_id)
        raise HTTPException(status_code=503, detail="Test result could not be durably recorded; do not infer success.")
    _unmark_active(proposal_id); _stop_heartbeat(proposal_id)
    return {"proposal_id": proposal_id, "status": final_status, "test_result": result_data}


@router.get("/{proposal_id}/execution")
def get_patch_execution(proposal_id: str, request: Request):
    principal = _operator(request)
    try:
        with _connect_read_only() as db:
            row = _owned_proposal(db, proposal_id, principal["subject"])
            try:
                execution = _execution_read(db, proposal_id)
            except sqlite3.Error:
                execution = None  # ledger predates the executions table
    except HTTPException:
        raise
    except sqlite3.Error:
        raise HTTPException(status_code=404, detail="Execution not found.") from None
    if execution is None:
        return {"proposal_id": proposal_id, "status": "NOT_STARTED", "apply_result": None, "test_result": None}
    keys = execution.keys()
    return {
        "proposal_id": proposal_id, "status": execution["status"],
        "owner_id": execution["owner_id"] if "owner_id" in keys else None,
        "owner_pid": execution["owner_pid"] if "owner_pid" in keys else None,
        "heartbeat_at_utc": execution["heartbeat_at_utc"] if "heartbeat_at_utc" in keys else None,
        "lease_expires_at_utc": execution["lease_expires_at_utc"] if "lease_expires_at_utc" in keys else None,
        "destination": execution["destination"], "evidence_directory": execution["evidence_directory"],
        "apply_result": json.loads(execution["apply_result_json"]) if execution["apply_result_json"] else None,
        "test_result": json.loads(execution["test_result_json"]) if execution["test_result_json"] else None,
    }



def _read_execution_json(path: Path, *, maximum: int = 262144) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("evidence_file_missing_or_symlink")
    raw = path.read_bytes()
    if len(raw) > maximum:
        raise ValueError("evidence_file_too_large")
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("evidence_json_shape_invalid")
    return value


def _bound_execution_paths(project: dict[str, Any], proposal_id: str, execution) -> tuple[Path, Path, Path]:
    destination_root, evidence_root = _execution_roots(project, project["repo_root"])
    destination = destination_root / proposal_id
    evidence = evidence_root / proposal_id
    if Path(execution["destination"]) != destination or Path(execution["evidence_directory"]) != evidence:
        raise ValueError("execution_paths_not_host_allowlisted")
    if destination.is_symlink() or evidence.is_symlink():
        raise ValueError("execution_path_symlink")
    return destination, evidence, Path(project["repo_root"]).resolve(strict=True)


def _verify_recovery_manifest_binding(row, project: dict[str, Any], execution, manifest: dict[str, Any]) -> tuple[Path, Path, Path]:
    destination, evidence, source = _bound_execution_paths(project, row["proposal_id"], execution)
    with _connect_read_only() as approval_db:
        approval = approval_db.execute(
            "SELECT proposal_sha256,base_sha256,context_sha256,project_id,repository_identity,operator_id,status FROM patch_approvals WHERE approval_id=?",
            (row["approval_id"],),
        ).fetchone()
    if (
        approval is None or approval["status"] != "CONSUMED"
        or approval["proposal_sha256"] != row["proposal_sha256"]
        or approval["base_sha256"] != row["base_sha256"]
        or approval["context_sha256"] != row["context_sha256"]
        or approval["project_id"] != row["project_id"]
        or approval["repository_identity"] != row["repository_id"]
        or approval["operator_id"] != row["operator_id"]
    ):
        raise ValueError("approval_consumption_ledger_not_verified")
    payload = _verified_payload(row)
    expected_hashes = payload.get("source_sha256")
    files = manifest.get("files")
    if (
        manifest.get("schema_version") != 1
        or manifest.get("approval_consumed") is not True
        or manifest.get("approval_id") != row["approval_id"]
        or manifest.get("proposal_sha256") != row["proposal_sha256"]
        or manifest.get("base_sha256") != row["base_sha256"]
        or manifest.get("context_sha256") != row["context_sha256"]
        or manifest.get("project_id") != row["project_id"]
        or manifest.get("repository_id") != row["repository_id"]
        or Path(manifest.get("source_root", "")).resolve(strict=True) != source
        or Path(manifest.get("destination", "")).resolve(strict=False) != destination
        or not isinstance(expected_hashes, dict)
        or not isinstance(files, dict) or set(files) != set(expected_hashes)
    ):
        raise ValueError("recovery_manifest_binding_mismatch")
    for relative, expected in expected_hashes.items():
        item = files.get(relative)
        if not isinstance(item, dict) or item.get("before_sha256") != expected or item.get("backup") != "backup/" + relative:
            raise ValueError("recovery_manifest_file_binding_mismatch")
        original = source
        for part in Path(relative).parts:
            original = original / part
            if original.is_symlink():
                raise ValueError("original_source_symlink")
        if not original.is_file() or hashlib.sha256(original.read_bytes()).hexdigest() != expected:
            raise ValueError("original_checkout_hash_changed")
    return destination, evidence, source


def _verify_applied_manifest(row, project: dict[str, Any], execution, manifest: dict[str, Any]) -> dict[str, Any]:
    destination, evidence, source = _verify_recovery_manifest_binding(row, project, execution, manifest)
    if manifest.get("status") != "APPLIED":
        raise ValueError("applied_manifest_status_invalid")
    final_hashes = manifest.get("final_sha256")
    files = manifest.get("files")
    if not isinstance(final_hashes, dict) or set(final_hashes) != set(files):
        raise ValueError("applied_manifest_hashes_missing")
    allowed_tests = project.get("test_files")
    if not isinstance(allowed_tests, list):
        raise ValueError("test_allowlist_missing")
    selected = [p for p in allowed_tests if isinstance(p, str) and p in final_hashes]
    if not selected:
        raise ValueError("no_allowlisted_test_in_applied_manifest")
    _, _, _, _, normalized, _, copy_sha = IsolatedCopyTestRunner()._load_copy(
        evidence, [selected[0]], row["proposal_sha256"], final_hashes, source, destination,
    )
    if normalized != final_hashes:
        raise ValueError("applied_manifest_file_set_mismatch")
    before = {}
    for relative, item in files.items():
        if not isinstance(item, dict) or item.get("backup_complete") is not True:
            raise ValueError("applied_backup_incomplete")
        before[relative] = item.get("before_sha256")
    return {
        "status": "applied_to_isolated_copy", "approval_id": row["approval_id"],
        "approval_consumed": True, "destination": str(destination),
        "evidence_directory": str(evidence), "changed_files": manifest.get("changed_files", []),
        "before_sha256": before, "after_sha256": dict(final_hashes),
        "error_code": None, "rollback_verified": None, "copy_sha256": copy_sha,
    }


def _verify_rollback_manifest(row, project: dict[str, Any], execution, manifest: dict[str, Any]) -> dict[str, Any]:
    destination, evidence, source = _verify_recovery_manifest_binding(row, project, execution, manifest)
    if (
        manifest.get("status") != "ROLLED_BACK"
        or manifest.get("rollback") != {"attempted": True, "verified": True}
        or not destination.is_dir()
    ):
        raise ValueError("rollback_manifest_binding_mismatch")
    identity = manifest.get("destination_identity")
    current = destination.stat()
    if not isinstance(identity, dict) or identity.get("device") != current.st_dev or identity.get("inode") != current.st_ino:
        raise ValueError("rollback_destination_identity_mismatch")
    files = manifest["files"]
    for relative, item in files.items():
        if item.get("backup_complete") is not True:
            raise ValueError("rollback_backup_incomplete")
        before = item.get("before_sha256")
        for path in (evidence / item["backup"], destination / relative, source / relative):
            if path.is_symlink() or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != before:
                raise ValueError("rollback_hash_not_verified")
    return {
        "status": "approval_consumed_apply_failed", "approval_id": row["approval_id"],
        "approval_consumed": True, "destination": str(destination),
        "evidence_directory": str(evidence), "changed_files": [],
        "before_sha256": {p: item["before_sha256"] for p, item in files.items()},
        "after_sha256": {}, "error_code": manifest.get("error_code") or "recovered_rollback",
        "rollback_verified": True,
    }


def _verified_runner_result(row, project: dict[str, Any], execution, manifest: dict[str, Any], result_path: Path) -> dict[str, Any]:
    destination, evidence, source = _bound_execution_paths(project, row["proposal_id"], execution)
    result = _read_execution_json(result_path, maximum=65536)
    try:
        result_path.resolve(strict=True).relative_to(evidence.resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        raise ValueError("runner_result_outside_evidence") from None
    if (
        result.get("proposal_sha256") != row["proposal_sha256"]
        or result.get("result_file") != str(result_path)
        or result.get("status") not in {"passed", "failed", "timed_out", "runner_error", "network_isolation_unavailable", "refused"}
        or not isinstance(result.get("test_paths"), list) or not result["test_paths"]
    ):
        raise ValueError("runner_result_binding_invalid")
    apply_result = _verify_applied_manifest(row, project, execution, manifest)
    test_paths = result["test_paths"]
    if any(path not in project.get("test_files", []) for path in test_paths):
        raise ValueError("runner_result_test_allowlist_mismatch")
    _, _, _, _, _, _, copy_sha = IsolatedCopyTestRunner()._load_copy(
        evidence, test_paths, row["proposal_sha256"], apply_result["after_sha256"], source, destination,
    )
    if result.get("copy_sha256") != copy_sha:
        raise ValueError("runner_result_copy_hash_unverified")
    if result["status"] in {"passed", "failed", "timed_out"} and result.get("post_run_copy_sha256") != copy_sha:
        raise ValueError("runner_result_post_run_copy_hash_unverified")
    if result["status"] in {"runner_error", "network_isolation_unavailable", "refused"} and result.get("post_run_copy_sha256") not in {None, copy_sha}:
        raise ValueError("runner_result_post_run_copy_hash_invalid")
    if result["status"] in {"passed", "failed", "timed_out"} and not str(result.get("network_isolation", "")).startswith("linux_bwrap_"):
        raise ValueError("runner_network_isolation_not_proven")
    return result


def _approval_consumed_state(row) -> bool | None:
    try:
        with _connect_read_only() as db:
            state = db.execute(
                "SELECT status FROM patch_approvals WHERE approval_id=?", (row["approval_id"],)
            ).fetchone()
    except Exception:
        return None
    if state is None:
        return None
    return state["status"] == "CONSUMED"


@router.post("/{proposal_id}/recover")
def recover_patch_execution(proposal_id: str, request: Request):
    principal = _operator(request)
    if _is_active(proposal_id):
        raise HTTPException(status_code=409, detail="Execution is still running in this process; recovery only reconciles interrupted work.")
    _initialize()
    # Claim durable ownership first (short lock wait): a live lease owned
    # by another process means real work is running there -> 409, never
    # steal it. An expired lease may be claimed here, but the recovery
    # below still reconciles only from existing evidence.
    try:
        connection = sqlite3.connect(str(_database_path()), timeout=0.5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=500")
        try:
            connection.execute("BEGIN IMMEDIATE")
            _owned_proposal(connection, proposal_id, principal["subject"])
            execution = _execution_read(connection, proposal_id)
            if execution is not None and _lease_live(execution) and execution["owner_id"] != _INSTANCE_ID:
                connection.rollback()
                raise HTTPException(status_code=409, detail="Execution is owned by another live process; recovery only reconciles interrupted work.")
            if execution is not None:
                _claim_lease(connection, proposal_id)
            connection.commit()
        finally:
            connection.close()
    except HTTPException:
        raise
    except (OSError, sqlite3.Error):
        raise HTTPException(status_code=409, detail="Execution ledger is busy in another process; retry shortly.") from None
    _start_heartbeat(proposal_id)
    try:
        return _recover_patch_execution_claimed(proposal_id, request)
    finally:
        _release_lease(proposal_id)


def _recover_patch_execution_claimed(proposal_id: str, request: Request):
    principal = _operator(request)
    projects = _allowlisted_projects()
    _initialize()
    try:
        with _connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = _owned_proposal(db, proposal_id, principal["subject"])
            execution = _execution_read(db, proposal_id)
            if execution is None:
                raise HTTPException(status_code=409, detail="No interrupted execution exists.")
            project = projects.get(row["project_id"])
            if not isinstance(project, dict) or project.get("repository_id") != row["repository_id"]:
                raise HTTPException(status_code=403, detail="Project/repository is no longer host-allowlisted.")
            if _is_active(proposal_id):
                raise HTTPException(status_code=409, detail="Execution is still running in this process; recovery only reconciles interrupted work.")
            if execution["status"] in {"APPLYING", "RECOVERY_REQUIRED", "APPLY_RECOVERY_REQUIRED", "ROLLBACK_FAILED"}:
                try:
                    destination, evidence, _ = _bound_execution_paths(project, proposal_id, execution)
                    if not (evidence / "manifest.json").exists():
                        # Crash before the applier wrote its journal. Only a
                        # still-pending approval with no copy is retryable;
                        # never claim consumption that did not happen.
                        consumed = _approval_consumed_state(row)
                        if consumed is False and not destination.exists() and not destination.is_symlink():
                            db.execute("DELETE FROM dgm_owner_patch_executions WHERE proposal_id=? AND status=?", (proposal_id, execution["status"]))
                            _audit(db, proposal_id, principal["subject"], "PATCH_APPLY_RECOVERED_NOT_STARTED")
                            db.commit()
                            return {"proposal_id": proposal_id, "status": "REJECTED", "retry_ready": True,
                                    "apply_result": {"status": "not_started_before_consumption",
                                                     "approval_id": row["approval_id"],
                                                     "approval_consumed": False, "success": False}}
                        raise ValueError("recovery_manifest_missing")
                    manifest = _read_execution_json(evidence / "manifest.json")
                    _verify_recovery_manifest_binding(row, project, execution, manifest)
                    if manifest.get("status") == "APPLIED":
                        recovered_apply = _verify_applied_manifest(row, project, execution, manifest)
                        recovered_status = "APPLIED"
                    elif manifest.get("status") == "ROLLED_BACK":
                        recovered_apply = _verify_rollback_manifest(row, project, execution, manifest)
                        recovered_status = "ROLLED_BACK"
                    else:
                        recovery = TransactionalIsolatedPatchApplier.recover_interrupted(evidence)
                        recovered_apply = asdict(recovery)
                        if recovery.rollback_verified is True:
                            recovered_status = "ROLLED_BACK"
                        elif recovery.rollback_verified is False:
                            recovered_status = "ROLLBACK_FAILED"
                        else:
                            recovered_status = "APPLY_FAILED_BEFORE_WRITE"
                except Exception as exc:
                    recovered_status = "APPLY_RECOVERY_REQUIRED"
                    recovered_apply = {
                        "status": "recovery_unverified", "approval_id": row["approval_id"],
                        "approval_consumed": _approval_consumed_state(row), "destination": execution["destination"],
                        "evidence_directory": execution["evidence_directory"],
                        "changed_files": [], "before_sha256": {}, "after_sha256": {},
                        "error_code": type(exc).__name__, "rollback_verified": None, "success": False,
                    }
                db.execute(
                    "UPDATE dgm_owner_patch_executions SET status=?,apply_result_json=?,updated_at_utc=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE proposal_id=? AND status=?",
                    (recovered_status, json.dumps(recovered_apply, ensure_ascii=False, sort_keys=True), proposal_id, execution["status"]),
                )
                _audit(db, proposal_id, principal["subject"], "PATCH_APPLY_RECOVERED_" + recovered_status)
                db.commit()
                return {"proposal_id": proposal_id, "status": recovered_status, "apply_result": recovered_apply, "tests_started": False}
            if execution["status"] in {"TESTING", "TEST_UNAVAILABLE", "TEST_RECOVERY_REQUIRED"}:
                try:
                    _, evidence, _ = _bound_execution_paths(project, proposal_id, execution)
                    manifest = _read_execution_json(evidence / "manifest.json")
                    _verify_recovery_manifest_binding(row, project, execution, manifest)
                    if manifest.get("status") != "APPLIED":
                        raise ValueError("applied_copy_evidence_missing")
                    if execution["status"] == "TESTING":
                        previous_result = json.loads(execution["test_result_json"]) if execution["test_result_json"] else None
                        previous_path = previous_result.get("result_file") if isinstance(previous_result, dict) else None
                        candidates = sorted(
                            (p for p in evidence.glob("test-run-result*.json") if str(p) != previous_path),
                            key=lambda p: (p.stat().st_mtime_ns if p.exists() and not p.is_symlink() else 0, p.name),
                            reverse=True,
                        )
                        result_path = candidates[0] if candidates else None
                        recovered_result_status = None
                        if result_path is not None and (result_path.exists() or result_path.is_symlink()):
                            # Binding/copy are verified, but a persisted
                            # result's exit/stdout cannot be authenticated:
                            # never adopt passed/failed from evidence alone.
                            # The copy is reopened and tests rerun for real.
                            recovered_result_status = _verified_runner_result(
                                row, project, execution, manifest, result_path)["status"]
                        _verify_applied_manifest(row, project, execution, manifest)
                        retry_status = "TEST_UNAVAILABLE" if previous_result is not None else "APPLIED"
                        retry_json = json.dumps(previous_result, ensure_ascii=False, sort_keys=True) if previous_result is not None else None
                        db.execute(
                            "UPDATE dgm_owner_patch_executions SET status=?,test_result_json=?,updated_at_utc=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE proposal_id=? AND status='TESTING'",
                            (retry_status, retry_json, proposal_id),
                        )
                        _audit(db, proposal_id, principal["subject"], "PATCH_TESTS_RECOVERED_RETRYABLE")
                        db.commit()
                        return {"proposal_id": proposal_id, "status": retry_status, "retry_ready": True,
                                "reapplied": False, "recovered_result_status": recovered_result_status,
                                "recovered_result_adopted": False}
                    _verify_applied_manifest(row, project, execution, manifest)
                    if execution["status"] == "TEST_RECOVERY_REQUIRED":
                        db.execute(
                            "UPDATE dgm_owner_patch_executions SET status='TEST_UNAVAILABLE',test_result_json=NULL,updated_at_utc=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE proposal_id=? AND status='TEST_RECOVERY_REQUIRED'",
                            (proposal_id,),
                        )
                        _audit(db, proposal_id, principal["subject"], "PATCH_TESTS_RECOVERED_RETRYABLE")
                    db.commit()
                    return {"proposal_id": proposal_id, "status": "TEST_UNAVAILABLE", "retry_ready": True, "reapplied": False}
                except Exception as exc:
                    db.execute(
                        "UPDATE dgm_owner_patch_executions SET status='TEST_RECOVERY_REQUIRED',updated_at_utc=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE proposal_id=? AND status IN ('TESTING','TEST_UNAVAILABLE','TEST_RECOVERY_REQUIRED')",
                        (proposal_id,),
                    )
                    _audit(db, proposal_id, principal["subject"], "PATCH_TEST_RECOVERY_REQUIRED", type(exc).__name__)
                    db.commit()
                    return {"proposal_id": proposal_id, "status": "TEST_RECOVERY_REQUIRED", "retry_ready": False, "error_code": type(exc).__name__}
            raise HTTPException(status_code=409, detail="Execution state is not interrupted or retryable.")
    except HTTPException:
        raise
    except (OSError, sqlite3.Error):
        raise HTTPException(status_code=503, detail="Recovery ledger unavailable; no success was inferred.") from None
