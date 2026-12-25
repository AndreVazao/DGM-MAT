"""Operator-selected ChatGPT export ingestion as project-scoped raw evidence."""
from __future__ import annotations
import hashlib, json, math, os, re, sqlite3, stat, tempfile, zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from core.conversation_intelligence.project_memory_search import canonical_project_id
from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawEvidenceImporter
from core.recovery.chatgpt_export_importer import ChatGPTExportError, _iter_json_array

_MAX_EXPORT_BYTES = 256 * 1024 * 1024
_MAX_ZIP_ENTRIES = 256
_MAX_ZIP_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
_MAX_ZIP_MEMBER_BYTES = 256 * 1024 * 1024
_MAX_ZIP_COMPRESSION_RATIO = 100
_MAX_CONVERSATIONS = 5000
_MAX_SELECTED_CONVERSATIONS = 100
_MAX_MESSAGES_PER_CONVERSATION = 5000
_IMPORT_BATCH_MESSAGES = 100
_MAX_MESSAGE_CHARS = 100_000
_PREVIEW_DEFAULT_LIMIT = 50
_PREVIEW_MAX_LIMIT = 100


class ChatGPTExportRawImportConflict(ValueError):
    """The exact export digest is already assigned to another project."""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _allowlisted_file(source_path: str) -> Path:
    if not isinstance(source_path, str) or not source_path.strip():
        raise ValueError("source_path is required")
    candidate = Path(source_path).expanduser()
    if not candidate.is_absolute():
        raise ValueError("source_path must be an absolute local path")
    configured = os.environ.get("DGM_CHATGPT_EXPORT_IMPORT_ROOTS", "").strip()
    if not configured:
        raise PermissionError("No ChatGPT export import directory is configured in the local path allowlist")
    candidate_lexical = Path(os.path.abspath(str(candidate)))
    for configured_root in configured.split(os.pathsep):
        if not configured_root.strip():
            continue
        root_input = Path(configured_root).expanduser()
        if root_input.is_symlink() or not root_input.exists() or not root_input.is_dir():
            continue
        root = root_input.resolve(strict=True)
        try:
            relative = candidate_lexical.relative_to(root)
        except ValueError:
            continue
        current = root
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                raise PermissionError("Selected export path contains a symlink")
        try:
            resolved = candidate_lexical.resolve(strict=True)
            mode = candidate_lexical.lstat().st_mode
        except OSError as exc:
            raise FileNotFoundError("Selected export file is unavailable") from exc
        if resolved != candidate_lexical or not stat.S_ISREG(mode):
            raise PermissionError("Selected export must be a regular file without symlink components")
        if resolved.suffix.casefold() not in {".json", ".zip"}:
            raise ValueError("Selected export must be a .json or .zip file")
        if resolved.suffix.casefold() == ".json" and resolved.name.casefold() != "conversations.json":
            raise ValueError("JSON export filename must be conversations.json")
        return resolved
    raise PermissionError("Selected export is outside DGM_CHATGPT_EXPORT_IMPORT_ROOTS")


def _copy_snapshot(source: Path, destination: Path) -> str:
    before = source.stat()
    if before.st_size <= 0 or before.st_size > _MAX_EXPORT_BYTES:
        raise ValueError("Selected export is empty or exceeds the 256 MiB source limit")
    digest, copied = hashlib.sha256(), 0
    with source.open("rb") as src, destination.open("xb") as dst:
        while True:
            chunk = src.read(1024 * 1024)
            if not chunk:
                break
            copied += len(chunk)
            if copied > _MAX_EXPORT_BYTES:
                raise ValueError("Selected export exceeds the 256 MiB source limit")
            digest.update(chunk)
            dst.write(chunk)
        dst.flush()
        os.fsync(dst.fileno())
    after = source.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
        raise ValueError("Selected export changed while it was being snapshotted")
    if copied != before.st_size:
        raise ValueError("Selected export size changed while it was being snapshotted")
    return digest.hexdigest()


