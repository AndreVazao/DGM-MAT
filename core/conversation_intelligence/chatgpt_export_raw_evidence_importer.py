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
_MAX_MESSAGES = 5000
_MAX_MESSAGE_CHARS = 100_000
_MAX_TOTAL_TEXT_CHARS = 10_000_000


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


def _conversation_messages(conversation: dict[str, Any], source_sha: str, project: str,
                           conversation_position: int, imported_at: str) -> tuple[str, list[dict[str, Any]]]:
    conversation_id = conversation.get("id") or conversation.get("conversation_id")
    if not isinstance(conversation_id, str) or not conversation_id.strip() or len(conversation_id) > 500:
        raise ValueError("ChatGPT conversation has a missing or invalid conversation ID")
    conversation_id = conversation_id.strip()
    raw_messages = []
    mapping = conversation.get("mapping")
    if isinstance(mapping, dict):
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
            raw_messages.append((message_id.strip(), message))
        raw_messages.sort(key=lambda item: (_mapping_timestamp_key(item[1]), item[0]))
    elif isinstance(conversation.get("messages"), list):
        for message in conversation["messages"]:
            if not isinstance(message, dict):
                raise ValueError("ChatGPT messages array contains a non-object message")
            message_id = message.get("id") or message.get("message_id")
            if not isinstance(message_id, str) or not message_id.strip() or len(message_id) > 500:
                raise ValueError("ChatGPT message ID is missing or invalid")
            raw_messages.append((message_id.strip(), message))
    else:
        raise ValueError("ChatGPT conversation must contain a mapping object or messages array")
    seen_ids, prepared = set(), []
    for sequence, (message_id, message) in enumerate(raw_messages):
        if message_id in seen_ids:
            raise ValueError("ChatGPT conversation contains duplicate message IDs")
        seen_ids.add(message_id)
        author_data = message.get("author")
        role = author_data.get("role") if isinstance(author_data, dict) else None
        if not isinstance(role, str) or not role.strip():
            role = "unknown"
        timestamp_value = message.get("create_time", message.get("timestamp"))
        if timestamp_value is not None and (isinstance(timestamp_value, bool) or not isinstance(timestamp_value, (str, int, float))):
            raise ValueError("ChatGPT message timestamp is invalid")
        timestamp = None if timestamp_value is None else str(timestamp_value)
        raw_text = _json(message)
        if len(raw_text) > _MAX_MESSAGE_CHARS:
            raise ValueError("ChatGPT raw message exceeds the 100,000-character limit")
        prepared.append({
            "conversation_id": conversation_id, "message_id": message_id, "sequence": sequence,
            "provider": "chatgpt", "author": role.strip()[:100], "message_text": raw_text,
            "timestamp": timestamp, "search_text": raw_text.casefold(),
            "provenance": {
                "source_kind": "chatgpt_export", "source_sha256": source_sha, "project_id": project,
                "conversation_id": conversation_id, "message_id": message_id, "sequence": sequence,
                "conversation_position": conversation_position, "timestamp": timestamp,
                "role": role.strip()[:100], "source_format": "chatgpt_export", "imported_at": imported_at,
            },
        })
    return conversation_id, prepared


