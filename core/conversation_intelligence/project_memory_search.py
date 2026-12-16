from __future__ import annotations

import json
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
_PROJECT_ID = re.compile(r"^[a-z0-9][a-z0-9._/-]{1,127}$")
_TOKEN = re.compile(r"[^\W_][\w.-]{0,63}", re.UNICODE)
_BINDING_COLUMNS = {"record_type", "record_id", "project_id", "bound_at"}
_TERM_COLUMNS = {"project_id", "record_type", "record_id", "token"}


def canonical_project_id(project_id: str) -> str:
    """Canonical project identity is case-insensitive; no source inference is permitted."""
    if type(project_id) is not str:
        raise ValueError("project_id must be an explicit non-empty project/repository identifier")
    value = project_id.strip().casefold()
    if (not _PROJECT_ID.fullmatch(value) or ".." in value or "//" in value
            or value.startswith("/") or value.endswith("/")):
        raise ValueError("project_id must be a canonical explicit project/repository identifier")
    return value


class ProjectScopedMemorySearch:
    """Bounded local lexical search over explicitly project-bound knowledge records.

    Construct with read_only=True for query paths. That mode never creates files,
    directories, tables, indexes, or migrations.
    """

    MAX_QUERY_CHARS = 200
    MAX_TOKENS = 12
    MAX_LIMIT = 50

    def __init__(self, database_path: str | Path, *, read_only: bool = False):
        self.database_path = Path(database_path)
        self.read_only = read_only
        if not read_only:
            self.database_path.parent.mkdir(parents=True, exist_ok=True)
            self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            uri = self.database_path.resolve().as_uri() + "?mode=ro"
            db = sqlite3.connect(uri, uri=True, timeout=10)
        else:
            db = sqlite3.connect(str(self.database_path), timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=10000")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @staticmethod
    def _validate_existing_schema(db: sqlite3.Connection) -> None:
        expected = {
            "knowledge_project_bindings": _BINDING_COLUMNS,
            "knowledge_search_terms": _TERM_COLUMNS,
        }
        for table, required in expected.items():
            info = db.execute("PRAGMA table_info(" + table + ")").fetchall()
            columns = {row["name"] for row in info}
            if not required.issubset(columns):
                raise RuntimeError(f"incompatible {table} schema; refusing silent reuse")
            primary_key = [row["name"] for row in sorted(info, key=lambda row: row["pk"]) if row["pk"]]
            wanted = (["record_type", "record_id"] if table == "knowledge_project_bindings"
                      else ["project_id", "record_type", "record_id", "token"])
            if primary_key != wanted:
                raise RuntimeError(f"incompatible {table} primary key; refusing silent reuse")

    def _ensure_schema(self) -> None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = {
                row["name"] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "knowledge_project_bindings" in existing:
                info = db.execute("PRAGMA table_info(knowledge_project_bindings)").fetchall()
                if not _BINDING_COLUMNS.issubset({row["name"] for row in info}):
                    raise RuntimeError("incompatible knowledge_project_bindings schema; refusing silent reuse")
            else:
                db.execute("""
                    CREATE TABLE knowledge_project_bindings (
                        record_type TEXT NOT NULL CHECK(record_type IN ('intent','proposal','decision','verified_fact')),
                        record_id TEXT NOT NULL,
                        project_id TEXT NOT NULL,
                        bound_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                        PRIMARY KEY(record_type, record_id)
                    )
                """)
            if "knowledge_search_terms" in existing:
                info = db.execute("PRAGMA table_info(knowledge_search_terms)").fetchall()
                if not _TERM_COLUMNS.issubset({row["name"] for row in info}):
                    raise RuntimeError("incompatible knowledge_search_terms schema; refusing silent reuse")
            else:
                db.execute("""
                    CREATE TABLE knowledge_search_terms (
                        project_id TEXT NOT NULL,
                        record_type TEXT NOT NULL CHECK(record_type IN ('intent','proposal','decision','verified_fact')),
                        record_id TEXT NOT NULL,
                        token TEXT NOT NULL,
                        PRIMARY KEY(project_id, record_type, record_id, token)
                    )
                """)
            self._validate_existing_schema(db)
            db.execute("""
                CREATE INDEX IF NOT EXISTS ix_knowledge_project_bindings_project
                ON knowledge_project_bindings(project_id, record_type, record_id)
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS ix_knowledge_search_terms_lookup
                ON knowledge_search_terms(project_id, token, record_type, record_id)
            """)

    def bind_record(self, record_type: str, record_id: str, project_id: str) -> None:
        """Explicitly associate one existing record; repeated same-project bind refreshes its index."""
        if self.read_only:
            raise RuntimeError("read-only search instance cannot bind records")
        if record_type not in _RECORDS:
            raise ValueError("unsupported knowledge record type")
        if type(record_id) is not str or not record_id.strip() or len(record_id) > 200:
            raise ValueError("record_id must be a bounded non-empty string")
        project = canonical_project_id(project_id)
        table, id_column, text_columns = _RECORDS[record_type]
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT " + ", ".join(text_columns) + " FROM " + table + " WHERE " + id_column + "=?",
                (record_id,),
            ).fetchone()
            if row is None:
                raise ValueError("knowledge record does not exist")
            current = db.execute(
                "SELECT project_id FROM knowledge_project_bindings WHERE record_type=? AND record_id=?",
                (record_type, record_id),
            ).fetchone()
            if current is not None and current["project_id"] != project:
                raise ValueError("project binding is immutable; explicit reviewed migration is required")
            if current is None:
                db.execute(
                    "INSERT INTO knowledge_project_bindings(record_type,record_id,project_id) VALUES(?,?,?)",
                    (record_type, record_id, project),
                )
            db.execute(
                "DELETE FROM knowledge_search_terms WHERE project_id=? AND record_type=? AND record_id=?",
                (project, record_type, record_id),
            )
            text = " ".join(str(row[column] or "") for column in text_columns)
            tokens = {token.casefold() for token in _TOKEN.findall(text)}
            db.executemany(
                "INSERT INTO knowledge_search_terms(project_id,record_type,record_id,token) VALUES(?,?,?,?)",
                [(project, record_type, record_id, token) for token in sorted(tokens)],
            )

    def search(self, *, project_id: str, query: str, limit: int = 20) -> dict[str, Any]:
        project = canonical_project_id(project_id)
        if type(query) is not str or len(query) > self.MAX_QUERY_CHARS:
            raise ValueError("query must be a string of at most 200 characters")
        if type(limit) is not int or not 1 <= limit <= self.MAX_LIMIT:
            raise ValueError("limit must be an integer between 1 and 50")
        tokens = list(dict.fromkeys(token.casefold() for token in _TOKEN.findall(query)))[:self.MAX_TOKENS]
        if not query.strip() or not tokens:
            return {"items": [], "count": 0, "project_id": project, "query": query, "limit": limit,
                    "status": "empty_query", "source": "local_project_knowledge"}
        results: list[dict[str, Any]] = []
        placeholders = ",".join("?" for _ in tokens)
        with self._connect() as db:
            try:
                self._validate_existing_schema(db)
            except sqlite3.OperationalError:
                return {"items": [], "count": 0, "project_id": project, "query": query, "limit": limit,
                        "status": "index_unavailable", "source": "local_project_knowledge"}
            candidates = db.execute(
                "SELECT record_type, record_id, COUNT(DISTINCT token) AS matched_count "
                "FROM knowledge_search_terms WHERE project_id=? AND token IN (" + placeholders + ") "
                "GROUP BY record_type, record_id "
                "ORDER BY matched_count DESC, record_type, record_id LIMIT ?",
                (project, *tokens, min(limit * 20, 1000)),
            ).fetchall()
            for candidate in candidates:
                record_type = candidate["record_type"]
                table, id_column, text_columns = _RECORDS[record_type]
                row = db.execute(
                    "SELECT * FROM " + table + " WHERE " + id_column + "=?",
                    (candidate["record_id"],),
                ).fetchone()
                if row is None:
                    continue
                row_data = dict(row)
                haystack = " ".join(str(row_data[column] or "") for column in text_columns).casefold()
                matched = [token for token in tokens if token in haystack]
                if not matched:
                    continue
                record_id = row_data.pop(id_column)
                for key in ("supersedes_json", "evidence_json", "schema_version", "created_at", "updated_at"):
                    row_data.pop(key, None)
                row_data.pop("statement", None)
                row_data.pop("subject", None)
                results.append({
                    **row_data,
                    "record_type": record_type,
                    "record_id": record_id,
                    "project_id": project,
                    "text": " ".join(str(row[column] or "") for column in text_columns),
                    "matched_terms": matched,
                    "provenance": self._provenance(record_type, dict(row)),
                })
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
        try:
            evidence = json.loads(row.get("evidence_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            evidence = []
        return {"kind": "verified_fact", "scope": row.get("scope"), "source_type": row.get("source_type"),
                "source_ref": row.get("source_ref"), "source_sha": row.get("source_sha"),
                "observed_at": row.get("observed_at"), "verified_at": row.get("verified_at"),
                "verified_by": row.get("verified_by"), "evidence": evidence}