def _safe_zip_member_name(name: str) -> str:
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ValueError("ZIP contains an invalid member name")
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ValueError("ZIP contains an absolute or drive-qualified member path")
    if any(part in {"", ".", ".."} for part in normalized.rstrip("/").split("/")):
        raise ValueError("ZIP contains a traversal or non-canonical member path")
    return normalized


def _stage_zip_conversations(zip_path: Path, destination: Path) -> None:
    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            entries = archive.infolist()
            if not entries or len(entries) > _MAX_ZIP_ENTRIES:
                raise ValueError("ZIP entry count must be between 1 and 256")
            seen_names, candidates, total_uncompressed = set(), [], 0
            for info in entries:
                normalized = _safe_zip_member_name(info.filename)
                folded = normalized.casefold()
                if folded in seen_names:
                    raise ValueError("ZIP contains duplicate member paths")
                seen_names.add(folded)
                if info.flag_bits & 0x1:
                    raise ValueError("Encrypted ZIP members are not supported")
                mode = (info.external_attr >> 16) & 0xFFFF
                file_type = stat.S_IFMT(mode)
                if file_type and file_type not in {stat.S_IFREG, stat.S_IFDIR}:
                    raise ValueError("ZIP symlinks and special-file entries are not allowed")
                if info.file_size < 0 or info.compress_size < 0:
                    raise ValueError("ZIP contains invalid member sizes")
                total_uncompressed += info.file_size
                if total_uncompressed > _MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise ValueError("ZIP exceeds the 512 MiB aggregate uncompressed-size limit")
                if info.file_size > _MAX_ZIP_MEMBER_BYTES:
                    raise ValueError("ZIP member exceeds the 256 MiB uncompressed-size limit")
                if info.file_size and info.compress_size == 0:
                    raise ValueError("ZIP member has an invalid compression ratio")
                if info.compress_size and info.file_size / info.compress_size > _MAX_ZIP_COMPRESSION_RATIO:
                    raise ValueError("ZIP member exceeds the 100:1 compression-ratio limit")
                if not info.is_dir() and Path(normalized).name.casefold() == "conversations.json":
                    candidates.append(info)
            if len(candidates) != 1:
                raise ValueError(f"ZIP must contain exactly one conversations.json member; found {len(candidates)}")
            member, copied = candidates[0], 0
            with archive.open(member, "r") as src, destination.open("xb") as dst:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    copied += len(chunk)
                    if copied > _MAX_ZIP_MEMBER_BYTES:
                        raise ValueError("conversations.json exceeded the 256 MiB streaming limit")
                    dst.write(chunk)
                dst.flush()
                os.fsync(dst.fileno())
            if copied != member.file_size:
                raise ValueError("ZIP conversations.json size does not match its directory entry")
    except zipfile.BadZipFile as exc:
        raise ValueError("Selected ZIP is malformed or corrupt") from exc


def _mapping_timestamp_key(message: dict[str, Any]) -> float:
    """Return a sortable numeric timestamp; missing or invalid values sort last."""
    value = message.get("create_time", message.get("timestamp"))
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return math.inf
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return math.inf
    return numeric if math.isfinite(numeric) else math.inf


def _conversation_id(conversation: dict[str, Any]) -> str:
    value = conversation.get("id") or conversation.get("conversation_id")
    if not isinstance(value, str) or not value.strip() or len(value) > 500:
        raise ValueError("ChatGPT conversation has a missing or invalid conversation ID")
    return value.strip()


