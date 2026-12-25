from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.conversation_intelligence.project_memory_search import canonical_project_id
from core.vault import VaultCatalog

_TOKEN = re.compile(r"[^\W_][\w.-]{0,63}", re.UNICODE)
_SUPPORTED_SCHEMAS = {
    "dgm-mat.vault-conversation.v1",
    "dgm-mat.chrome-conversation-capture.v1",
}
_MAX_FILES = 100
_MAX_FILE_BYTES = 2 * 1024 * 1024
_MAX_TOTAL_BYTES = 16 * 1024 * 1024
_MAX_MESSAGES = 5000
_MAX_MESSAGE_CHARS = 100_000
_MAX_TOTAL_TEXT_CHARS = 10_000_000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validated_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 128:
        raise ValueError("Vault message timestamp is invalid")
    return value


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


class VaultProjectAssignmentConflict(ValueError):
    """The source explicitly belongs to a different project."""


class VaultRawClassificationNotFound(LookupError):
    """The raw message is absent or not bound to the requested project."""


class VaultRawClassificationConflict(ValueError):
    """An explicit classification conflicts with existing evidence or role."""


class VaultRawEvidenceImporter:
    """Import immutable Vault messages as source evidence, never as typed knowledge."""

    def __init__(self, vault_root: str | Path | None = None) -> None:
        configured = vault_root or os.environ.get("DGM_VAULT_PATH") or VaultCatalog.default_root()
        self.root = Path(configured).expanduser().resolve()
        self.database_path = self.root / "runtime" / "raw_evidence.sqlite3"

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        runtime_dir = self.database_path.parent
        if runtime_dir.is_symlink() or self.database_path.is_symlink():
            raise ValueError("Vault raw evidence store must not be a symlink")
        if runtime_dir.exists():
            try:
                runtime_dir.resolve().relative_to(self.root)
            except ValueError as exc:
                raise ValueError("Vault raw evidence store escapes the Vault root") from exc
        if read_only:
            if not self.database_path.is_file():
                raise FileNotFoundError(self.database_path)
            uri = self.database_path.resolve().as_uri() + "?mode=ro"
            db = sqlite3.connect(uri, uri=True, timeout=10)
        else:
            self.database_path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(str(self.database_path), timeout=20)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=10000")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def _ensure_schema(self) -> None:
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS raw_evidence_sources (
                    source_sha256 TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    archive_relpath TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    conversation_count INTEGER NOT NULL,
                    message_count INTEGER NOT NULL,
                    imported_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_raw_evidence_sources_project
                    ON raw_evidence_sources(project_id, imported_at);
                CREATE TABLE IF NOT EXISTS raw_source_messages (
                    project_id TEXT NOT NULL,
                    source_sha256 TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    provider TEXT NOT NULL,
                    author TEXT NOT NULL,
                    message_text TEXT NOT NULL,
                    timestamp TEXT,
                    provenance_json TEXT NOT NULL,
                    search_text TEXT NOT NULL,
                    PRIMARY KEY(source_sha256, conversation_id, message_id),
                    FOREIGN KEY(source_sha256) REFERENCES raw_evidence_sources(source_sha256)
                );
                CREATE INDEX IF NOT EXISTS ix_raw_source_messages_project
                    ON raw_source_messages(project_id, conversation_id, sequence);
                CREATE TABLE IF NOT EXISTS raw_message_classifications (
                    source_sha256 TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('user_intent','ai_proposal','user_decision')),
                    classified_at TEXT NOT NULL,
                    operator_subject TEXT NOT NULL,
                    provenance_json TEXT NOT NULL,
                    PRIMARY KEY(source_sha256, conversation_id, message_id),
                    FOREIGN KEY(source_sha256, conversation_id, message_id)
                        REFERENCES raw_source_messages(source_sha256, conversation_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS ix_raw_message_classifications_project_kind
                    ON raw_message_classifications(project_id, kind, classified_at);
            """)

    @staticmethod
    def _safe_project_folder(project_id: str) -> str:
        return re.sub(r"[^a-zA-Z0-9._-]+", "-", project_id).strip(".-_").lower()

    def _walk_json_files(self, folder: Path) -> list[Path]:
        candidates: list[Path] = []
        if not folder.exists() or folder.is_symlink():
            return candidates
        root_resolved = self.root.resolve()
        for current, dirs, files in os.walk(folder, followlinks=False):
            current_path = Path(current)
            dirs[:] = sorted(name for name in dirs if not (current_path / name).is_symlink())
            for name in sorted(files):
                item = current_path / name
                if item.suffix.casefold() != ".json" or item.is_symlink():
                    continue
                try:
                    mode = item.lstat().st_mode
                except OSError:
                    continue
                if not stat.S_ISREG(mode):
                    continue
                resolved = item.resolve()
                try:
                    resolved.relative_to(root_resolved)
                except ValueError:
                    continue
                candidates.append(resolved)
                if len(candidates) > _MAX_FILES:
                    raise ValueError("Vault raw import exceeds the 100-file batch limit")
        return sorted(set(candidates), key=lambda path: str(path).casefold())

    def _project_candidate_files(self, project_id: str) -> list[Path]:
        folder = self.root / "projects" / self._safe_project_folder(project_id) / "conversations"
        return self._walk_json_files(folder)

    def _pool_folders(self) -> tuple[Path, Path]:
        return (
            self.root / "providers" / "browser-captures",
            self.root / "providers" / "chrome-imports",
        )

    def list_pool_sources(self) -> dict[str, Any]:
        """List bounded shared-pool source digests for explicit operator selection."""
        sources: list[dict[str, Any]] = []
        skipped_oversized: list[dict[str, Any]] = []
        total_bytes = 0
        for folder in self._pool_folders():
            for path in self._walk_json_files(folder):
                size = path.stat().st_size
                if size > _MAX_FILE_BYTES:
                    # Never silently hide pool material from the operator:
                    # oversized sources are not selectable, but are reported.
                    skipped_oversized.append({
                        "archive_relpath": path.relative_to(self.root).as_posix(),
                        "size_bytes": size,
                        "reason": "exceeds_2mib_per_file_limit",
                    })
                    continue
                total_bytes += size
                if total_bytes > _MAX_TOTAL_BYTES:
                    raise ValueError("Vault pool inventory exceeds the 16 MiB aggregate file limit")
                with path.open("rb") as stream:
                    raw = stream.read(_MAX_FILE_BYTES + 1)
                if len(raw) > _MAX_FILE_BYTES:
                    skipped_oversized.append({
                        "archive_relpath": path.relative_to(self.root).as_posix(),
                        "size_bytes": len(raw),
                        "reason": "exceeds_2mib_per_file_limit",
                    })
                    continue
                sources.append({
                    "source_sha256": _sha256(raw),
                    "archive_relpath": path.relative_to(self.root).as_posix(),
                    "size_bytes": len(raw),
                })
                if len(sources) > _MAX_FILES:
                    raise ValueError("Vault pool inventory exceeds the 100-file batch limit")
        # A digest is the selection identity; repeated copies appear once.
        unique = {item["source_sha256"]: item for item in sources}
        return {
            "status": "ok",
            "source": "local_vault_shared_pool",
            "read_only": True,
            "count": len(unique),
            "items": sorted(unique.values(), key=lambda item: item["archive_relpath"].casefold()),
            "sources_skipped_oversized": len(skipped_oversized),
            "skipped_oversized": sorted(
                skipped_oversized, key=lambda item: item["archive_relpath"].casefold()
            ),
        }

    def _candidate_files(self, project_id: str, selected_pool_source_sha256: list[str]) -> list[Path]:
        selected = set(selected_pool_source_sha256)
        candidates = self._project_candidate_files(project_id)
        if not selected:
            return candidates
        pool_candidates: list[Path] = []
        found: set[str] = set()
        total_bytes = 0
        for folder in self._pool_folders():
            for path in self._walk_json_files(folder):
                size = path.stat().st_size
                if size > _MAX_FILE_BYTES:
                    continue
                total_bytes += size
                if total_bytes > _MAX_TOTAL_BYTES:
                    raise ValueError("Vault pool selection exceeds the 16 MiB aggregate file limit")
                with path.open("rb") as stream:
                    raw = stream.read(_MAX_FILE_BYTES + 1)
                if len(raw) > _MAX_FILE_BYTES:
                    continue
                digest = _sha256(raw)
                if digest in selected:
                    found.add(digest)
                    pool_candidates.append(path)
        missing = selected - found
        if missing:
            raise ValueError("One or more explicitly selected shared-pool source SHA-256 values were not found")
        combined = sorted(set(candidates + pool_candidates), key=lambda path: str(path).casefold())
        if len(combined) > _MAX_FILES:
            raise ValueError("Vault raw import exceeds the 100-file batch limit")
        return combined

    def _parse_source(self, path: Path, raw: bytes, project_id: str) -> dict[str, Any] | None:
        try:
            payload = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Vault source is not valid UTF-8 JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("Vault source root must be an object")
        if payload.get("schema") not in _SUPPORTED_SCHEMAS:
            return None
        relative = path.relative_to(self.root).as_posix()
        parts = Path(relative).parts
        expected_folder = re.sub(r"[^a-zA-Z0-9._-]+", "-", project_id).strip(".-_").lower()
        if len(parts) >= 3 and parts[0] == "projects" and parts[1] != expected_folder:
            raise VaultProjectAssignmentConflict("Vault source belongs to a different project; no records were written")

        if payload["schema"] == "dgm-mat.vault-conversation.v1":
            conversations = [payload]
        else:
            conversations = payload.get("conversations")
            if not isinstance(conversations, list):
                raise ValueError("Chrome capture conversations must be a list")

        # Never contradict an explicit project assignment recorded in the
        # source itself; suggested/unassigned metadata is not trusted either.
        assignment = payload.get("project_assignment")
        declared = []
        if isinstance(assignment, dict) and assignment.get("status") == "explicit":
            declared.append(assignment.get("project_id"))
        if payload.get("project_id") is not None:
            declared.append(payload.get("project_id"))
        for value in declared:
            if not isinstance(value, str) or canonical_project_id(value) != project_id:
                raise VaultProjectAssignmentConflict("Vault source is explicitly assigned to a different project; no records were written")
        provider_default = payload.get("provider")
        if provider_default is not None and (not isinstance(provider_default, str) or len(provider_default) > 100):
            raise ValueError("Vault provider is missing or invalid")
        parsed_messages: list[dict[str, Any]] = []
        conversation_ids: set[str] = set()
        seen_message_keys: set[tuple[str, str]] = set()
        total_chars = 0
        for conversation in conversations:
            if not isinstance(conversation, dict):
                raise ValueError("Vault conversation entry must be an object")
            conversation_id = conversation.get("conversation_id") or conversation.get("id")
            provider = conversation.get("provider") or provider_default
            messages = conversation.get("messages")
            if not isinstance(conversation_id, str) or not conversation_id.strip() or len(conversation_id) > 500:
                raise ValueError("Vault conversation id is missing or invalid")
            if not isinstance(provider, str) or not provider.strip() or len(provider) > 100:
                raise ValueError("Vault provider is missing or invalid")
            if not isinstance(messages, list):
                raise ValueError("Vault conversation messages must be a list")
            conversation_ids.add(conversation_id)
            seen_ids: set[str] = set()
            for index, message in enumerate(messages):
                if not isinstance(message, dict):
                    raise ValueError("Vault message must be an object")
                message_id = message.get("message_id") or message.get("id") or str(index)
                author = message.get("author") or message.get("role") or "unknown"
                body = message.get("content")
                if not isinstance(message_id, str) or not message_id.strip() or len(message_id) > 500:
                    raise ValueError("Vault message id is missing or invalid")
                if message_id in seen_ids or (conversation_id, message_id) in seen_message_keys:
                    raise ValueError("Vault conversation contains duplicate message ids")
                seen_message_keys.add((conversation_id, message_id))
                if not isinstance(author, str) or not author.strip() or len(author) > 100:
                    raise ValueError("Vault message author is missing or invalid")
                if not isinstance(body, str) or len(body) > _MAX_MESSAGE_CHARS:
                    raise ValueError("Vault message text is missing or exceeds the per-message limit")
                seen_ids.add(message_id)
                total_chars += len(body)
                if total_chars > _MAX_TOTAL_TEXT_CHARS:
                    raise ValueError("Vault source exceeds the aggregate text limit")
                sequence = message.get("sequence", index)
                if type(sequence) is not int or not 0 <= sequence <= 100_000:
                    sequence = index
                parsed_messages.append({
                    "project_id": project_id,
                    "source_sha256": _sha256(raw),
                    "conversation_id": conversation_id,
                    "message_id": message_id,
                    "sequence": sequence,
                    "provider": provider.strip().casefold(),
                    "author": author,
                    "message_text": body,
                    "timestamp": _validated_timestamp(message.get("timestamp")),
                    "provenance": {
                        "source_kind": "vault_raw_archive",
                        "archive_relpath": relative,
                        "source_sha256": _sha256(raw),
                        "schema": payload["schema"],
                        "provider": provider.strip().casefold(),
                        "conversation_id": conversation_id,
                        "message_id": message_id,
                        "sequence": sequence,
                        "author": author,
                    },
                    "search_text": body.casefold(),
                })
                if len(parsed_messages) > _MAX_MESSAGES:
                    raise ValueError("Vault import exceeds the 5000-message batch limit")

        return {
            "source_sha256": _sha256(raw),
            "project_id": project_id,
            "archive_relpath": relative,
            "provider": str(provider_default or "mixed").casefold(),
            "conversation_count": len(conversation_ids),
            "messages": parsed_messages,
        }

    def import_project(
        self,
        project_id: str,
        *,
        selected_pool_source_sha256: list[str] | None = None,
    ) -> dict[str, Any]:
        project = canonical_project_id(project_id)
        selected = selected_pool_source_sha256 or []
        if not isinstance(selected, list) or len(selected) > _MAX_FILES:
            raise ValueError("At most 100 shared-pool sources may be selected")
        if any(not isinstance(value, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", value) for value in selected):
            raise ValueError("Selected shared-pool source identifiers must be SHA-256 hex digests")
        if len(set(value.casefold() for value in selected)) != len(selected):
            raise ValueError("Duplicate shared-pool source selections are not allowed")
        selected = [value.casefold() for value in selected]
        if not self.root.is_dir():
            raise FileNotFoundError("Vault root is unavailable")
        candidates = self._candidate_files(project, selected)
        prepared: list[dict[str, Any]] = []
        skipped_unsupported_by_sha: dict[str, dict[str, str]] = {}
        ignored_already_bound_by_sha: dict[str, dict[str, str]] = {}
        existing_bindings: dict[str, str] = {}
        if self.database_path.is_file():
            with self._connect(read_only=True) as db:
                try:
                    existing_bindings = {
                        row["source_sha256"]: row["project_id"]
                        for row in db.execute(
                            "SELECT source_sha256,project_id FROM raw_evidence_sources"
                        ).fetchall()
                    }
                except sqlite3.OperationalError as exc:
                    if "no such table" not in str(exc).casefold():
                        raise
        total_bytes = 0
        for path in candidates:
            size = path.stat().st_size
            if size > _MAX_FILE_BYTES:
                raise ValueError("Vault source exceeds the 2 MiB per-file limit")
            total_bytes += size
            if total_bytes > _MAX_TOTAL_BYTES:
                raise ValueError("Vault import exceeds the 16 MiB aggregate file limit")
            with path.open("rb") as stream:
                raw = stream.read(_MAX_FILE_BYTES + 1)
            if len(raw) > _MAX_FILE_BYTES:
                raise ValueError("Vault source exceeds the 2 MiB per-file limit")
            digest = _sha256(raw)
            bound_project = existing_bindings.get(digest)
            if bound_project and bound_project != project:
                ignored_already_bound_by_sha.setdefault(digest, {
                    "source_sha256": digest,
                    "archive_relpath": path.relative_to(self.root).as_posix(),
                    "bound_project_id": bound_project,
                })
                continue
            parsed = self._parse_source(path, raw, project)
            if parsed is not None:
                prepared.append(parsed)
            else:
                # Unsupported schema: report instead of a silent zero import.
                skipped_unsupported_by_sha.setdefault(digest, {
                    "source_sha256": digest,
                    "archive_relpath": path.relative_to(self.root).as_posix(),
                    "reason": "unsupported_schema",
                })

        ignored_already_bound = list(ignored_already_bound_by_sha.values())

        # The same immutable file may have been copied into more than one Vault
        # source folder. Collapse those copies before the transaction.
        unique_sources: dict[str, dict[str, Any]] = {}
        for source in prepared:
            unique_sources.setdefault(source["source_sha256"], source)
        prepared = list(unique_sources.values())
        batch_message_count = sum(len(source["messages"]) for source in prepared)
        batch_text_chars = sum(
            len(message["message_text"])
            for source in prepared for message in source["messages"]
        )
        if batch_message_count > _MAX_MESSAGES:
            raise ValueError("Vault import exceeds the 5000-message batch limit")
        if batch_text_chars > _MAX_TOTAL_TEXT_CHARS:
            raise ValueError("Vault import exceeds the 10,000,000-character batch limit")

        self._ensure_schema()
        inserted_sources = 0
        inserted_messages = 0
        duplicates = 0
        ignored_other_project: list[dict[str, str]] = list(ignored_already_bound)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # Preflight the entire batch before its first write. A source already
            # assigned elsewhere is reported and skipped, never allowed to poison
            # otherwise valid project-local imports.
            source_states: dict[str, str] = {}
            for source in prepared:
                existing = db.execute(
                    "SELECT project_id FROM raw_evidence_sources WHERE source_sha256=?",
                    (source["source_sha256"],),
                ).fetchone()
                if existing:
                    source_states[source["source_sha256"]] = existing["project_id"]
                    if existing["project_id"] != project:
                        ignored = {
                            "source_sha256": source["source_sha256"],
                            "archive_relpath": source["archive_relpath"],
                            "bound_project_id": existing["project_id"],
                        }
                        if ignored not in ignored_other_project:
                            ignored_other_project.append(ignored)
            for source in prepared:
                existing_project = source_states.get(source["source_sha256"])
                if existing_project and existing_project != project:
                    continue
                if existing_project == project:
                    duplicates += 1
                    continue
                db.execute("""
                    INSERT INTO raw_evidence_sources(
                        source_sha256,project_id,archive_relpath,provider,
                        conversation_count,message_count,imported_at
                    ) VALUES(?,?,?,?,?,?,?)
                """, (
                    source["source_sha256"], project, source["archive_relpath"],
                    source["provider"], source["conversation_count"],
                    len(source["messages"]), _now(),
                ))
                for message in source["messages"]:
                    db.execute("""
                        INSERT INTO raw_source_messages(
                            project_id,source_sha256,conversation_id,message_id,sequence,
                            provider,author,message_text,timestamp,provenance_json,search_text
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    """, (
                        project, source["source_sha256"], message["conversation_id"],
                        message["message_id"], message["sequence"], message["provider"],
                        message["author"], message["message_text"], message["timestamp"],
                        _json(message["provenance"]), message["search_text"],
                    ))
                    inserted_messages += 1
                inserted_sources += 1

        return {
            "status": "completed",
            "project_id": project,
            "sources_seen": len(prepared) + len(ignored_already_bound) + len(skipped_unsupported_by_sha),
            "sources_imported": inserted_sources,
            "sources_duplicate": duplicates,
            "sources_ignored_already_bound": len(ignored_other_project),
            "ignored_already_bound": ignored_other_project,
            "sources_skipped_unsupported": len(skipped_unsupported_by_sha),
            "skipped_unsupported": list(skipped_unsupported_by_sha.values()),
            "messages_imported": inserted_messages,
            "classification": "raw_source_evidence",
            "promoted_to_intent_proposal_decision": 0,
            "verified_facts_created": 0,
            "provider_contacted": False,
        }


    @staticmethod
    def _raw_record_id(source_sha256: str, conversation_id: str, message_id: str) -> str:
        payload = _json([source_sha256, conversation_id, message_id]).encode("utf-8")
        return "raw1_" + base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")

    @staticmethod
    def _parse_raw_record_id(record_id: str) -> tuple[str, str, str]:
        if not isinstance(record_id, str) or not record_id.startswith("raw1_") or len(record_id) > 1800:
            raise ValueError("record_id is invalid")
        token = record_id[5:]
        try:
            padded = token + ("=" * (-len(token) % 4))
            decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
            if base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=") != token:
                raise ValueError("record_id encoding is not canonical")
            values = json.loads(decoded.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("record_id is invalid") from exc
        if (
            not isinstance(values, list) or len(values) != 3
            or not isinstance(values[0], str) or not re.fullmatch(r"[a-fA-F0-9]{64}", values[0])
            or not isinstance(values[1], str) or not values[1] or len(values[1]) > 500
            or not isinstance(values[2], str) or not values[2] or len(values[2]) > 500
        ):
            raise ValueError("record_id is invalid")
        return values[0].casefold(), values[1], values[2]

    def list_unclassified(
        self,
        *,
        project_id: str,
        limit: int = 25,
        offset: int = 0,
        provider: str | None = None,
        source: str | None = None,
        role: str | None = None,
        excerpt_chars: int = 240,
    ) -> dict[str, Any]:
        """Read-only, deterministic page of raw messages not explicitly classified."""
        project = canonical_project_id(project_id)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be between 1 and 50")
        if type(offset) is not int or not 0 <= offset <= 100_000:
            raise ValueError("offset must be between 0 and 100000")
        if type(excerpt_chars) is not int or not 40 <= excerpt_chars <= 500:
            raise ValueError("excerpt_chars must be between 40 and 500")
        for name, value in (("provider", provider), ("role", role)):
            if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 100):
                raise ValueError(f"{name} filter is invalid")
        if source is not None and (
            not isinstance(source, str) or not re.fullmatch(r"(?:[a-fA-F0-9]{8,64}|.{1,240})", source)
        ):
            raise ValueError("source filter must be a SHA-256 prefix or source path fragment")
        if not self.database_path.is_file():
            return {
                "status": "index_unavailable", "project_id": project, "items": [],
                "count": 0, "limit": limit, "offset": offset, "read_only": True,
            }
        clauses = ["m.project_id=?"]
        params: list[Any] = [project]
        if provider is not None:
            clauses.append("lower(m.provider)=?")
            params.append(provider.strip().casefold())
        if role is not None:
            clauses.append("lower(m.author)=?")
            params.append(role.strip().casefold())
        if source is not None:
            if re.fullmatch(r"[a-fA-F0-9]{8,64}", source):
                clauses.append("lower(m.source_sha256) LIKE ?")
                params.append(source.casefold() + "%")
            else:
                clauses.append("instr(lower(s.archive_relpath), ?) > 0")
                params.append(source.casefold())
        where = " AND ".join(clauses)
        with self._connect(read_only=True) as db:
            classification_table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_message_classifications'"
            ).fetchone()
            if classification_table:
                join = (
                    "LEFT JOIN raw_message_classifications AS c ON "
                    "c.source_sha256=m.source_sha256 AND c.conversation_id=m.conversation_id "
                    "AND c.message_id=m.message_id AND c.project_id=m.project_id "
                )
                pending_clause = " AND c.source_sha256 IS NULL"
                count = db.execute(
                    "SELECT COUNT(*) FROM raw_source_messages AS m "
                    "JOIN raw_evidence_sources AS s ON s.source_sha256=m.source_sha256 "
                    + join + "WHERE " + where + pending_clause, tuple(params),
                ).fetchone()[0]
                rows = db.execute(
                    "SELECT m.project_id,m.source_sha256,m.conversation_id,m.message_id,m.sequence,"
                    "m.provider,m.author,m.message_text,m.timestamp,m.provenance_json,s.archive_relpath "
                    "FROM raw_source_messages AS m "
                    "JOIN raw_evidence_sources AS s ON s.source_sha256=m.source_sha256 "
                    + join + "WHERE " + where + pending_clause
                    + " ORDER BY m.source_sha256,m.conversation_id,m.sequence,m.message_id LIMIT ? OFFSET ?",
                    tuple([*params, limit, offset]),
                ).fetchall()
            else:
                count = db.execute(
                    "SELECT COUNT(*) FROM raw_source_messages AS m "
                    "JOIN raw_evidence_sources AS s ON s.source_sha256=m.source_sha256 "
                    "WHERE " + where, tuple(params),
                ).fetchone()[0]
                rows = db.execute(
                    "SELECT m.project_id,m.source_sha256,m.conversation_id,m.message_id,m.sequence,"
                    "m.provider,m.author,m.message_text,m.timestamp,m.provenance_json,s.archive_relpath "
                    "FROM raw_source_messages AS m "
                    "JOIN raw_evidence_sources AS s ON s.source_sha256=m.source_sha256 "
                    "WHERE " + where
                    + " ORDER BY m.source_sha256,m.conversation_id,m.sequence,m.message_id LIMIT ? OFFSET ?",
                    tuple([*params, limit, offset]),
                ).fetchall()
        items = []
        for row in rows:
            text = row["message_text"]
            provenance = json.loads(row["provenance_json"])
            items.append({
                "record_id": self._raw_record_id(
                    row["source_sha256"], row["conversation_id"], row["message_id"],
                ),
                "project_id": row["project_id"],
                "source_sha256": row["source_sha256"],
                "source": row["archive_relpath"],
                "conversation_id": row["conversation_id"],
                "message_id": row["message_id"],
                "sequence": row["sequence"],
                "provider": row["provider"],
                "role": row["author"],
                "excerpt": text[:excerpt_chars] + ("…" if len(text) > excerpt_chars else ""),
                "message_chars": len(text),
                "timestamp": row["timestamp"],
                "provenance": provenance,
                "kind": None,
                "verified": False,
            })
        return {
            "status": "ok" if items else "no_results",
            "project_id": project,
            "count": count,
            "limit": limit,
            "offset": offset,
            "next_offset": offset + len(items) if offset + len(items) < count else None,
            "items": items,
            "read_only": True,
            "provider_contacted": False,
        }

    def preview_classification_batch(
        self,
        *,
        project_id: str,
        items: list[dict[str, str]],
    ) -> dict[str, Any]:
        """Validate every record_id/kind pair without writing or creating schema."""
        project = canonical_project_id(project_id)
        allowed_kinds = {"user_intent", "ai_proposal", "user_decision"}
        if not isinstance(items, list) or not 1 <= len(items) <= 100:
            raise ValueError("Classification batch must contain between 1 and 100 items")
        normalized = []
        seen: set[tuple[str, str, str]] = set()
        for item in items:
            if not isinstance(item, dict) or set(item) != {"record_id", "kind"}:
                raise ValueError("Each classification pair must contain only record_id and kind")
            record_id, kind = item.get("record_id"), item.get("kind")
            if not isinstance(record_id, str):
                raise ValueError("record_id is invalid")
            if kind not in allowed_kinds:
                raise ValueError("kind must be exactly user_intent, ai_proposal or user_decision")
            if record_id in seen:
                raise ValueError("Duplicate record_id in classification batch")
            source_sha256, conversation_id, message_id = self._parse_raw_record_id(record_id)
            identity = (source_sha256, conversation_id, message_id)
            if identity in seen:
                raise ValueError("Duplicate raw message in classification batch")
            seen.add(identity)
            normalized.append({
                "record_id": record_id,
                "source_sha256": source_sha256,
                "conversation_id": conversation_id,
                "message_id": message_id,
                "kind": kind,
            })
        if not self.database_path.is_file():
            raise VaultRawClassificationNotFound("Raw source record does not exist in this project")
        prepared = []
        with self._connect(read_only=True) as db:
            has_classifications = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_message_classifications'"
            ).fetchone() is not None
            for item in normalized:
                raw = db.execute(
                    "SELECT m.project_id,m.author,m.provenance_json,m.provider,m.timestamp,m.sequence "
                    "FROM raw_source_messages AS m JOIN raw_evidence_sources AS s "
                    "ON s.source_sha256=m.source_sha256 "
                    "WHERE m.source_sha256=? AND m.conversation_id=? AND m.message_id=?",
                    (item["source_sha256"], item["conversation_id"], item["message_id"]),
                ).fetchone()
                if raw is None or raw["project_id"] != project:
                    raise VaultRawClassificationNotFound(
                        "Raw source message does not exist or is not bound to the requested project"
                    )
                role = raw["author"].strip().casefold()
                expected_role = "assistant" if item["kind"] == "ai_proposal" else "user"
                if role != expected_role:
                    raise VaultRawClassificationConflict(
                        f"Role/kind contradiction: {item['kind']} requires author role {expected_role}; no records were written"
                    )
                existing = None
                if has_classifications:
                    existing = db.execute(
                        "SELECT kind,project_id FROM raw_message_classifications WHERE source_sha256=? "
                        "AND conversation_id=? AND message_id=?",
                        (item["source_sha256"], item["conversation_id"], item["message_id"]),
                    ).fetchone()
                if existing and existing["project_id"] != project:
                    raise VaultRawClassificationNotFound(
                        "Existing classification is not bound to the requested project"
                    )
                if existing and existing["kind"] != item["kind"]:
                    raise VaultRawClassificationConflict(
                        "Raw message already has a different explicit classification; no records were written"
                    )
                prepared.append({
                    "record_id": item["record_id"],
                    "kind": item["kind"],
                    "role": raw["author"],
                    "provider": raw["provider"],
                    "sequence": raw["sequence"],
                    "timestamp": raw["timestamp"],
                    "already_classified": existing is not None,
                    "provenance": json.loads(raw["provenance_json"]),
                })
        return {
            "status": "valid",
            "project_id": project,
            "requested": len(normalized),
            "new_classifications": sum(not item["already_classified"] for item in prepared),
            "already_classified_idempotent": sum(item["already_classified"] for item in prepared),
            "verified_facts_created": 0,
            "raw_sources_modified": 0,
            "read_only": True,
            "items": prepared,
        }

    def classify_record_batch(
        self,
        *,
        project_id: str,
        items: list[dict[str, str]],
        operator_subject: str,
    ) -> dict[str, Any]:
        preview = self.preview_classification_batch(project_id=project_id, items=items)
        resolved = [
            {
                "source_sha256": self._parse_raw_record_id(item["record_id"])[0],
                "conversation_id": self._parse_raw_record_id(item["record_id"])[1],
                "message_id": self._parse_raw_record_id(item["record_id"])[2],
                "kind": item["kind"],
            }
            for item in items
        ]
        result = self.classify_messages(
            project_id=project_id, items=resolved, operator_subject=operator_subject,
        )
        return {**result, "preflight": preview, "atomic": True}

    def classify_messages(
        self,
        *,
        project_id: str,
        items: list[dict[str, str]],
        operator_subject: str = "operator",
    ) -> dict[str, Any]:
        """Explicitly classify a bounded batch of immutable raw messages."""
        project = canonical_project_id(project_id)
        allowed_kinds = {"user_intent", "ai_proposal", "user_decision"}
        if not isinstance(items, list) or not 1 <= len(items) <= 100:
            raise ValueError("Classification batch must contain between 1 and 100 items")
        if not isinstance(operator_subject, str) or not operator_subject.strip() or len(operator_subject) > 200:
            raise ValueError("Authenticated operator identity is invalid")

        normalized: list[dict[str, str]] = []
        seen: set[tuple[str, str, str]] = set()
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("Each classification item must be an object")
            source_sha256 = item.get("source_sha256")
            conversation_id = item.get("conversation_id")
            message_id = item.get("message_id")
            kind = item.get("kind")
            if not isinstance(source_sha256, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", source_sha256):
                raise ValueError("source_sha256 must be a SHA-256 hex digest")
            if not isinstance(conversation_id, str) or not conversation_id.strip() or len(conversation_id) > 500:
                raise ValueError("conversation_id is invalid")
            if not isinstance(message_id, str) or not message_id.strip() or len(message_id) > 500:
                raise ValueError("message_id is invalid")
            if kind not in allowed_kinds:
                raise ValueError("kind must be exactly user_intent, ai_proposal or user_decision")
            key = (source_sha256.casefold(), conversation_id, message_id)
            if key in seen:
                raise ValueError("Duplicate raw message in classification batch")
            seen.add(key)
            normalized.append({
                "source_sha256": source_sha256.casefold(),
                "conversation_id": conversation_id,
                "message_id": message_id,
                "kind": kind,
            })

        if not self.database_path.is_file():
            raise VaultRawClassificationNotFound("Raw source record does not exist in this project")
        # A single write transaction is used for preflight and insertion. Any
        # missing row, role contradiction or conflicting existing kind aborts
        # the entire batch before its first insert.
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            prepared: list[dict[str, str]] = []
            for item in normalized:
                raw = db.execute(
                    "SELECT m.project_id,m.author,m.provenance_json "
                    "FROM raw_source_messages AS m "
                    "JOIN raw_evidence_sources AS s ON s.source_sha256=m.source_sha256 "
                    "WHERE m.source_sha256=? AND m.conversation_id=? AND m.message_id=?",
                    (item["source_sha256"], item["conversation_id"], item["message_id"]),
                ).fetchone()
                if raw is None or raw["project_id"] != project:
                    raise VaultRawClassificationNotFound(
                        "Raw source message does not exist or is not bound to the requested project"
                    )
                role = raw["author"].strip().casefold()
                expected_role = "assistant" if item["kind"] == "ai_proposal" else "user"
                if role != expected_role:
                    raise VaultRawClassificationConflict(
                        f"Role/kind contradiction: {item['kind']} requires author role {expected_role}; no records were written"
                    )
                classification_table = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_message_classifications'"
                ).fetchone()
                existing = None
                if classification_table:
                    existing = db.execute(
                        "SELECT kind,project_id FROM raw_message_classifications "
                        "WHERE source_sha256=? AND conversation_id=? AND message_id=?",
                        (item["source_sha256"], item["conversation_id"], item["message_id"]),
                    ).fetchone()
                if existing and existing["project_id"] != project:
                    raise VaultRawClassificationNotFound(
                        "Existing classification is not bound to the requested project"
                    )
                if existing and existing["kind"] != item["kind"]:
                    raise VaultRawClassificationConflict(
                        "Raw message already has a different explicit classification; no records were written"
                    )
                provenance = json.loads(raw["provenance_json"])
                prepared.append({
                    **item,
                    "provenance_json": _json({
                        "source_kind": "raw_source_evidence",
                        "source_sha256": item["source_sha256"],
                        "conversation_id": item["conversation_id"],
                        "message_id": item["message_id"],
                        "project_id": project,
                        "raw_provenance": provenance,
                    }),
                    "existing": "yes" if existing else "no",
                })

            db.execute("""
                CREATE TABLE IF NOT EXISTS raw_message_classifications (
                    source_sha256 TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('user_intent','ai_proposal','user_decision')),
                    classified_at TEXT NOT NULL,
                    operator_subject TEXT NOT NULL,
                    provenance_json TEXT NOT NULL,
                    PRIMARY KEY(source_sha256, conversation_id, message_id),
                    FOREIGN KEY(source_sha256, conversation_id, message_id)
                        REFERENCES raw_source_messages(source_sha256, conversation_id, message_id)
                )
            """)
            db.execute(
                "CREATE INDEX IF NOT EXISTS ix_raw_message_classifications_project_kind "
                "ON raw_message_classifications(project_id, kind, classified_at)"
            )
            inserted = 0
            already_classified = 0
            for item in prepared:
                if item["existing"] == "yes":
                    already_classified += 1
                    continue
                db.execute(
                    "INSERT INTO raw_message_classifications("
                    "source_sha256,conversation_id,message_id,project_id,kind,"
                    "classified_at,operator_subject,provenance_json"
                    ") VALUES(?,?,?,?,?,?,?,?)",
                    (
                        item["source_sha256"], item["conversation_id"], item["message_id"],
                        project, item["kind"], _now(), operator_subject.strip(),
                        item["provenance_json"],
                    ),
                )
                inserted += 1
        return {
            "status": "completed",
            "project_id": project,
            "requested": len(normalized),
            "classified": inserted,
            "already_classified_idempotent": already_classified,
            "verified_facts_created": 0,
            "raw_sources_modified": 0,
            "atomic": True,
        }

    def search_classified(
        self,
        *,
        project_id: str,
        kind: str,
        query: str = "",
        limit: int | None = 20,
    ) -> dict[str, Any]:
        """Search classified records; None pages the complete deterministic result set."""
        project = canonical_project_id(project_id)
        if kind not in {"user_intent", "ai_proposal", "user_decision"}:
            raise ValueError("kind must be exactly user_intent, ai_proposal or user_decision")
        if type(query) is not str or len(query) > 200:
            raise ValueError("query must be at most 200 characters")
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 50):
            raise ValueError("limit must be between 1 and 50, or None for complete internal search")
        if not self.database_path.is_file():
            return {"status": "index_unavailable", "project_id": project, "kind": kind, "items": [], "count": 0}
        with self._connect(read_only=True) as db:
            table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_message_classifications'"
            ).fetchone()
        if table is None:
            return {
                "status": "classification_index_unavailable",
                "project_id": project,
                "kind": kind,
                "items": [],
                "count": 0,
                "read_only": True,
            }
        tokens = list(dict.fromkeys(token.casefold() for token in _TOKEN.findall(query)))[:12]
        clauses = ["c.project_id=?", "c.kind=?"]
        params: list[Any] = [project, kind]
        if tokens:
            clauses.append("(" + " OR ".join("instr(m.search_text, ?) > 0" for _ in tokens) + ")")
            params.extend(tokens)
        page_size = 250
        rows = []
        offset = 0
        with self._connect(read_only=True) as db:
            while True:
                page = db.execute(
                    "SELECT c.project_id,c.kind,c.classified_at,c.operator_subject,"
                    "c.provenance_json,m.source_sha256,m.conversation_id,m.message_id,"
                    "m.sequence,m.provider,m.author,m.message_text,m.timestamp "
                    "FROM raw_message_classifications AS c "
                    "JOIN raw_source_messages AS m ON "
                    "m.source_sha256=c.source_sha256 AND m.conversation_id=c.conversation_id "
                    "AND m.message_id=c.message_id AND m.project_id=c.project_id "
                    "WHERE " + " AND ".join(clauses) +
                    " ORDER BY c.classified_at,c.source_sha256,c.conversation_id,c.message_id LIMIT ? OFFSET ?",
                    tuple([*params, page_size, offset]),
                ).fetchall()
                rows.extend(page)
                if len(page) < page_size or (limit is not None and len(rows) >= limit):
                    break
                offset += len(page)
            if limit is not None:
                rows = rows[:limit]
        items = [{
            "record_type": "classified_raw_evidence",
            "kind": row["kind"],
            "verified_fact": False,
            "project_id": row["project_id"],
            "source_sha256": row["source_sha256"],
            "conversation_id": row["conversation_id"],
            "message_id": row["message_id"],
            "sequence": row["sequence"],
            "provider": row["provider"],
            "author": row["author"],
            "text": row["message_text"],
            "timestamp": row["timestamp"],
            "classified_at": row["classified_at"],
            "classified_by": row["operator_subject"],
            "provenance": json.loads(row["provenance_json"]),
        } for row in rows]
        return {
            "status": "ok" if items else "no_results",
            "project_id": project,
            "kind": kind,
            "query": query,
            "count": len(items),
            "items": items,
            "source": "local_vault_explicit_classification",
            "read_only": True,
            "provider_contacted": False,
        }

    def search(self, *, project_id: str, query: str, limit: int = 20) -> dict[str, Any]:
        project = canonical_project_id(project_id)
        if type(query) is not str or len(query) > 200:
            raise ValueError("query must be at most 200 characters")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be between 1 and 50")
        tokens = list(dict.fromkeys(token.casefold() for token in _TOKEN.findall(query)))[:12]
        if not tokens:
            return {"status": "empty_query", "project_id": project, "items": [], "count": 0}
        if not self.database_path.is_file():
            return {"status": "index_unavailable", "project_id": project, "items": [], "count": 0}
        with self._connect(read_only=True) as db:
            rows = db.execute(
                "SELECT project_id,source_sha256,conversation_id,message_id,sequence,provider,author,"
                "message_text,timestamp,provenance_json FROM raw_source_messages "
                "WHERE project_id=? AND (" + " OR ".join(
                    "instr(search_text, ?) > 0" for _ in tokens
                ) + ") ORDER BY conversation_id,sequence LIMIT ?",
                (project, *tokens, limit),
            ).fetchall()
        items = []
        for row in rows:
            provenance = json.loads(row["provenance_json"])
            items.append({
                "record_type": "raw_source_evidence",
                "classification": "unclassified",
                "verified_fact": False,
                "project_id": project,
                "source_sha256": row["source_sha256"],
                "conversation_id": row["conversation_id"],
                "message_id": row["message_id"],
                "sequence": row["sequence"],
                "provider": row["provider"],
                "author": row["author"],
                "text": row["message_text"],
                "timestamp": row["timestamp"],
                "provenance": provenance,
            })
        return {
            "status": "ok" if items else "no_results",
            "project_id": project,
            "query": query,
            "count": len(items),
            "items": items,
            "source": "local_vault_raw_evidence",
            "read_only": True,
            "provider_contacted": False,
        }
