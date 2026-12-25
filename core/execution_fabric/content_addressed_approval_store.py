"""Durable, content-addressed, single-use approvals for future patch application.

This module only creates, revokes and consumes approval records. It never reads
or writes a repository, worktree, patch, backup, or filesystem target.
"""
from __future__ import annotations

import hmac
import re
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator, Mapping

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_TTL_SECONDS = 900
_SCHEMA_VERSION = 1


class PatchApprovalError(RuntimeError):
    """Base error for a fail-closed approval decision."""


class PatchApprovalAuthorizationError(PatchApprovalError):
    """The supplied authenticated principal is not an OPERATOR."""


class PatchApprovalNotFoundError(PatchApprovalError):
    """The requested approval does not exist."""


class PatchApprovalStateError(PatchApprovalError):
    """The approval is revoked, expired, consumed, or otherwise unavailable."""


class PatchApprovalBindingMismatchError(PatchApprovalError):
    """One or more current content/project/operator bindings differ."""


class PatchApprovalStorageError(PatchApprovalError):
    """The durable store could not be initialized or updated safely."""


@dataclass(frozen=True)
class PatchApproval:
    approval_id: str
    proposal_sha256: str
    base_sha256: str
    context_sha256: str
    project_id: str
    repository_identity: str
    operator_id: str
    created_at_utc: str
    expires_at_utc: str
    status: str