def _iter_raw_messages(conversation: dict[str, Any]):
    mapping = conversation.get("mapping")
    if isinstance(mapping, dict):
        ordered = []
        for node_id, node in mapping.items():
            if not isinstance(node, dict):
                raise ValueError("ChatGPT conversation mapping contains a malformed node")
            message = node.get("message")
            if message is None:
                continue
            if not isinstance(message, dict):
                raise ValueError("ChatGPT mapping message must be an object")
            message_id = message.get("id") or node_id
            if not isinstance(message_id, str) or not message_id.strip() or len(message_id) > 500:
                raise ValueError("ChatGPT message ID is missing or invalid")
            ordered.append((message_id.strip(), message))
        ordered.sort(key=lambda item: (_mapping_timestamp_key(item[1]), item[0]))
        yield from ordered
        return
    messages = conversation.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                raise ValueError("ChatGPT messages array contains a non-object message")
            message_id = message.get("id") or message.get("message_id")
            if not isinstance(message_id, str) or not message_id.strip() or len(message_id) > 500:
                raise ValueError("ChatGPT message ID is missing or invalid")
            yield message_id.strip(), message
        return
    raise ValueError("ChatGPT conversation must contain a mapping object or messages array")


def _prepare_message(
    *, conversation_id: str, message_id: str, message: dict[str, Any],
    sequence: int, source_sha: str, project: str, conversation_position: int,
    imported_at: str,
) -> dict[str, Any]:
    author_data = message.get("author")
    role = author_data.get("role") if isinstance(author_data, dict) else None
    if not isinstance(role, str) or not role.strip():
        role = "unknown"
    timestamp_value = message.get("create_time", message.get("timestamp"))
    if timestamp_value is not None and (
        isinstance(timestamp_value, bool) or not isinstance(timestamp_value, (str, int, float))
    ):
        raise ValueError("ChatGPT message timestamp is invalid")
    timestamp = None if timestamp_value is None else str(timestamp_value)
    raw_text = _json(message)
    if len(raw_text) > _MAX_MESSAGE_CHARS:
        raise ValueError("ChatGPT raw message exceeds the 100,000-character per-message limit")
    role = role.strip()[:100]
    return {
        "conversation_id": conversation_id, "message_id": message_id, "sequence": sequence,
        "provider": "chatgpt", "author": role, "message_text": raw_text,
        "timestamp": timestamp, "search_text": raw_text.casefold(),
        "provenance": {
            "source_kind": "chatgpt_export", "source_sha256": source_sha, "project_id": project,
            "conversation_id": conversation_id, "message_id": message_id, "sequence": sequence,
            "conversation_position": conversation_position, "timestamp": timestamp,
            "role": role, "source_format": "chatgpt_export", "imported_at": imported_at,
        },
    }


def _preview_conversation(conversation: dict[str, Any], conversation_id: str) -> dict[str, Any]:
    mapping = conversation.get("mapping")
    if isinstance(mapping, dict):
        message_count = 0
        for node in mapping.values():
            if not isinstance(node, dict):
                raise ValueError("ChatGPT conversation mapping contains a malformed node")
            if node.get("message") is not None:
                if not isinstance(node.get("message"), dict):
                    raise ValueError("ChatGPT mapping message must be an object")
                message_count += 1
    elif isinstance(conversation.get("messages"), list):
        message_count = len(conversation["messages"])
        if any(not isinstance(message, dict) for message in conversation["messages"]):
            raise ValueError("ChatGPT messages array contains a non-object message")
    else:
        raise ValueError("ChatGPT conversation must contain a mapping object or messages array")

    def scalar_timestamp(key: str) -> str | int | float | None:
        value = conversation.get(key)
        if isinstance(value, bool) or not isinstance(value, (str, int, float, type(None))):
            return None
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value

    title = conversation.get("title")
    return {
        "id": conversation_id,
        "title": title[:300] if isinstance(title, str) else None,
        "message_count": message_count,
        "create_time": scalar_timestamp("create_time"),
        "update_time": scalar_timestamp("update_time"),
    }


def _stage_message_batch(stage_db: sqlite3.Connection, batch: list[dict[str, Any]]) -> None:
    if not batch:
        return
    stage_db.executemany(
        "INSERT INTO staged_messages(conversation_id,message_id,sequence,provider,author,"
        "message_text,timestamp,provenance_json,search_text) VALUES(?,?,?,?,?,?,?,?,?)",
        [
            (
                item["conversation_id"], item["message_id"], item["sequence"], item["provider"],
                item["author"], item["message_text"], item["timestamp"],
                _json(item["provenance"]), item["search_text"],
            )
            for item in batch
        ],
    )
    batch.clear()