class ChatGPTExportRawEvidenceImporter:
    """Safely import one selected ChatGPT JSON/ZIP export as raw project evidence."""

    def __init__(self, *, raw_importer: VaultRawEvidenceImporter | None = None) -> None:
        self.raw_importer = raw_importer or VaultRawEvidenceImporter()

    def import_file(self, *, source_path: str, project_id: str, operator_subject: str) -> dict[str, Any]:
        project = canonical_project_id(project_id)
        if not isinstance(operator_subject, str) or not operator_subject.strip() or len(operator_subject) > 200:
            raise PermissionError("Authenticated OPERATOR subject is required")
        source, imported_at = _allowlisted_file(source_path), _now()
        with tempfile.TemporaryDirectory(prefix="dgm-chatgpt-export-raw-") as staging:
            stage = Path(staging)
            staged_source = stage / ("selected.zip" if source.suffix.casefold() == ".zip" else "conversations.json")
            source_sha = _copy_snapshot(source, staged_source)
            conversations_path = staged_source
            if source.suffix.casefold() == ".zip":
                conversations_path = stage / "conversations.json"
                _stage_zip_conversations(staged_source, conversations_path)
            prepared, conversation_ids = [], set()
            total_chars, discovered = 0, 0
            try:
                for conversation in _iter_json_array(conversations_path):
                    discovered += 1
                    if discovered > _MAX_CONVERSATIONS:
                        raise ValueError("ChatGPT export exceeds the 5000-conversation limit")
                    if not isinstance(conversation, dict):
                        raise ValueError("ChatGPT export contains a non-object conversation")
                    conversation_id, messages = _conversation_messages(
                        conversation, source_sha, project, discovered - 1, imported_at
                    )
                    if conversation_id in conversation_ids:
                        raise ValueError("ChatGPT export contains duplicate conversation IDs")
                    conversation_ids.add(conversation_id)
                    prepared.extend(messages)
                    if len(prepared) > _MAX_MESSAGES:
                        raise ValueError("ChatGPT export exceeds the 5000-message limit")
                    total_chars += sum(len(item["message_text"]) for item in messages)
                    if total_chars > _MAX_TOTAL_TEXT_CHARS:
                        raise ValueError("ChatGPT export exceeds the 10,000,000-character text limit")
            except ChatGPTExportError as exc:
                raise ValueError(str(exc)) from exc
            if discovered == 0:
                return {
                    "status": "completed", "project_id": project, "source_sha256": source_sha,
                    "conversations_seen": 0, "messages_imported": 0, "messages_duplicate": 0,
                    "classification": "raw_unclassified", "kind": None, "verified": False,
                    "provider_contacted": False, "unified_search_only": True, "atomic": True,
                }

        raw = self.raw_importer
        if raw.database_path.is_file():
            try:
                with raw._connect(read_only=True) as read_db:
                    table = read_db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_evidence_sources'"
                    ).fetchone()
                    if table:
                        existing = read_db.execute(
                            "SELECT project_id FROM raw_evidence_sources WHERE source_sha256=?", (source_sha,)
                        ).fetchone()
                        if existing is not None and existing["project_id"] != project:
                            raise ChatGPTExportRawImportConflict(
                                "This exact ChatGPT export is already assigned to another project; no records were written"
                            )
            except sqlite3.OperationalError:
                pass
        raw._ensure_schema()
        db = raw._connect()
        inserted_messages = duplicate_messages = 0
        try:
            db.execute("BEGIN IMMEDIATE")
            existing_source = db.execute(
                "SELECT project_id FROM raw_evidence_sources WHERE source_sha256=?", (source_sha,)
            ).fetchone()
            if existing_source is not None:
                if existing_source["project_id"] != project:
                    raise ChatGPTExportRawImportConflict(
                        "This exact ChatGPT export is already assigned to another project; no records were written"
                    )
                duplicate_messages = len(prepared)
            else:
                db.execute(
                    "INSERT INTO raw_evidence_sources(source_sha256,project_id,archive_relpath,provider,"
                    "conversation_count,message_count,imported_at) VALUES(?,?,?,?,?,?,?)",
                    (source_sha, project, "operator-selected/" + source.name, "chatgpt",
                     len(conversation_ids), len(prepared), imported_at),
                )
                for item in prepared:
                    db.execute(
                        "INSERT INTO raw_source_messages(project_id,source_sha256,conversation_id,message_id,"
                        "sequence,provider,author,message_text,timestamp,provenance_json,search_text) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (project, source_sha, item["conversation_id"], item["message_id"],
                         item["sequence"], item["provider"], item["author"], item["message_text"],
                         item["timestamp"], _json(item["provenance"]), item["search_text"]),
                    )
                    inserted_messages += 1
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
        return {
            "status": "completed", "project_id": project, "source_sha256": source_sha,
            "conversations_seen": len(conversation_ids), "messages_imported": inserted_messages,
            "messages_duplicate": duplicate_messages, "classification": "raw_unclassified",
            "kind": None, "verified": False, "provider_contacted": False,
            "source_modified": False, "unified_search_only": True, "atomic": True,
        }
