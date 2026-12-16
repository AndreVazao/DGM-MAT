from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

_RECORDS = {
    "intent": ("user_intents", "intent_id", ("statement",)),
    "proposal": ("ai_proposals", "proposal_id", ("statement",)),
    "decision": ("user_decisions", "decision_id", ("statement",)),
    "verified_fact": ("verified_facts", "fact_id", ("subject", "statement")),
}
_PROJECT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{1,127}$")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,63}")


class ProjectScopedMemorySearch:
    """Local lexical search over explicitly project-bound knowledge records.

    Project membership is never inferred from conversation IDs, domains, text,
    or fact scopes. Existing records remain unsearchable until explicitly bound.
    """

    SCHEMA_VERSION = 1
    MAX_QUERY_CHARS = 200
    MAX_TOKENS = 12
    MAX_LIMIT = 50

    def __init__(self, database_path: str | Path):
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS knowledge_project_bindings (
                    record_type TEXT NOT NULL CHECK(record_type IN ('intent','proposal','decision','verified_fact')),
                    record_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    bound_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    PRIMARY KEY(record_type, record_id)
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS ix_knowledge_project_bindings_project
                ON knowledge_project_bindings(project_id, record_type, record_id)
            """)
            db.execute("PRAGMA user_version")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.database_path), timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=10000")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @staticmethod
    def _validate_project(project_id: str) -> str:
        if type(project_id) is not str:
            raise ValueError("project_id must be an explicit non-empty project/repository identifier")
        value = project_id.strip()
        if (not _PROJECT_ID.fullmatch(value) or ".." in value or "//" in value
                or value.startswith("/") or value.endswith("/")):
            raise ValueError("project_id must be a canonical explicit project/repository identifier")
        return value

    def bind_record(self, record_type: str, record_id: str, project_id: str) -> None:
        """Explicitly associate one existing record; never guesses membership."""
        if record_type not in _RECORDS:
            raise ValueError("unsupported knowledge record type")
        if type(record_id) is not str or not record_id.strip() or len(record_id) > 200:
            raise ValueError("record_id must be a bounded non-empty string")
        project = self._validate_project(project_id)
        table, id_column, _ = _RECORDS[record_type]
        with self._connect() as db:
            exists = db.execute(
                f"SELECT 1 FROM {table} WHERE {id_column}=?", (record_id,)
            ).fetchone()
            if exists is None:
                raise ValueError("knowledge record does not exist")
            current = db.execute(
                "SELECT project_id FROM knowledge_project_bindings WHERE record_type=? AND record_id=?",
                (record_type, record_id),
            ).fetchone()
            if current is not None:
                if current["project_id"] != project:
                    raise ValueError("project binding is immutable; explicit reviewed migration is required")
                return
            db.execute(
                "INSERT INTO knowledge_project_bindings(record_type,record_id,project_id) VALUES(?,?,?)",
                (record_type, record_id, project),
            )

    def search(self, *, project_id: str, query: str, limit: int = 20) -> dict[str, Any]:
        project = self._validate_project(project_id)
        if type(query) is not str or len(query) > self.MAX_QUERY_CHARS:
            raise ValueError("query must be a string of at most 200 characters")
        if type(limit) is not int or not 1 <= limit <= self.MAX_LIMIT:
            raise ValueError("limit must be an integer between 1 and 50")
        tokens = list(dict.fromkeys(token.casefold() for token in _TOKEN.findall(query)))
        if not query.strip() or not tokens:
            return {"items": [], "count": 0, "project_id": project, "query": query, "limit": limit,
                    "status": "empty_query", "source": "local_project_knowledge"}
        tokens = tokens[:self.MAX_TOKENS]
        results: list[dict[str, Any]] = []
        per_type_limit = limit
        with self._connect() as db:
            for record_type, (table, id_column, text_columns) in _RECORDS.items():
                selected = ", ".join(f"r.{column}" for column in text_columns)
                rows = db.execute(
                    f"""SELECT r.*, b.project_id FROM {table} r
                        JOIN knowledge_project_bindings b
                          ON b.record_type=? AND b.record_id=r.{id_column}
                        WHERE b.project_id=?
                        ORDER BY r.{id_column} LIMIT 500""",
                    (record_type, project),
                ).fetchall()
                for row in rows:
                    haystack = " ".join(str(row[column] or "") for column in text_columns).casefold()
                    matched = [token for token in tokens if token in haystack]
                    if not matched:
                        continue
                    item = dict(row)
                    item_id = item.pop(id_column)
                    item.pop("project_id", None)
                    item.pop("supersedes_json", None)
                    item.pop("evidence_json", None)
                    item.pop("schema_version", None)
                    item.pop("created_at", None)
                    item.pop("updated_at", None)
                    item.pop("statement", None)
                    item.pop("subject", None)
                    item.update({
                        "record_type": record_type,
                        "record_id": item_id,
                        "project_id": project,
                        "text": " ".join(str(row[column] or "") for column in text_columns),
                        "matched_terms": matched,
                        "provenance": self._provenance(record_type, dict(row)),
                    })
                    results.append(item)
        results.sort(key=lambda item: (-len(item["matched_terms"]), item["record_type"], item["record_id"]))
        page = results[:limit]
        return {"items": page, "count": len(page), "project_id": project, "query": query, "limit": limit,
                "status": "ok" if page else "no_results", "source": "local_project_knowledge"}

    @staticmethod
    def _provenance(record_type: str, row: dict[str, Any]) -> dict[str, Any]:
        if record_type == "intent":
            return {"kind": "user_intent", "source_conversation_id": row.get("source_conversation_id"),
                    "source_message_id": row.get("source_message_id"), "observed_at": row.get("observed_at"),
                    "reviewed_by_user": bool(row.get("reviewed_by_user"))}
        if record_type == "proposal":
            return {"kind": "ai_proposal", "source_conversation_id": row.get("source_conversation_id"),
                    "source_message_id": row.get("source_message_id"), "accepted": row.get("accepted"),
                    "decision_id": row.get("decision_id")}
        if record_type == "decision":
            return {"kind": "user_decision", "source_conversation_id": row.get("source_conversation_id"),
                    "source_message_id": row.get("source_message_id"), "decided_at": row.get("decided_at"),
                    "confirmed_by_user": bool(row.get("confirmed_by_user"))}
        return {"kind": "verified_fact", "scope": row.get("scope"), "source_type": row.get("source_type"),
                "source_ref": row.get("source_ref"), "source_sha": row.get("source_sha"),
                "observed_at": row.get("observed_at"), "verified_at": row.get("verified_at"),
                "verified_by": row.get("verified_by"), "evidence": row.get("evidence_json")}