class ChatGPTExportRawEvidenceImporter:
    """Preview and import operator-selected conversations as atomic raw project evidence."""

    def __init__(self, *, raw_importer: VaultRawEvidenceImporter | None = None) -> None:
        self.raw_importer = raw_importer or VaultRawEvidenceImporter()

    @staticmethod
    def _validate_operator(operator_subject: str) -> None:
        if not isinstance(operator_subject, str) or not operator_subject.strip() or len(operator_subject) > 200:
            raise PermissionError("Authenticated OPERATOR subject is required")

    def _stage_selected_export(self, *, source: Path, source_sha: str, project: str,
                               selected_ids: list[str], stage_db: sqlite3.Connection,
                               imported_at: str) -> dict[str, Any]:
        selected = set(selected_ids)
        seen_conversations: set[str] = set()
        found_selected: set[str] = set()
        discovered = staged_messages = 0
        try:
            for conversation in _iter_json_array(source):
                discovered += 1
                if discovered > _MAX_CONVERSATIONS:
                    raise ValueError("ChatGPT export exceeds the 5000-conversation safety limit")
                if not isinstance(conversation, dict):
                    raise ValueError("ChatGPT export contains a non-object conversation")
                conversation_id = _conversation_id(conversation)
                if conversation_id in seen_conversations:
                    raise ValueError("ChatGPT export contains duplicate conversation IDs")
                seen_conversations.add(conversation_id)
                if conversation_id not in selected:
                    continue

                found_selected.add(conversation_id)
                batch: list[dict[str, Any]] = []
                seen_message_ids: set[str] = set()
                conversation_count = 0
                for sequence, (message_id, message) in enumerate(_iter_raw_messages(conversation)):
                    if message_id in seen_message_ids:
                        raise ValueError("ChatGPT conversation contains duplicate message IDs")
                    seen_message_ids.add(message_id)
                    conversation_count += 1
                    if conversation_count > _MAX_MESSAGES_PER_CONVERSATION:
                        raise ValueError(
                            f"Selected conversation {conversation_id!r} exceeds the "
                            f"{_MAX_MESSAGES_PER_CONVERSATION}-message per-conversation limit"
                        )
                    batch.append(_prepare_message(
                        conversation_id=conversation_id, message_id=message_id, message=message,
                        sequence=sequence, source_sha=source_sha, project=project,
                        conversation_position=discovered - 1, imported_at=imported_at,
                    ))
                    if len(batch) >= _IMPORT_BATCH_MESSAGES:
                        _stage_message_batch(stage_db, batch)
                        staged_messages += _IMPORT_BATCH_MESSAGES
                if batch:
                    staged_messages += len(batch)
                    _stage_message_batch(stage_db, batch)
                stage_db.commit()
        except ChatGPTExportError as exc:
            raise ValueError(str(exc)) from exc

        missing = [item for item in selected_ids if item not in found_selected]
        if missing:
            raise ValueError("Selected conversation ID(s) do not exist in this export: " + ", ".join(missing[:10]))
        return {
            "conversations_seen": discovered,
            "conversations_selected": len(found_selected),
            "messages_staged": staged_messages,
        }

    def preview_file(self, *, source_path: str, operator_subject: str,
                     limit: int = _PREVIEW_DEFAULT_LIMIT, offset: int = 0) -> dict[str, Any]:
        self._validate_operator(operator_subject)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _PREVIEW_MAX_LIMIT:
            raise ValueError(f"Preview limit must be between 1 and {_PREVIEW_MAX_LIMIT}")
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= _MAX_CONVERSATIONS:
            raise ValueError("Preview offset is outside the supported range")
        source = _allowlisted_file(source_path)
        with tempfile.TemporaryDirectory(prefix="dgm-chatgpt-preview-") as staging:
            stage = Path(staging)
            staged_source = stage / ("selected.zip" if source.suffix.casefold() == ".zip" else "conversations.json")
            source_sha = _copy_snapshot(source, staged_source)
            conversations_path = staged_source
            if source.suffix.casefold() == ".zip":
                conversations_path = stage / "conversations.json"
                _stage_zip_conversations(staged_source, conversations_path)
            page: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            total = 0
            try:
                for conversation in _iter_json_array(conversations_path):
                    total += 1
                    if total > _MAX_CONVERSATIONS:
                        raise ValueError("ChatGPT export exceeds the 5000-conversation safety limit")
                    if not isinstance(conversation, dict):
                        raise ValueError("ChatGPT export contains a non-object conversation")
                    conversation_id = _conversation_id(conversation)
                    if conversation_id in seen_ids:
                        raise ValueError("ChatGPT export contains duplicate conversation IDs")
                    seen_ids.add(conversation_id)
                    summary = _preview_conversation(conversation, conversation_id)
                    if offset <= total - 1 < offset + limit:
                        page.append(summary)
            except ChatGPTExportError as exc:
                raise ValueError(str(exc)) from exc
        return {
            "status": "preview", "source_sha256": source_sha, "conversations_total": total,
            "offset": offset, "limit": limit, "returned": len(page),
            "has_more": offset + len(page) < total, "conversations": page,
            "project_id": None, "project_assignment_required": True,
            "provider_contacted": False, "read_only": True,
        }

    def import_file(self, *, source_path: str, project_id: str, conversation_ids: list[str],
                    operator_subject: str) -> dict[str, Any]:
        project = canonical_project_id(project_id)
        self._validate_operator(operator_subject)
        if not isinstance(conversation_ids, list) or not conversation_ids:
            raise ValueError("At least one explicitly selected conversation ID is required")
        if len(conversation_ids) > _MAX_SELECTED_CONVERSATIONS:
            raise ValueError(f"At most {_MAX_SELECTED_CONVERSATIONS} conversations may be selected per import")
        normalized_ids = []
        for value in conversation_ids:
            if not isinstance(value, str) or not value.strip() or len(value) > 500:
                raise ValueError("Selected conversation IDs must be non-empty strings up to 500 characters")
            normalized_ids.append(value.strip())
        if len(set(normalized_ids)) != len(normalized_ids):
            raise ValueError("Selected conversation IDs contain duplicates")

        source, imported_at = _allowlisted_file(source_path), _now()
        with tempfile.TemporaryDirectory(prefix="dgm-chatgpt-export-raw-") as staging:
            stage = Path(staging)
            staged_source = stage / ("selected.zip" if source.suffix.casefold() == ".zip" else "conversations.json")
            source_sha = _copy_snapshot(source, staged_source)
            conversations_path = staged_source
            if source.suffix.casefold() == ".zip":
                conversations_path = stage / "conversations.json"
                _stage_zip_conversations(staged_source, conversations_path)

            staging_db_path = stage / "messages.sqlite3"
            stage_db = sqlite3.connect(str(staging_db_path))
            stage_db.execute("""
                CREATE TABLE staged_messages (
                    conversation_id TEXT NOT NULL, message_id TEXT NOT NULL, sequence INTEGER NOT NULL,
                    provider TEXT NOT NULL, author TEXT NOT NULL, message_text TEXT NOT NULL,
                    timestamp TEXT, provenance_json TEXT NOT NULL, search_text TEXT NOT NULL,
                    PRIMARY KEY(conversation_id, message_id)
                )
            """)
            try:
                staged = self._stage_selected_export(
                    source=conversations_path, source_sha=source_sha, project=project,
                    selected_ids=normalized_ids, stage_db=stage_db, imported_at=imported_at,
                )
            finally:
                stage_db.close()

            # A read-only preflight catches an already-bound digest before schema creation.
            raw = self.raw_importer
            if raw.database_path.is_file():
                try:
                    with raw._connect(read_only=True) as read_db:
                        exists = read_db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_evidence_sources'"
                        ).fetchone()
                        if exists:
                            existing = read_db.execute(
                                "SELECT project_id FROM raw_evidence_sources WHERE source_sha256=?",
                                (source_sha,),
                            ).fetchone()
                            if existing is not None and existing["project_id"] != project:
                                raise ChatGPTExportRawImportConflict(
                                    "This exact ChatGPT export is already assigned to another project; no records were written"
                                )
                except sqlite3.OperationalError:
                    pass

            raw._ensure_schema()
            db = raw._connect()
            inserted_messages = duplicate_messages = conversations_imported = 0
            try:
                db.execute("BEGIN IMMEDIATE")
                existing_source = db.execute(
                    "SELECT project_id FROM raw_evidence_sources WHERE source_sha256=?", (source_sha,)
                ).fetchone()
                if existing_source is not None and existing_source["project_id"] != project:
                    raise ChatGPTExportRawImportConflict(
                        "This exact ChatGPT export is already assigned to another project; no records were written"
                    )
                if existing_source is None:
                    db.execute(
                        "INSERT INTO raw_evidence_sources(source_sha256,project_id,archive_relpath,provider,"
                        "conversation_count,message_count,imported_at) VALUES(?,?,?,?,?,?,?)",
                        (source_sha, project, "operator-selected/" + source.name, "chatgpt", 0, 0, imported_at),
                    )

                stage_reader = sqlite3.connect(str(staging_db_path))
                stage_reader.row_factory = sqlite3.Row
                try:
                    conversation_rows = stage_reader.execute(
                        "SELECT conversation_id, COUNT(*) AS message_count FROM staged_messages "
                        "GROUP BY conversation_id ORDER BY MIN(sequence), conversation_id"
                    ).fetchall()
                    for conversation_row in conversation_rows:
                        conversation_id = conversation_row["conversation_id"]
                        before_count = db.execute(
                            "SELECT COUNT(*) FROM raw_source_messages WHERE source_sha256=? AND conversation_id=?",
                            (source_sha, conversation_id),
                        ).fetchone()[0]
                        cursor = stage_reader.execute(
                            "SELECT * FROM staged_messages WHERE conversation_id=? ORDER BY sequence",
                            (conversation_id,),
                        )
                        while True:
                            rows = cursor.fetchmany(_IMPORT_BATCH_MESSAGES)
                            if not rows:
                                break
                            changes_before = db.total_changes
                            db.executemany(
                                "INSERT OR IGNORE INTO raw_source_messages(project_id,source_sha256,conversation_id,"
                                "message_id,sequence,provider,author,message_text,timestamp,provenance_json,search_text) "
                                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                [
                                    (project, source_sha, row["conversation_id"], row["message_id"], row["sequence"],
                                     row["provider"], row["author"], row["message_text"], row["timestamp"],
                                     row["provenance_json"], row["search_text"])
                                    for row in rows
                                ],
                            )
                            inserted_messages += db.total_changes - changes_before
                        after_count = db.execute(
                            "SELECT COUNT(*) FROM raw_source_messages WHERE source_sha256=? AND conversation_id=?",
                            (source_sha, conversation_id),
                        ).fetchone()[0]
                        added = after_count - before_count
                        if added > 0:
                            conversations_imported += 1
                        duplicate_messages += int(conversation_row["message_count"]) - max(0, added)
                finally:
                    stage_reader.close()

                db.execute(
                    "UPDATE raw_evidence_sources SET conversation_count=conversation_count+?, "
                    "message_count=message_count+? WHERE source_sha256=?",
                    (conversations_imported, inserted_messages, source_sha),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()

        return {
            "status": "completed", "project_id": project, "source_sha256": source_sha,
            "conversations_seen": staged["conversations_seen"],
            "conversations_selected": staged["conversations_selected"],
            "conversations_imported": conversations_imported,
            "messages_imported": inserted_messages, "messages_duplicate": duplicate_messages,
            "classification": "raw_unclassified", "kind": None, "verified": False,
            "provider_contacted": False, "source_modified": False,
            "unified_search_only": True, "atomic": True, "batch_size": _IMPORT_BATCH_MESSAGES,
        }