def _utc_text(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("clock must return a timezone-aware datetime")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _operator_id(principal: Mapping[str, object] | None) -> str:
    if not isinstance(principal, Mapping):
        raise PatchApprovalAuthorizationError("Authenticated OPERATOR principal required.")
    scopes = principal.get("scopes")
    subject = principal.get("subject")
    if not isinstance(scopes, (set, frozenset, list, tuple)) or "operator" not in scopes:
        raise PatchApprovalAuthorizationError("Authenticated OPERATOR scope required.")
    if not isinstance(subject, str) or not subject.strip() or len(subject.strip()) > 255:
        raise PatchApprovalAuthorizationError("Authenticated operator identity is missing.")
    if any(ord(char) < 32 or ord(char) == 127 for char in subject.strip()):
        raise PatchApprovalAuthorizationError("Authenticated operator identity is invalid.")
    return subject.strip()


def _required_text(value: object, field: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise ValueError(f"{field} must be a non-empty string of at most {maximum} characters.")
    cleaned = value.strip()
    if any(ord(char) < 32 or ord(char) == 127 for char in cleaned):
        raise ValueError(f"{field} must not contain control characters.")
    if field == "repository_identity" and (
        any(char.isspace() for char in cleaned) or "://" in cleaned or "@" in cleaned
    ):
        raise ValueError("repository_identity must be a plain identity, not a URL or credential.")
    return cleaned


def _sha256(value: object, field: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise ValueError(f"{field} must be a lowercase 64-character SHA-256 digest.")
    return value


def _approval_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 128:
        raise ValueError("approval_id must be a non-empty string of at most 128 characters.")
    return value.strip()


class ContentAddressedApprovalStore:
    """SQLite approval ledger; all state transitions use BEGIN IMMEDIATE.

    The default database is the existing DGM-MAT SQLite database. Tests and
    isolated consumers may inject a separate path. No approval payload, diff,
    prompt, token, credential, or secret is persisted in this ledger.
    """

    def __init__(
        self,
        database_path: str | Path | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if database_path is None:
            from shared.config.settings import DB_PATH
            database_path = DB_PATH
        requested_path = Path(database_path).expanduser()
        if requested_path.is_symlink() or requested_path.parent.is_symlink():
            raise PatchApprovalStorageError("Approval database path must not be a symlink.")
        self.database_path = requested_path.resolve()
        for suffix in ("-wal", "-shm"):
            if Path(str(self.database_path) + suffix).is_symlink():
                raise PatchApprovalStorageError("Approval database sidecar must not be a symlink.")
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.database_path), timeout=10.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        return connection

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        try:
            connection = self._connect()
            try:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("BEGIN IMMEDIATE")
                names = {
                    row["name"] for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                expected = {
                    "dgm_patch_approval_schema",
                    "patch_approvals",
                    "patch_approval_events",
                }
                present = names.intersection(expected)
                if not present:
                    connection.execute("""CREATE TABLE dgm_patch_approval_schema (
                        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                        version INTEGER NOT NULL
                    )""")
                    connection.execute(
                        "INSERT INTO dgm_patch_approval_schema(singleton, version) VALUES (1, 1)"
                    )
                    connection.execute("""CREATE TABLE patch_approvals (
                        approval_id TEXT PRIMARY KEY,
                        proposal_sha256 TEXT NOT NULL CHECK(length(proposal_sha256) = 64),
                        base_sha256 TEXT NOT NULL CHECK(length(base_sha256) = 64),
                        context_sha256 TEXT NOT NULL CHECK(length(context_sha256) = 64),
                        project_id TEXT NOT NULL,
                        repository_identity TEXT NOT NULL,
                        operator_id TEXT NOT NULL,
                        created_at_utc TEXT NOT NULL,
                        expires_at_utc TEXT NOT NULL,
                        status TEXT NOT NULL CHECK(status IN ('PENDING','REVOKED','CONSUMED','EXPIRED')),
                        revoked_at_utc TEXT,
                        consumed_at_utc TEXT
                    )""")
                    connection.execute("""CREATE INDEX idx_patch_approvals_project_status
                        ON patch_approvals(project_id, status, expires_at_utc)""")
                    connection.execute("""CREATE TABLE patch_approval_events (
                        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        approval_id TEXT NOT NULL REFERENCES patch_approvals(approval_id),
                        event_type TEXT NOT NULL,
                        actor_id TEXT NOT NULL,
                        occurred_at_utc TEXT NOT NULL,
                        reason_code TEXT NOT NULL DEFAULT ''
                    )""")
                    connection.execute("""CREATE INDEX idx_patch_approval_events_approval
                        ON patch_approval_events(approval_id, event_id)""")
                    connection.commit()
                    return
                if present != expected:
                    raise PatchApprovalStorageError("Partial approval schema detected; migration refused.")
                schema = connection.execute(
                    "SELECT version FROM dgm_patch_approval_schema WHERE singleton = 1"
                ).fetchone()
                if schema is None or schema["version"] != _SCHEMA_VERSION:
                    raise PatchApprovalStorageError("Unknown or incomplete approval schema version; migration refused.")
                expected_columns = {
                    "dgm_patch_approval_schema": [
                        ("singleton", "INTEGER", 0, 1), ("version", "INTEGER", 1, 0),
                    ],
                    "patch_approvals": [
                        ("approval_id", "TEXT", 0, 1), ("proposal_sha256", "TEXT", 1, 0),
                        ("base_sha256", "TEXT", 1, 0), ("context_sha256", "TEXT", 1, 0),
                        ("project_id", "TEXT", 1, 0), ("repository_identity", "TEXT", 1, 0),
                        ("operator_id", "TEXT", 1, 0), ("created_at_utc", "TEXT", 1, 0),
                        ("expires_at_utc", "TEXT", 1, 0), ("status", "TEXT", 1, 0),
                        ("revoked_at_utc", "TEXT", 0, 0), ("consumed_at_utc", "TEXT", 0, 0),
                    ],
                    "patch_approval_events": [
                        ("event_id", "INTEGER", 0, 1), ("approval_id", "TEXT", 1, 0),
                        ("event_type", "TEXT", 1, 0), ("actor_id", "TEXT", 1, 0),
                        ("occurred_at_utc", "TEXT", 1, 0), ("reason_code", "TEXT", 1, 0),
                    ],
                }
                for table, expected_cols in expected_columns.items():
                    actual = [
                        (row["name"], row["type"].upper(), row["notnull"], row["pk"])
                        for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
                    ]
                    if actual != expected_cols:
                        raise PatchApprovalStorageError(
                            f"Incomplete or altered {table} schema; migration refused."
                        )
                expected_indexes = {
                    "idx_patch_approvals_project_status": (
                        "patch_approvals", ["project_id", "status", "expires_at_utc"]
                    ),
                    "idx_patch_approval_events_approval": (
                        "patch_approval_events", ["approval_id", "event_id"]
                    ),
                }
                for index_name, (table, columns) in expected_indexes.items():
                    index_row = connection.execute(
                        "SELECT tbl_name FROM sqlite_master WHERE type='index' AND name=?",
                        (index_name,),
                    ).fetchone()
                    actual_columns = [
                        row["name"] for row in connection.execute(
                            f"PRAGMA index_info({index_name})"
                        ).fetchall()
                    ]
                    if index_row is None or index_row["tbl_name"] != table or actual_columns != columns:
                        raise PatchApprovalStorageError(
                            "Incomplete approval index schema; migration refused."
                        )
                hostile = connection.execute(
                    """SELECT name FROM sqlite_master
                       WHERE type IN ('trigger', 'view')
                         AND tbl_name IN ('dgm_patch_approval_schema', 'patch_approvals',
                                          'patch_approval_events')"""
                ).fetchone()
                if hostile is not None:
                    raise PatchApprovalStorageError(
                        "Approval schema contains an unexpected trigger or view; refused."
                    )
                foreign_keys = connection.execute(
                    "PRAGMA foreign_key_list(patch_approval_events)"
                ).fetchall()
                if not any(
                    row["table"] == "patch_approvals" and row["from"] == "approval_id"
                    and row["to"] == "approval_id"
                    for row in foreign_keys
                ):
                    raise PatchApprovalStorageError(
                        "Incomplete approval foreign-key schema; migration refused."
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()
        except PatchApprovalError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise PatchApprovalStorageError("Approval database unavailable; operation refused.") from exc

    def _audit(
        self, connection: sqlite3.Connection, approval_id: str, event_type: str,
        actor_id: str, reason_code: str = "",
    ) -> None:
        connection.execute(
            """INSERT INTO patch_approval_events
               (approval_id, event_type, actor_id, occurred_at_utc, reason_code)
               VALUES (?, ?, ?, ?, ?)""",
            (approval_id, event_type, actor_id, _utc_text(self._clock()), reason_code),
        )

    @staticmethod
    def _record(row: sqlite3.Row) -> PatchApproval:
        return PatchApproval(
            approval_id=row["approval_id"],
            proposal_sha256=row["proposal_sha256"],
            base_sha256=row["base_sha256"],
            context_sha256=row["context_sha256"],
            project_id=row["project_id"],
            repository_identity=row["repository_identity"],
            operator_id=row["operator_id"],
            created_at_utc=row["created_at_utc"],
            expires_at_utc=row["expires_at_utc"],
            status=row["status"],
        )

    def create(
        self,
        *,
        principal: Mapping[str, object] | None,
        proposal_sha256: str,
        base_sha256: str,
        context_sha256: str,
        project_id: str,
        repository_identity: str,
        expires_in_seconds: int = 300,
    ) -> PatchApproval:
        """Create an approval only from a trusted OPERATOR principal."""
        operator = _operator_id(principal)
        proposal = _sha256(proposal_sha256, "proposal_sha256")
        base = _sha256(base_sha256, "base_sha256")
        context = _sha256(context_sha256, "context_sha256")
        project = _required_text(project_id, "project_id", 128)
        repository = _required_text(repository_identity, "repository_identity", 255)
        if isinstance(expires_in_seconds, bool) or not isinstance(expires_in_seconds, int):
            raise ValueError("expires_in_seconds must be an integer.")
        if not 1 <= expires_in_seconds <= _MAX_TTL_SECONDS:
            raise ValueError(f"Approval expiry must be between 1 and {_MAX_TTL_SECONDS} seconds.")
        now = self._clock()
        created = _utc_text(now)
        expires = _utc_text(now + timedelta(seconds=expires_in_seconds))
        approval_id = "patch-approval-" + uuid.uuid4().hex
        try:
            with self._transaction() as connection:
                stale = connection.execute(
                    """SELECT approval_id FROM patch_approvals
                       WHERE proposal_sha256=? AND base_sha256=? AND context_sha256=?
                         AND project_id=? AND repository_identity=? AND operator_id=?
                         AND status='PENDING' AND expires_at_utc<=?""",
                    (proposal, base, context, project, repository, operator, created),
                ).fetchall()
                for stale_row in stale:
                    connection.execute(
                        "UPDATE patch_approvals SET status='EXPIRED' WHERE approval_id=? AND status='PENDING'",
                        (stale_row["approval_id"],),
                    )
                    self._audit(
                        connection, stale_row["approval_id"], "EXPIRED", operator,
                        "expired_before_reapproval",
                    )
                duplicate = connection.execute(
                    """SELECT approval_id FROM patch_approvals
                       WHERE proposal_sha256=? AND base_sha256=? AND context_sha256=?
                         AND project_id=? AND repository_identity=? AND operator_id=?
                         AND status='PENDING' AND expires_at_utc>?""",
                    (proposal, base, context, project, repository, operator, created),
                ).fetchone()
                if duplicate is not None:
                    raise PatchApprovalStateError(
                        "An unexpired pending approval already exists for this exact binding."
                    )
                connection.execute(
                    """INSERT INTO patch_approvals
                       (approval_id, proposal_sha256, base_sha256, context_sha256,
                        project_id, repository_identity, operator_id, created_at_utc,
                        expires_at_utc, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')""",
                    (approval_id, proposal, base, context, project, repository,
                     operator, created, expires),
                )
                self._audit(connection, approval_id, "CREATED", operator)
                row = connection.execute(
                    "SELECT * FROM patch_approvals WHERE approval_id = ?", (approval_id,)
                ).fetchone()
            return self._record(row)
        except PatchApprovalError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise PatchApprovalStorageError("Approval creation could not be persisted.") from exc

    def revoke(
        self, approval_id: str, *, principal: Mapping[str, object] | None,
    ) -> PatchApproval:
        """Revoke a pending approval; only its creating operator may revoke it."""
        operator = _operator_id(principal)
        approval_id = _approval_id(approval_id)
        failure: PatchApprovalError | None = None
        updated = None
        try:
            with self._transaction() as connection:
                row = connection.execute(
                    "SELECT * FROM patch_approvals WHERE approval_id = ?", (approval_id,)
                ).fetchone()
                if row is None:
                    failure = PatchApprovalNotFoundError("Approval not found.")
                elif not hmac.compare_digest(row["operator_id"], operator):
                    self._audit(connection, approval_id, "REVOKE_REJECTED", operator, "operator_mismatch")
                    failure = PatchApprovalAuthorizationError(
                        "Only the creating operator may revoke this approval."
                    )
                elif row["status"] != "PENDING":
                    failure = PatchApprovalStateError("Only a pending approval can be revoked.")
                elif row["expires_at_utc"] <= _utc_text(self._clock()):
                    connection.execute(
                        "UPDATE patch_approvals SET status='EXPIRED' WHERE approval_id=? AND status='PENDING'",
                        (approval_id,),
                    )
                    self._audit(connection, approval_id, "EXPIRED", operator, "expired")
                    failure = PatchApprovalStateError("Approval has expired.")
                else:
                    now = _utc_text(self._clock())
                    changed = connection.execute(
                        """UPDATE patch_approvals SET status='REVOKED', revoked_at_utc=?
                           WHERE approval_id=? AND status='PENDING'""",
                        (now, approval_id),
                    ).rowcount
                    if changed != 1:
                        failure = PatchApprovalStateError("Approval state changed; revocation refused.")
                    else:
                        self._audit(connection, approval_id, "REVOKED", operator)
                        updated = connection.execute(
                            "SELECT * FROM patch_approvals WHERE approval_id = ?", (approval_id,)
                        ).fetchone()
            if failure is not None:
                raise failure
            return self._record(updated)
        except PatchApprovalError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise PatchApprovalStorageError("Approval revocation could not be persisted.") from exc

    def consume(
        self,
        approval_id: str,
        *,
        principal: Mapping[str, object] | None,
        proposal_sha256: str,
        base_sha256: str,
        context_sha256: str,
        project_id: str,
        repository_identity: str,
    ) -> PatchApproval:
        """Atomically consume once, after revalidating every approved binding."""
        operator = _operator_id(principal)
        approval_id = _approval_id(approval_id)
        current = {
            "proposal_sha256": _sha256(proposal_sha256, "proposal_sha256"),
            "base_sha256": _sha256(base_sha256, "base_sha256"),
            "context_sha256": _sha256(context_sha256, "context_sha256"),
            "project_id": _required_text(project_id, "project_id", 128),
            "repository_identity": _required_text(repository_identity, "repository_identity", 255),
            "operator_id": operator,
        }
        failure: PatchApprovalError | None = None
        updated = None
        try:
            with self._transaction() as connection:
                row = connection.execute(
                    "SELECT * FROM patch_approvals WHERE approval_id = ?", (approval_id,)
                ).fetchone()
                if row is None:
                    failure = PatchApprovalNotFoundError("Approval not found.")
                elif row["status"] != "PENDING":
                    self._audit(connection, approval_id, "CONSUME_REJECTED", operator, row["status"].lower())
                    failure = PatchApprovalStateError(
                        f"Approval is {row['status'].lower()} and cannot be consumed."
                    )
                else:
                    now = _utc_text(self._clock())
                    if row["expires_at_utc"] <= now:
                        connection.execute(
                            "UPDATE patch_approvals SET status='EXPIRED' WHERE approval_id=? AND status='PENDING'",
                            (approval_id,),
                        )
                        self._audit(connection, approval_id, "CONSUME_REJECTED", operator, "expired")
                        failure = PatchApprovalStateError("Approval has expired.")
                    else:
                        mismatches = [
                            key for key, value in current.items()
                            if not hmac.compare_digest(str(row[key]), str(value))
                        ]
                        if mismatches:
                            self._audit(
                                connection, approval_id, "CONSUME_REJECTED", operator,
                                "binding_mismatch:" + ",".join(sorted(mismatches)),
                            )
                            failure = PatchApprovalBindingMismatchError(
                                "Approval binding mismatch: " + ", ".join(sorted(mismatches))
                            )
                        else:
                            changed = connection.execute(
                                """UPDATE patch_approvals SET status='CONSUMED', consumed_at_utc=?
                                   WHERE approval_id=? AND status='PENDING' AND expires_at_utc>?""",
                                (now, approval_id, now),
                            ).rowcount
                            if changed != 1:
                                self._audit(
                                    connection, approval_id, "CONSUME_REJECTED",
                                    operator, "atomic_claim_lost",
                                )
                                failure = PatchApprovalStateError(
                                    "Approval could not be atomically consumed."
                                )
                            else:
                                self._audit(connection, approval_id, "CONSUMED", operator)
                                updated = connection.execute(
                                    "SELECT * FROM patch_approvals WHERE approval_id = ?", (approval_id,)
                                ).fetchone()
            if failure is not None:
                raise failure
            return self._record(updated)
        except PatchApprovalError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise PatchApprovalStorageError("Approval consumption could not be persisted.") from exc

    def list_audit(self, approval_id: str, *, principal: Mapping[str, object] | None) -> list[dict[str, str]]:
        """Return content-minimized audit metadata to the creating operator only."""
        operator = _operator_id(principal)
        approval_id = _approval_id(approval_id)
        try:
            with self._transaction() as connection:
                owner = connection.execute(
                    "SELECT operator_id FROM patch_approvals WHERE approval_id=?", (approval_id,)
                ).fetchone()
                if owner is None:
                    raise PatchApprovalNotFoundError("Approval not found.")
                if not hmac.compare_digest(owner["operator_id"], operator):
                    raise PatchApprovalAuthorizationError("Approval audit is operator-private.")
                rows = connection.execute(
                    """SELECT event_type, actor_id, occurred_at_utc, reason_code
                       FROM patch_approval_events WHERE approval_id=? ORDER BY event_id""",
                    (approval_id,),
                ).fetchall()
            return [dict(row) for row in rows]
        except PatchApprovalError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise PatchApprovalStorageError("Approval audit could not be read.") from exc
