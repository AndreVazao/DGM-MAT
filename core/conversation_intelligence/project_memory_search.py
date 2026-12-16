from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterable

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


def project_memory_store_paths() -> list[tuple[str, Path]]:
    """Canonical typed knowledge stores; raw archives and domain JSON are intentionally excluded."""
    from core.storage.storage_manager import storage_manager
    from core.conversation_intelligence.verified_fact_consumer import verified_fact_database_path

    candidates = [
        ("cognition", verified_fact_database_path()),
        ("dgm_hub", storage_manager.base_path / "tasks" / "hub_meeting_observer.sqlite3"),
    ]
    try:
        from core.vault import VaultCatalog
        vault_root = Path(os.environ.get("DGM_VAULT_PATH") or VaultCatalog.default_root())
        candidates.append((
            "vault_chrome_knowledge",
            vault_root / "runtime" / "cognition" / "conversation_intelligence" / "knowledge.sqlite3",
        ))
    except (ImportError, OSError, RuntimeError, ValueError):
        pass

    unique: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for name, path in candidates:
        resolved = str(path.expanduser().resolve(strict=False))
        # Only case-insensitive filesystems may collapse paths differing by case.
        identity = resolved.casefold() if os.name == "nt" else resolved
        if identity in seen:
            continue
        seen.add(identity)
        unique.append((name, path))
    return unique


