from __future__ import annotations

import json
import math
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import AIProposal, ConversationRelation, UserDecision, UserIntent, VerifiedFact


class ConversationKnowledgeStore:
    """Durable evidence-linked knowledge; reviewed user truth is never silently overwritten."""

    SCHEMA_VERSION = 2

    def __init__(self, database_path: str | Path) -> None:
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            current_version = int(db.execute("PRAGMA user_version").fetchone()[0])
            if current_version > self.SCHEMA_VERSION:
                raise RuntimeError(f"knowledge-store schema {current_version} is newer than supported {self.SCHEMA_VERSION}")
            existing_tables = {
                row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "verified_facts" in existing_tables:
                existing_columns = {row["name"] for row in db.execute("PRAGMA table_info(verified_facts)").fetchall()}
                required_columns = {"fact_id", "subject", "statement", "scope", "source_type", "source_ref", "source_sha",
                    "observed_at", "verified_at", "verified_by", "evidence_json", "supersedes_json", "confidence",
                    "created_at", "schema_version"}
                if not required_columns.issubset(existing_columns):
                    raise RuntimeError("incompatible verified_facts schema; refusing silent IF NOT EXISTS reuse")
            if "verified_fact_history" in existing_tables:
                history_columns = {row["name"] for row in db.execute("PRAGMA table_info(verified_fact_history)").fetchall()}
                if not {"event_no", "fact_id", "event_type", "payload_json", "created_at"}.issubset(history_columns):
                    raise RuntimeError("incompatible verified_fact_history schema; refusing silent reuse")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS user_intents (
                    intent_id TEXT PRIMARY KEY,
                    statement TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('current','confirmed','superseded','legacy','conflict','unverified','retracted')),
                    source_conversation_id TEXT,
                    source_message_id TEXT,
                    observed_at TEXT,
                    supersedes_json TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    confidence REAL NOT NULL CHECK(confidence >= 0 AND confidence <= 1),
                    reviewed_by_user INTEGER NOT NULL CHECK(reviewed_by_user IN (0,1)),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    schema_version INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS ai_proposals (
                    proposal_id TEXT PRIMARY KEY,
                    statement TEXT NOT NULL,
                    source_conversation_id TEXT NOT NULL,
                    source_message_id TEXT,
                    accepted INTEGER CHECK(accepted IN (0,1) OR accepted IS NULL),
                    decision_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    schema_version INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS user_decisions (
                    decision_id TEXT PRIMARY KEY,
                    statement TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('confirmed','superseded','retracted','unverified')),
                    source_conversation_id TEXT,
                    source_message_id TEXT,
                    decided_at TEXT,
                    supersedes_json TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    confirmed_by_user INTEGER NOT NULL CHECK(confirmed_by_user IN (0,1)),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    schema_version INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS verified_facts (
                    fact_id TEXT PRIMARY KEY,
                    subject TEXT NOT NULL,
                    statement TEXT NOT NULL,
                    scope TEXT NOT NULL CHECK(scope IN ('repository','ci','test','runtime')),
                    source_type TEXT NOT NULL CHECK(source_type IN ('git_commit','workflow_run','test_run','runtime_probe','file_snapshot')),
                    source_ref TEXT NOT NULL,
                    source_sha TEXT,
                    observed_at TEXT NOT NULL,
                    verified_at TEXT NOT NULL,
                    verified_by TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    supersedes_json TEXT NOT NULL,
                    confidence REAL NOT NULL CHECK(confidence >= 0 AND confidence <= 1),
                    created_at TEXT NOT NULL,
                    schema_version INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS verified_fact_history (
                    event_no INTEGER PRIMARY KEY AUTOINCREMENT,
                    fact_id TEXT NOT NULL,
                    event_type TEXT NOT NULL CHECK(event_type IN ('recorded')),
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(fact_id) REFERENCES verified_facts(fact_id)
                );
                CREATE INDEX IF NOT EXISTS ix_verified_facts_scope
                    ON verified_facts(scope, observed_at);
                CREATE INDEX IF NOT EXISTS ix_verified_fact_history_id
                    ON verified_fact_history(fact_id, event_no);
                CREATE TABLE IF NOT EXISTS conversation_relations (
                    relation_id TEXT PRIMARY KEY,
                    source_conversation_id TEXT NOT NULL,
                    target_conversation_id TEXT NOT NULL,
                    relation_type TEXT NOT NULL CHECK(relation_type IN ('same_project','continues','supersedes','conflicts_with','duplicates','references')),
                    evidence_json TEXT NOT NULL,
                    confidence REAL NOT NULL CHECK(confidence >= 0 AND confidence <= 1),
                    reviewed_by_user INTEGER NOT NULL CHECK(reviewed_by_user IN (0,1)),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    UNIQUE(source_conversation_id, target_conversation_id, relation_type)
                );
                CREATE TABLE IF NOT EXISTS review_tasks (
                    task_id TEXT PRIMARY KEY,
                    item_type TEXT NOT NULL CHECK(item_type IN ('intent','proposal','decision','relation','coverage','artifact')),
                    item_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('open','resolved','cancelled')),
                    evidence_json TEXT NOT NULL,
                    resolution TEXT,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT,
                    UNIQUE(item_type, item_id, reason, status)
                );
                CREATE TABLE IF NOT EXISTS knowledge_history (
                    event_no INTEGER PRIMARY KEY AUTOINCREMENT,
                    entity_type TEXT NOT NULL CHECK(entity_type IN ('intent','proposal','decision','relation','review_task')),
                    entity_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_knowledge_history_entity
                    ON knowledge_history(entity_type, entity_id, event_no);
                CREATE INDEX IF NOT EXISTS ix_intents_status ON user_intents(status, reviewed_by_user);
                CREATE INDEX IF NOT EXISTS ix_decisions_status ON user_decisions(status, confirmed_by_user);
                CREATE INDEX IF NOT EXISTS ix_relations_source ON conversation_relations(source_conversation_id);
                CREATE INDEX IF NOT EXISTS ix_review_tasks_status ON review_tasks(status, item_type);
            """)
            required = {"fact_id", "subject", "statement", "scope", "source_type", "source_ref", "source_sha", "observed_at", "verified_at", "verified_by", "evidence_json", "supersedes_json", "confidence", "created_at", "schema_version"}
            actual = {row["name"] for row in db.execute("PRAGMA table_info(verified_facts)").fetchall()}
            if not required.issubset(actual):
                missing = sorted(required - actual)
                raise RuntimeError("incompatible verified_facts schema; refusing silent IF NOT EXISTS reuse; missing columns: " + ", ".join(missing))
            history = {row["name"] for row in db.execute("PRAGMA table_info(verified_fact_history)").fetchall()}
            if not {"event_no", "fact_id", "event_type", "payload_json", "created_at"}.issubset(history):
                raise RuntimeError("incompatible verified_fact_history schema; refusing silent reuse")
            db.execute(f"PRAGMA user_version={self.SCHEMA_VERSION}")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.database_path), timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        value = dict(row)
        for key in ("supersedes_json", "evidence_json"):
            if key in value:
                value[key.removesuffix("_json")] = json.loads(value.pop(key))
        for key in ("reviewed_by_user", "confirmed_by_user"):
            if key in value:
                value[key] = bool(value[key])
        if "accepted" in value and value["accepted"] is not None:
            value["accepted"] = bool(value["accepted"])
        return value

    def _record_history(self, db: sqlite3.Connection, entity_type: str, entity_id: str, event_type: str, payload: dict) -> None:
        db.execute(
            "INSERT INTO knowledge_history (entity_type, entity_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (entity_type, entity_id, event_type, self._json(payload), self._now()),
        )

    def history(self, entity_type: str, entity_id: str) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT event_no, entity_type, entity_id, event_type, payload_json, created_at FROM knowledge_history WHERE entity_type=? AND entity_id=? ORDER BY event_no",
                (entity_type, entity_id),
            ).fetchall()
        return [
            {**dict(row), "payload": json.loads(row["payload_json"])}
            for row in rows
        ]

    def _prepare_project_binding(self, project_id: str | None):
        if project_id is None:
            return None
        from .project_memory_search import ProjectScopedMemorySearch, canonical_project_id
        project = canonical_project_id(project_id)
        # Initialize/validate the additive index before the record transaction begins.
        ProjectScopedMemorySearch(self.database_path)
        return project

    @staticmethod
    def _bind_project_in_transaction(db: sqlite3.Connection, record_type: str, record_id: str, project_id: str | None) -> None:
        if project_id is None:
            return
        from .project_memory_search import ProjectScopedMemorySearch
        ProjectScopedMemorySearch.bind_record_in_transaction(db, record_type, record_id, project_id)

    def save_intent(self, intent: UserIntent, *, project_id: str | None = None) -> None:
        if not intent.intent_id.strip() or not intent.statement.strip():
            raise ValueError("intent_id and statement are required")
        if not 0 <= intent.confidence <= 1:
            raise ValueError("confidence must be between 0 and 1")
        project_id = self._prepare_project_binding(project_id)
        now = self._now()
        with self._connect() as db:
            existing = db.execute("SELECT * FROM user_intents WHERE intent_id=?", (intent.intent_id,)).fetchone()
            if existing and (
                existing["statement"] == intent.statement
                and existing["status"] == intent.status
                and existing["source_conversation_id"] == intent.source_conversation_id
                and existing["source_message_id"] == intent.source_message_id
                and existing["observed_at"] == intent.observed_at
                and existing["supersedes_json"] == self._json(intent.supersedes)
                and existing["evidence_json"] == self._json(intent.evidence)
                and existing["confidence"] == intent.confidence
                and bool(existing["reviewed_by_user"]) == intent.reviewed_by_user
            ):
                self._bind_project_in_transaction(db, "intent", intent.intent_id, project_id)
                return
            if existing and existing["reviewed_by_user"]:
                raise ValueError("Reviewed intent is immutable without an explicit reviewed migration")
            db.execute("""
                INSERT INTO user_intents (
                    intent_id, statement, status, source_conversation_id, source_message_id,
                    observed_at, supersedes_json, evidence_json, confidence, reviewed_by_user,
                    created_at, updated_at, schema_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(intent_id) DO UPDATE SET
                    statement=excluded.statement, status=excluded.status,
                    source_conversation_id=excluded.source_conversation_id,
                    source_message_id=excluded.source_message_id, observed_at=excluded.observed_at,
                    supersedes_json=excluded.supersedes_json, evidence_json=excluded.evidence_json,
                    confidence=excluded.confidence, reviewed_by_user=excluded.reviewed_by_user,
                    updated_at=excluded.updated_at, schema_version=excluded.schema_version
            """, (
                intent.intent_id, intent.statement, intent.status, intent.source_conversation_id,
                intent.source_message_id, intent.observed_at, self._json(intent.supersedes),
                self._json(intent.evidence), intent.confidence, int(intent.reviewed_by_user),
                now, now, self.SCHEMA_VERSION,
            ))
            self._record_history(db, "intent", intent.intent_id, "saved", {
                "statement": intent.statement, "status": intent.status,
                "source_conversation_id": intent.source_conversation_id,
                "source_message_id": intent.source_message_id, "observed_at": intent.observed_at,
                "supersedes": intent.supersedes, "evidence": intent.evidence,
                "confidence": intent.confidence, "reviewed_by_user": intent.reviewed_by_user,
            })
            self._bind_project_in_transaction(db, "intent", intent.intent_id, project_id)

    def get_intent(self, intent_id: str) -> dict | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM user_intents WHERE intent_id=?", (intent_id,)).fetchone()
        return self._row(row)

    def list_intents(self, status: str | None = None) -> list[dict]:
        query = "SELECT * FROM user_intents"
        params: tuple = ()
        if status is not None:
            query += " WHERE status=?"
            params = (status,)
        query += " ORDER BY observed_at, intent_id"
        with self._connect() as db:
            return [self._row(row) for row in db.execute(query, params).fetchall()]

    def save_proposal(self, proposal: AIProposal, *, project_id: str | None = None) -> None:
        if not proposal.proposal_id.strip() or not proposal.statement.strip() or not proposal.source_conversation_id.strip():
            raise ValueError("proposal id, statement and source conversation are required")
        project_id = self._prepare_project_binding(project_id)
        now = self._now()
        accepted = None if proposal.accepted is None else int(proposal.accepted)
        with self._connect() as db:
            existing = db.execute("SELECT * FROM ai_proposals WHERE proposal_id=?", (proposal.proposal_id,)).fetchone()
            if existing and (
                existing["statement"] == proposal.statement
                and existing["source_conversation_id"] == proposal.source_conversation_id
                and existing["source_message_id"] == proposal.source_message_id
                and existing["accepted"] == accepted
                and existing["decision_id"] == proposal.decision_id
            ):
                self._bind_project_in_transaction(db, "proposal", proposal.proposal_id, project_id)
                return
            if existing and existing["accepted"] is not None:
                # Once a user has accepted/rejected a proposal, preserve the full
                # provenance chain as well as its text and decision state.
                if (existing["accepted"] != accepted
                        or existing["statement"] != proposal.statement
                        or existing["source_conversation_id"] != proposal.source_conversation_id
                        or existing["source_message_id"] != proposal.source_message_id
                        or existing["decision_id"] != proposal.decision_id):
                    raise ValueError("An explicitly accepted/rejected proposal cannot be silently rewritten")
            db.execute("""
                INSERT INTO ai_proposals (
                    proposal_id, statement, source_conversation_id, source_message_id,
                    accepted, decision_id, created_at, updated_at, schema_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(proposal_id) DO UPDATE SET
                    statement=excluded.statement, source_conversation_id=excluded.source_conversation_id,
                    source_message_id=excluded.source_message_id, accepted=excluded.accepted,
                    decision_id=excluded.decision_id, updated_at=excluded.updated_at,
                    schema_version=excluded.schema_version
            """, (
                proposal.proposal_id, proposal.statement, proposal.source_conversation_id,
                proposal.source_message_id, accepted, proposal.decision_id, now, now, self.SCHEMA_VERSION,
            ))
            self._record_history(db, "proposal", proposal.proposal_id, "saved", {
                "statement": proposal.statement, "source_conversation_id": proposal.source_conversation_id,
                "source_message_id": proposal.source_message_id, "accepted": proposal.accepted,
                "decision_id": proposal.decision_id,
            })
            self._bind_project_in_transaction(db, "proposal", proposal.proposal_id, project_id)

    def list_proposals(self, accepted: bool | None = None) -> list[dict]:
        query = "SELECT * FROM ai_proposals"
        params: tuple = ()
        if accepted is not None:
            query += " WHERE accepted=?"
            params = (int(accepted),)
        query += " ORDER BY created_at, proposal_id"
        with self._connect() as db:
            return [self._row(row) for row in db.execute(query, params).fetchall()]

    def save_decision(self, decision: UserDecision) -> None:
        if not decision.decision_id.strip() or not decision.statement.strip():
            raise ValueError("decision_id and statement are required")
        now = self._now()
        with self._connect() as db:
            existing = db.execute("SELECT * FROM user_decisions WHERE decision_id=?", (decision.decision_id,)).fetchone()
            if existing and (
                existing["statement"] == decision.statement
                and existing["status"] == decision.status
                and existing["source_conversation_id"] == decision.source_conversation_id
                and existing["source_message_id"] == decision.source_message_id
                and existing["decided_at"] == decision.decided_at
                and existing["supersedes_json"] == self._json(decision.supersedes)
                and existing["evidence_json"] == self._json(decision.evidence)
                and bool(existing["confirmed_by_user"]) == decision.confirmed_by_user
            ):
                return
            if existing and existing["confirmed_by_user"]:
                raise ValueError("User-confirmed decision is immutable without an explicit reviewed migration")
            db.execute("""
                INSERT INTO user_decisions (
                    decision_id, statement, status, source_conversation_id, source_message_id,
                    decided_at, supersedes_json, evidence_json, confirmed_by_user,
                    created_at, updated_at, schema_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(decision_id) DO UPDATE SET
                    statement=excluded.statement, status=excluded.status,
                    source_conversation_id=excluded.source_conversation_id,
                    source_message_id=excluded.source_message_id, decided_at=excluded.decided_at,
                    supersedes_json=excluded.supersedes_json, evidence_json=excluded.evidence_json,
                    confirmed_by_user=excluded.confirmed_by_user, updated_at=excluded.updated_at,
                    schema_version=excluded.schema_version
            """, (
                decision.decision_id, decision.statement, decision.status, decision.source_conversation_id,
                decision.source_message_id, decision.decided_at, self._json(decision.supersedes),
                self._json(decision.evidence), int(decision.confirmed_by_user), now, now, self.SCHEMA_VERSION,
            ))
            self._record_history(db, "decision", decision.decision_id, "saved", {
                "statement": decision.statement, "status": decision.status,
                "source_conversation_id": decision.source_conversation_id,
                "source_message_id": decision.source_message_id, "decided_at": decision.decided_at,
                "supersedes": decision.supersedes, "evidence": decision.evidence,
                "confirmed_by_user": decision.confirmed_by_user,
            })

    def save_decision_with_proposals(
        self,
        decision: UserDecision,
        *,
        accepted_proposal_ids: list[str] | None = None,
        rejected_proposal_ids: list[str] | None = None,
        project_id: str | None = None,
    ) -> None:
        """Atomically save a decision, review proposals, and bind all records when scoped."""
        if not decision.decision_id.strip() or not decision.statement.strip():
            raise ValueError("decision_id and statement are required")
        accepted_ids = list(dict.fromkeys(accepted_proposal_ids or []))
        rejected_ids = list(dict.fromkeys(rejected_proposal_ids or []))
        if set(accepted_ids) & set(rejected_ids):
            raise ValueError("a proposal cannot be both accepted and rejected")
        if (accepted_ids or rejected_ids) and not decision.source_conversation_id:
            raise ValueError("proposal decisions require a source conversation")
        if (accepted_ids or rejected_ids) and (
            decision.status != "confirmed" or not decision.confirmed_by_user
        ):
            raise ValueError("proposal review requires an explicitly user-confirmed decision")
        project_id = self._prepare_project_binding(project_id)
        now = self._now()
        with self._connect() as db:
            reviewed = [(proposal_id, True) for proposal_id in accepted_ids]
            reviewed.extend((proposal_id, False) for proposal_id in rejected_ids)
            for proposal_id, accepted in reviewed:
                proposal = db.execute(
                    "SELECT * FROM ai_proposals WHERE proposal_id=?", (proposal_id,)
                ).fetchone()
                if proposal is None or proposal["source_conversation_id"] != decision.source_conversation_id:
                    raise ValueError(f"proposal does not belong to decision conversation: {proposal_id}")
                if proposal["accepted"] is not None and (
                    bool(proposal["accepted"]) != accepted
                    or proposal["decision_id"] != decision.decision_id
                ):
                    raise ValueError(f"proposal already has an immutable review: {proposal_id}")

            existing = db.execute(
                "SELECT * FROM user_decisions WHERE decision_id=?", (decision.decision_id,)
            ).fetchone()
            if existing and (
                existing["statement"] != decision.statement
                or existing["status"] != decision.status
                or existing["source_conversation_id"] != decision.source_conversation_id
                or existing["source_message_id"] != decision.source_message_id
                or existing["decided_at"] != decision.decided_at
                or existing["supersedes_json"] != self._json(decision.supersedes)
                or existing["evidence_json"] != self._json(decision.evidence)
                or bool(existing["confirmed_by_user"]) != decision.confirmed_by_user
            ):
                if existing["confirmed_by_user"]:
                    raise ValueError("User-confirmed decision is immutable without an explicit reviewed migration")
                raise ValueError("decision id already exists with different content")

            if existing is None:
                db.execute("""
                    INSERT INTO user_decisions (
                        decision_id, statement, status, source_conversation_id, source_message_id,
                        decided_at, supersedes_json, evidence_json, confirmed_by_user,
                        created_at, updated_at, schema_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    decision.decision_id, decision.statement, decision.status,
                    decision.source_conversation_id, decision.source_message_id,
                    decision.decided_at, self._json(decision.supersedes),
                    self._json(decision.evidence), int(decision.confirmed_by_user),
                    now, now, self.SCHEMA_VERSION,
                ))
                self._record_history(db, "decision", decision.decision_id, "saved", {
                    "statement": decision.statement,
                    "status": decision.status,
                    "source_conversation_id": decision.source_conversation_id,
                    "source_message_id": decision.source_message_id,
                    "decided_at": decision.decided_at,
                    "supersedes": decision.supersedes,
                    "evidence": decision.evidence,
                    "confirmed_by_user": decision.confirmed_by_user,
                })

            for proposal_id, accepted in reviewed:
                proposal = db.execute(
                    "SELECT * FROM ai_proposals WHERE proposal_id=?", (proposal_id,)
                ).fetchone()
                if proposal["accepted"] is not None:
                    continue
                db.execute("""
                    UPDATE ai_proposals
                    SET accepted=?, decision_id=?, updated_at=?, schema_version=?
                    WHERE proposal_id=?
                """, (int(accepted), decision.decision_id, now, self.SCHEMA_VERSION, proposal_id))
                self._record_history(db, "proposal", proposal_id, "reviewed", {
                    "accepted": accepted,
                    "decision_id": decision.decision_id,
                    "source_conversation_id": decision.source_conversation_id,
                })
            self._bind_project_in_transaction(db, "decision", decision.decision_id, project_id)
            for proposal_id, _accepted in reviewed:
                self._bind_project_in_transaction(db, "proposal", proposal_id, project_id)

    def supersede_confirmed_decision(
        self,
        decision_id: str,
        *,
        superseded_by_decision_id: str,
        evidence: list[str],
    ) -> bool:
        """Explicitly supersede a confirmed decision without rewriting its provenance.

        The successor must already exist as a user-confirmed decision. The old
        decision's text, source, evidence, and confirmation flag are preserved;
        only its lifecycle status changes, with an append-only history event.
        Repeating the same transition is idempotent.
        """
        if not decision_id.strip() or not superseded_by_decision_id.strip():
            raise ValueError("decision ids are required")
        if decision_id == superseded_by_decision_id:
            raise ValueError("A decision cannot supersede itself")
        if not evidence or any(not str(item).strip() for item in evidence):
            raise ValueError("explicit supersession requires non-empty evidence")

        now = self._now()
        with self._connect() as db:
            old = db.execute(
                "SELECT * FROM user_decisions WHERE decision_id=?", (decision_id,)
            ).fetchone()
            successor = db.execute(
                "SELECT * FROM user_decisions WHERE decision_id=?", (superseded_by_decision_id,)
            ).fetchone()
            if old is None or successor is None:
                raise ValueError("both the original and successor decisions must exist")
            if not bool(successor["confirmed_by_user"]) or successor["status"] != "confirmed":
                raise ValueError("successor must be a user-confirmed decision")
            if old["status"] == "superseded":
                prior = db.execute(
                    "SELECT payload_json FROM knowledge_history WHERE entity_type='decision' "
                    "AND entity_id=? AND event_type='superseded' ORDER BY event_no DESC LIMIT 1",
                    (decision_id,),
                ).fetchone()
                if prior is not None:
                    payload = json.loads(prior["payload_json"])
                    if payload.get("superseded_by_decision_id") == superseded_by_decision_id:
                        return False
                raise ValueError("decision is already superseded by a different decision")
            if old["status"] != "confirmed" or not bool(old["confirmed_by_user"]):
                raise ValueError("only a user-confirmed decision can be explicitly superseded")

            db.execute(
                "UPDATE user_decisions SET status='superseded', updated_at=? WHERE decision_id=?",
                (now, decision_id),
            )
            self._record_history(db, "decision", decision_id, "superseded", {
                "decision_id": decision_id,
                "original_statement": old["statement"],
                "original_source_conversation_id": old["source_conversation_id"],
                "original_source_message_id": old["source_message_id"],
                "superseded_by_decision_id": superseded_by_decision_id,
                "evidence": evidence,
                "confirmed_by_user": bool(old["confirmed_by_user"]),
                "status": "superseded",
            })
            return True

    def get_decision(self, decision_id: str) -> dict | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM user_decisions WHERE decision_id=?", (decision_id,)).fetchone()
        return self._row(row)

    def list_decisions(self, status: str | None = None) -> list[dict]:
        query = "SELECT * FROM user_decisions"
        params: tuple = ()
        if status is not None:
            query += " WHERE status=?"
            params = (status,)
        query += " ORDER BY decided_at, decision_id"
        with self._connect() as db:
            return [self._row(row) for row in db.execute(query, params).fetchall()]

    def save_relation(self, relation: ConversationRelation) -> None:
        if relation.source_conversation_id == relation.target_conversation_id:
            raise ValueError("A conversation cannot be related to itself")
        if not 0 <= relation.confidence <= 1:
            raise ValueError("confidence must be between 0 and 1")
        now = self._now()
        with self._connect() as db:
            existing = db.execute("SELECT * FROM conversation_relations WHERE relation_id=?", (relation.relation_id,)).fetchone()
            if existing and (
                existing["source_conversation_id"] == relation.source_conversation_id
                and existing["target_conversation_id"] == relation.target_conversation_id
                and existing["relation_type"] == relation.relation_type
                and existing["evidence_json"] == self._json(relation.evidence)
                and existing["confidence"] == relation.confidence
                and bool(existing["reviewed_by_user"]) == relation.reviewed_by_user
            ):
                return
            if existing and existing["reviewed_by_user"]:
                raise ValueError("Reviewed relation is immutable without an explicit reviewed migration")
            db.execute("""
                INSERT INTO conversation_relations (
                    relation_id, source_conversation_id, target_conversation_id, relation_type,
                    evidence_json, confidence, reviewed_by_user, created_at, updated_at, schema_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(relation_id) DO UPDATE SET
                    source_conversation_id=excluded.source_conversation_id,
                    target_conversation_id=excluded.target_conversation_id,
                    relation_type=excluded.relation_type, evidence_json=excluded.evidence_json,
                    confidence=excluded.confidence, reviewed_by_user=excluded.reviewed_by_user,
                    updated_at=excluded.updated_at, schema_version=excluded.schema_version
            """, (
                relation.relation_id, relation.source_conversation_id, relation.target_conversation_id,
                relation.relation_type, self._json(relation.evidence), relation.confidence,
                int(relation.reviewed_by_user), now, now, self.SCHEMA_VERSION,
            ))
            self._record_history(db, "relation", relation.relation_id, "saved", {
                "source_conversation_id": relation.source_conversation_id,
                "target_conversation_id": relation.target_conversation_id,
                "relation_type": relation.relation_type, "evidence": relation.evidence,
                "confidence": relation.confidence, "reviewed_by_user": relation.reviewed_by_user,
            })

    def list_relations(self, conversation_id: str | None = None) -> list[dict]:
        query = "SELECT * FROM conversation_relations"
        params: tuple = ()
        if conversation_id is not None:
            query += " WHERE source_conversation_id=? OR target_conversation_id=?"
            params = (conversation_id, conversation_id)
        query += " ORDER BY source_conversation_id, target_conversation_id, relation_type"
        with self._connect() as db:
            rows = [dict(row) for row in db.execute(query, params).fetchall()]
        for row in rows:
            row["evidence"] = json.loads(row.pop("evidence_json"))
            row["reviewed_by_user"] = bool(row["reviewed_by_user"])
        return rows

    @staticmethod
    def _normalize_iso_timestamp(value: str, field_name: str) -> tuple[datetime, str]:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field_name} must be a non-empty ISO-8601 timestamp")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{field_name} must be an ISO-8601 timestamp") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError(f"{field_name} must include an explicit timezone")
        utc_value = parsed.astimezone(timezone.utc)
        return utc_value, utc_value.isoformat(timespec="microseconds").replace("+00:00", "Z")

    @staticmethod
    def _validate_verified_source(fact: VerifiedFact) -> str | None:
        """Validate internal provenance links, not external existence or authenticity."""
        source_sha = fact.source_sha
        if source_sha is not None:
            if not isinstance(source_sha, str) or not re.fullmatch(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})", source_sha):
                raise ValueError("source_sha must be a full 40- or 64-character hexadecimal digest")
            source_sha = source_sha.lower()
        evidence = fact.evidence
        if type(evidence) is not list or not evidence or any(type(item) is not str or not item.strip() for item in evidence):
            raise ValueError("evidence must be a non-empty list[str] of evidence references")
        evidence_text = "\n".join(evidence).lower()
        source_ref = fact.source_ref.strip()
        if fact.source_type == "git_commit":
            if source_sha is None:
                raise ValueError("repository, CI, test and file-snapshot facts require a full commit or content SHA")
            match = re.search(r"/commit/([a-fA-F0-9]{40}|[a-fA-F0-9]{64})$", source_ref)
            if not match or source_sha != match.group(1).lower():
                raise ValueError("git_commit source_ref must identify the same source_sha")
            if f"commit:{source_sha}" not in evidence_text and source_ref.lower() not in evidence_text:
                raise ValueError("git_commit evidence must reference source_ref and source_sha")
        elif fact.source_type in {"workflow_run", "test_run"}:
            match = re.search(r"/actions/runs/(\d+)$", source_ref)
            if fact.source_type == "test_run" and not match:
                match = re.fullmatch(r"test-run:([A-Za-z0-9._-]{3,128})", source_ref)
            if not match:
                raise ValueError(f"{fact.source_type} source_ref must identify a canonical run")
            run_ref = match.group(0) if source_ref.startswith("http") else f"test-run:{match.group(1)}"
            evidence_run_ref = f"workflow:{match.group(1)}" if fact.source_type == "workflow_run" else f"test-run:{match.group(1)}"
            if run_ref.lower() not in evidence_text and evidence_run_ref.lower() not in evidence_text:
                raise ValueError(f"{fact.source_type} evidence must reference its source run")
            if source_sha is None or f"commit:{source_sha}" not in evidence_text:
                raise ValueError(f"{fact.source_type} evidence must bind the run to source_sha")
        elif fact.source_type == "file_snapshot":
            if source_sha is None or source_ref.lower() not in evidence_text or source_sha not in evidence_text:
                raise ValueError("file_snapshot evidence must reference source_ref and source_sha")
        elif fact.source_type == "runtime_probe":
            if not re.fullmatch(r"mission:[A-Za-z0-9][A-Za-z0-9._-]{5,127}", source_ref):
                raise ValueError("runtime_probe source_ref must be a canonical mission:<id> reference")
            if source_ref.lower() not in evidence_text or "#probe:" not in evidence_text:
                raise ValueError("runtime_probe evidence must reference its mission and probe")
        else:
            raise ValueError("unsupported verified-fact source type")
        return source_sha

    def save_verified_fact(self, fact: VerifiedFact, *, project_id: str | None = None) -> None:
        """Validate internal evidence links; this is not external attestation.

        Only a trusted operator or trusted evidence adapter may call this method.
        It does not query GitHub, execute probes, inspect files, or authenticate verified_by.
        """
        required = {"fact_id": fact.fact_id, "subject": fact.subject, "statement": fact.statement, "source_ref": fact.source_ref, "verified_by": fact.verified_by}
        if any(type(value) is not str or not value.strip() for value in required.values()):
            raise ValueError("fact_id, subject, statement, source_ref and verified_by must be non-empty strings")
        if type(fact.scope) is not str or fact.scope not in {"repository", "ci", "test", "runtime"}:
            raise ValueError("unsupported verified-fact scope")
        expected_scope = {"git_commit": "repository", "file_snapshot": "repository", "workflow_run": "ci", "test_run": "test", "runtime_probe": "runtime"}
        if type(fact.source_type) is not str or fact.source_type not in expected_scope:
            raise ValueError("verified facts require technical evidence, not conversation or AI sources")
        if fact.scope != expected_scope[fact.source_type]:
            raise ValueError("verified-fact scope must match its technical evidence source")
        if type(fact.supersedes) is not list or any(type(item) is not str or not item.strip() for item in fact.supersedes):
            raise ValueError("supersedes must be a list[str] of prior fact IDs")
        if len(set(fact.supersedes)) != len(fact.supersedes) or fact.fact_id in fact.supersedes:
            raise ValueError("supersedes must contain unique prior fact IDs and cannot reference itself")
        if type(fact.confidence) not in {int, float} or not 0 <= fact.confidence <= 1:
            raise ValueError("confidence must be a numeric value between 0 and 1 (bool is not accepted)")
        if isinstance(fact.confidence, float) and not math.isfinite(fact.confidence):
            raise ValueError("confidence must be finite")
        source_sha = self._validate_verified_source(fact)
        observed_time, observed_at_utc = self._normalize_iso_timestamp(fact.observed_at, "observed_at")
        verified_time, verified_at_utc = self._normalize_iso_timestamp(fact.verified_at, "verified_at")
        if verified_time < observed_time:
            raise ValueError("verified_at cannot precede observed_at")
        if observed_time > datetime.now(timezone.utc) or verified_time > datetime.now(timezone.utc):
            raise ValueError("verified-fact timestamps cannot be in the future")
        payload = {"fact_id": fact.fact_id, "subject": fact.subject, "statement": fact.statement, "scope": fact.scope,
                   "source_type": fact.source_type, "source_ref": fact.source_ref, "source_sha": source_sha,
                   "observed_at": observed_at_utc, "verified_at": verified_at_utc, "verified_by": fact.verified_by,
                   "evidence": fact.evidence, "supersedes": fact.supersedes, "confidence": fact.confidence}
        project_id = self._prepare_project_binding(project_id)
        now = self._now()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM verified_facts WHERE fact_id=?", (fact.fact_id,)).fetchone()
            if existing is not None:
                saved = dict(existing)
                saved["evidence"] = json.loads(saved.pop("evidence_json"))
                saved["supersedes"] = json.loads(saved.pop("supersedes_json"))
                saved.pop("created_at", None)
                saved.pop("schema_version", None)
                if saved == payload:
                    self._bind_project_in_transaction(db, "verified_fact", fact.fact_id, project_id)
                    return
                raise ValueError("Verified facts are immutable; record a new fact_id for a new observation")
            for previous_id in fact.supersedes:
                previous = db.execute("SELECT subject, scope, observed_at FROM verified_facts WHERE fact_id=?", (previous_id,)).fetchone()
                if previous is None:
                    raise ValueError("superseded verified fact does not exist")
                if previous["subject"] != fact.subject or previous["scope"] != fact.scope:
                    raise ValueError("a verified fact can only supersede an observation for the same subject and scope")
                previous_time = datetime.fromisoformat(previous["observed_at"].replace("Z", "+00:00"))
                if observed_time < previous_time:
                    raise ValueError("successor observed_at cannot precede its predecessor")
            db.execute("""
                INSERT INTO verified_facts (fact_id, subject, statement, scope, source_type, source_ref, source_sha,
                    observed_at, verified_at, verified_by, evidence_json, supersedes_json, confidence, created_at, schema_version)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (fact.fact_id, fact.subject, fact.statement, fact.scope, fact.source_type, fact.source_ref, source_sha,
                  observed_at_utc, verified_at_utc, fact.verified_by, self._json(fact.evidence), self._json(fact.supersedes),
                  fact.confidence, now, self.SCHEMA_VERSION))
            db.execute("INSERT INTO verified_fact_history (fact_id, event_type, payload_json, created_at) VALUES (?, 'recorded', ?, ?)",
                       (fact.fact_id, self._json(payload), now))
            self._bind_project_in_transaction(db, "verified_fact", fact.fact_id, project_id)

    def get_verified_fact(self, fact_id: str) -> dict | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM verified_facts WHERE fact_id=?", (fact_id,)).fetchone()
        return self._row(row)

    def list_verified_facts(
        self, scope: str | None = None, limit: int = 100, subject: str | None = None
    ) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("verified-fact limit must be an integer between 1 and 500")
        if subject is not None and (type(subject) is not str or not subject.strip()):
            raise ValueError("verified-fact subject filter must be a non-empty string")
        query = "SELECT * FROM verified_facts"
        clauses: list[str] = []
        params: tuple = ()
        if scope is not None:
            if scope not in {"repository", "ci", "test", "runtime"}:
                raise ValueError("unsupported verified-fact scope")
            clauses.append("scope=?")
            params = (*params, scope)
        if subject is not None:
            # Filter before LIMIT so an older matching fact is not hidden
            # behind newer unrelated facts. Subjects are ASCII identifiers.
            clauses.append("instr(lower(subject), lower(?)) > 0")
            params = (*params, subject)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY observed_at DESC, fact_id LIMIT ?"
        params = (*params, limit)
        with self._connect() as db:
            rows = db.execute(query, params).fetchall()
        return [self._row(row) or {} for row in rows]

    def verified_fact_history(self, fact_id: str) -> list[dict]:
        with self._connect() as db:
            rows = db.execute("""
                SELECT event_no, fact_id, event_type, payload_json, created_at
                FROM verified_fact_history WHERE fact_id=? ORDER BY event_no
            """, (fact_id,)).fetchall()
        return [
            {**dict(row), "payload": json.loads(row["payload_json"])}
            for row in rows
        ]

    def create_review_task(
        self, *, task_id: str, item_type: str, item_id: str, reason: str,
        evidence: list[str] | None = None,
    ) -> dict:
        if not task_id.strip() or not item_id.strip() or not reason.strip():
            raise ValueError("task_id, item_id and reason are required")
        now = self._now()
        with self._connect() as db:
            inserted = db.execute("""
                INSERT INTO review_tasks (task_id, item_type, item_id, reason, status, evidence_json, created_at)
                VALUES (?, ?, ?, ?, 'open', ?, ?)
                ON CONFLICT(task_id) DO NOTHING
            """, (task_id, item_type, item_id, reason, self._json(evidence or []), now))
            row = db.execute("SELECT * FROM review_tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is not None and inserted.rowcount == 1:
                payload = dict(row)
                payload["evidence"] = json.loads(payload.pop("evidence_json"))
                self._record_history(db, "review_task", task_id, "created", payload)
        return self._row(row) or {}

    def resolve_review_task(self, task_id: str, *, resolution: str, evidence: list[str]) -> bool:
        if not resolution.strip() or not evidence:
            raise ValueError("resolution and evidence are required")
        with self._connect() as db:
            updated = db.execute("""
                UPDATE review_tasks SET status='resolved', resolution=?, evidence_json=?, resolved_at=?
                WHERE task_id=? AND status='open'
            """, (resolution, self._json(evidence), self._now(), task_id))
            if updated.rowcount == 1:
                row = db.execute("SELECT * FROM review_tasks WHERE task_id=?", (task_id,)).fetchone()
                self._record_history(db, "review_task", task_id, "resolved", dict(row))
            return updated.rowcount == 1

    def list_open_review_tasks(self) -> list[dict]:
        with self._connect() as db:
            rows = [dict(row) for row in db.execute(
                "SELECT * FROM review_tasks WHERE status='open' ORDER BY created_at, task_id"
            ).fetchall()]
        for row in rows:
            row["evidence"] = json.loads(row.pop("evidence_json"))
        return rows

    def summary(self) -> dict[str, int]:
        with self._connect() as db:
            result = {}
            for table, prefix in (
                ("user_intents", "intents"),
                ("ai_proposals", "proposals"),
                ("user_decisions", "decisions"),
                ("conversation_relations", "relations"),
                ("review_tasks", "review_tasks"),
                ("verified_facts", "verified_facts"),
            ):
                rows = db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
                result[prefix] = int(rows["n"])
            open_tasks = db.execute("SELECT COUNT(*) AS n FROM review_tasks WHERE status='open'").fetchone()
            result["review_tasks_open"] = int(open_tasks["n"])
            return result