class ProjectScopedMemorySearch:
    """Bounded local lexical search over explicitly project-bound knowledge records.

    read_only=True opens existing databases in SQLite read-only mode and never
    creates files, directories, tables, indexes, or migrations.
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
            if not self.database_path.is_file():
                raise FileNotFoundError(self.database_path)
            wal_path = Path(str(self.database_path) + "-wal")
            shm_path = Path(str(self.database_path) + "-shm")
            if wal_path.exists() and not shm_path.exists():
                raise sqlite3.OperationalError(
                    "read-only WAL store has no existing shared-memory file; refusing a potentially mutating open"
                )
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
            "knowledge_project_bindings": (_BINDING_COLUMNS, ["record_type", "record_id"]),
            "knowledge_search_terms": (_TERM_COLUMNS, ["project_id", "record_type", "record_id", "token"]),
        }
        existing = {row["name"] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        for table, (required, wanted_pk) in expected.items():
            if table not in existing:
                raise LookupError("project search index has not been initialized")
            info = db.execute("PRAGMA table_info(" + table + ")").fetchall()
            columns = {row["name"] for row in info}
            if not required.issubset(columns):
                raise RuntimeError(f"incompatible {table} schema; refusing silent reuse")
            primary_key = [row["name"] for row in sorted(info, key=lambda row: row["pk"]) if row["pk"]]
            if primary_key != wanted_pk:
                raise RuntimeError(f"incompatible {table} primary key; refusing silent reuse")

    def _ensure_schema(self) -> None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = {row["name"] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            definitions = {
                "knowledge_project_bindings": ("""
                    CREATE TABLE knowledge_project_bindings (
                        record_type TEXT NOT NULL CHECK(record_type IN ('intent','proposal','decision','verified_fact')),
                        record_id TEXT NOT NULL,
                        project_id TEXT NOT NULL,
                        bound_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                        PRIMARY KEY(record_type, record_id)
                    )
                """, _BINDING_COLUMNS),
                "knowledge_search_terms": ("""
                    CREATE TABLE knowledge_search_terms (
                        project_id TEXT NOT NULL,
                        record_type TEXT NOT NULL CHECK(record_type IN ('intent','proposal','decision','verified_fact')),
                        record_id TEXT NOT NULL,
                        token TEXT NOT NULL,
                        PRIMARY KEY(project_id, record_type, record_id, token)
                    )
                """, _TERM_COLUMNS),
            }
            for table, (ddl, required) in definitions.items():
                if table not in existing:
                    db.execute(ddl)
                else:
                    columns = {row["name"] for row in db.execute(
                        "PRAGMA table_info(" + table + ")"
                    ).fetchall()}
                    if not required.issubset(columns):
                        raise RuntimeError(f"incompatible {table} schema; refusing silent reuse")
            self._validate_existing_schema(db)
            db.execute("""
                CREATE INDEX IF NOT EXISTS ix_knowledge_project_bindings_project
                ON knowledge_project_bindings(project_id, record_type, record_id)
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS ix_knowledge_search_terms_lookup
                ON knowledge_search_terms(project_id, token, record_type, record_id)
            """)

    @staticmethod
    def bind_record_in_transaction(
        db: sqlite3.Connection, record_type: str, record_id: str, project_id: str
    ) -> None:
        """Bind one already-written record inside its caller's SQLite transaction."""
        project = canonical_project_id(project_id)
        ProjectScopedMemorySearch._validate_existing_schema(db)
        if record_type not in _RECORDS:
            raise ValueError("unsupported knowledge record type")
        if type(record_id) is not str or not record_id.strip() or len(record_id) > 200:
            raise ValueError("record_id must be a bounded non-empty string")
        table, id_column, text_columns = _RECORDS[record_type]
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
        tokens = sorted({token.casefold() for token in _TOKEN.findall(
            " ".join(str(row[column] or "") for column in text_columns)
        )})
        db.execute(
            "INSERT OR IGNORE INTO knowledge_project_bindings(record_type,record_id,project_id) VALUES(?,?,?)",
            (record_type, record_id, project),
        )
        db.execute(
            "DELETE FROM knowledge_search_terms WHERE project_id=? AND record_type=? AND record_id=?",
            (project, record_type, record_id),
        )
        db.executemany(
            "INSERT INTO knowledge_search_terms(project_id,record_type,record_id,token) VALUES(?,?,?,?)",
            [(project, record_type, record_id, token) for token in tokens],
        )

    def validate_bindings_available(
        self, records: Iterable[tuple[str, str]], project_id: str
    ) -> None:
        """Preflight every immutable binding conflict before a multi-record producer writes."""
        if self.read_only:
            raise RuntimeError("read-only search instance cannot validate write bindings")
        project = canonical_project_id(project_id)
        requested = list(records)
        with self._connect() as db:
            self._validate_existing_schema(db)
            for record_type, record_id in requested:
                if record_type not in _RECORDS:
                    raise ValueError("unsupported knowledge record type")
                if type(record_id) is not str or not record_id.strip() or len(record_id) > 200:
                    raise ValueError("record_id must be a bounded non-empty string")
                current = db.execute(
                    "SELECT project_id FROM knowledge_project_bindings WHERE record_type=? AND record_id=?",
                    (record_type, record_id),
                ).fetchone()
                if current is not None and current["project_id"] != project:
                    raise ValueError(
                        "project binding is immutable; multi-record producer preflight rejected before writes"
                    )

    def bind_record(self, record_type: str, record_id: str, project_id: str) -> None:
        self.bind_records([(record_type, record_id)], project_id)

    def bind_records(self, records: Iterable[tuple[str, str]], project_id: str) -> None:
        """Atomically bind existing typed records to one explicit project."""
        if self.read_only:
            raise RuntimeError("read-only search instance cannot bind records")
        project = canonical_project_id(project_id)
        requested = list(records)
        if not requested:
            return
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._validate_existing_schema(db)
            # Validate every record and every immutable binding before writing any binding.
            for record_type, record_id in requested:
                if record_type not in _RECORDS:
                    raise ValueError("unsupported knowledge record type")
                if type(record_id) is not str or not record_id.strip() or len(record_id) > 200:
                    raise ValueError("record_id must be a bounded non-empty string")
                table, id_column, _ = _RECORDS[record_type]
                if db.execute("SELECT 1 FROM " + table + " WHERE " + id_column + "=?", (record_id,)).fetchone() is None:
                    raise ValueError("knowledge record does not exist")
                current = db.execute(
                    "SELECT project_id FROM knowledge_project_bindings WHERE record_type=? AND record_id=?",
                    (record_type, record_id),
                ).fetchone()
                if current is not None and current["project_id"] != project:
                    raise ValueError("project binding is immutable; explicit reviewed migration is required")
            for record_type, record_id in requested:
                self.bind_record_in_transaction(db, record_type, record_id, project)

    @staticmethod
    def store_requires_existing_shm(database_path: str | Path) -> bool:
        path = Path(database_path)
        return Path(str(path) + "-wal").exists() and not Path(str(path) + "-shm").exists()

    @staticmethod
    def store_has_knowledge(database_path: str | Path) -> bool:
        path = Path(database_path)
        if not path.is_file() or ProjectScopedMemorySearch.store_requires_existing_shm(path):
            return False
        try:
            uri = path.resolve().as_uri() + "?mode=ro"
            with sqlite3.connect(uri, uri=True, timeout=5) as db:
                names = {row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )}
            return bool(names.intersection({table for table, _, _ in _RECORDS.values()}))
        except sqlite3.Error:
            return False

    @staticmethod
    def store_is_unreadable(database_path: str | Path) -> bool:
        """True when a store file exists but is not a readable SQLite database.

        A missing file or a valid database without knowledge tables is not
        unreadable; it simply has nothing to search yet.
        """
        path = Path(database_path)
        if not path.is_file():
            return False
        try:
            uri = path.resolve().as_uri() + "?mode=ro"
            with sqlite3.connect(uri, uri=True, timeout=5) as db:
                db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            return False
        except sqlite3.Error:
            return True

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
            except LookupError:
                return {"items": [], "count": 0, "project_id": project, "query": query, "limit": limit,
                        "status": "index_unavailable", "source": "local_project_knowledge"}
            # Page through candidates until the limit is filled with records
            # whose current text still matches, so stale index rows cannot hide
            # valid records beyond the first candidate page. The scan stays
            # bounded even for a heavily stale index.
            batch_size = min(limit * 20, 1000)
            max_scanned = 10000
            offset = 0
            while len(results) < limit and offset < max_scanned:
                candidates = db.execute(
                    "SELECT t.record_type, t.record_id, COUNT(DISTINCT t.token) AS matched_count "
                    "FROM knowledge_search_terms AS t "
                    "JOIN knowledge_project_bindings AS b "
                    "ON b.record_type=t.record_type AND b.record_id=t.record_id AND b.project_id=t.project_id "
                    "WHERE t.project_id=? AND t.token IN (" + placeholders + ") "
                    "GROUP BY t.record_type, t.record_id "
                    "ORDER BY matched_count DESC, t.record_type, t.record_id LIMIT ? OFFSET ?",
                    (project, *tokens, batch_size, offset),
                ).fetchall()
                if not candidates:
                    break
                offset += len(candidates)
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
                    current_tokens = {
                        token.casefold()
                        for token in _TOKEN.findall(
                            " ".join(str(row_data[column] or "") for column in text_columns)
                        )
                    }
                    matched = [token for token in tokens if token in current_tokens]
                    if not matched:
                        continue
                    record_id = row_data.pop(id_column)
                    for key in ("supersedes_json", "evidence_json", "schema_version", "created_at", "updated_at"):
                        row_data.pop(key, None)
                    row_data.pop("statement", None)
                    row_data.pop("subject", None)
                    results.append({
                        **row_data, "record_type": record_type, "record_id": record_id,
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
