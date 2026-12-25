"""Import an operator-selected local AI transcript as immutable raw evidence."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.conversation_intelligence.project_memory_search import canonical_project_id
from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawEvidenceImporter

_ALLOWED_PROVIDERS = {"grok", "gemini", "claude", "deepseek", "qwen", "other"}
_ALLOWED_SUFFIXES = {".md", ".markdown", ".txt", ".json"}
_MAX_SOURCE_BYTES = 16 * 1024 * 1024
_MAX_MESSAGES = 5000
_MAX_MESSAGE_CHARS = 100_000
_MAX_TOTAL_CHARS = 10_000_000
_ROLE_MARKER = re.compile(
    r"^(?:#{1,6}\s*)?(user|assistant|system|developer|tool)\s*:\s*(.*)$",
    re.IGNORECASE,
)


class TranscriptProjectConflict(ValueError):
    """The exact source file is already assigned to another project."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Transcript JSON contains duplicate object key: {key}")
        result[key] = value
    return result


def _allowlisted_file(source_path: str) -> Path:
    if not isinstance(source_path, str) or not source_path.strip():
        raise ValueError("source_path is required")
    candidate = Path(source_path).expanduser()
    if not candidate.is_absolute():
        raise ValueError("source_path must be an absolute local path")
    configured = os.environ.get("DGM_TRANSCRIPT_IMPORT_ROOTS", "").strip()
    if not configured:
        raise PermissionError("No transcript import directory is configured in DGM_TRANSCRIPT_IMPORT_ROOTS")
    lexical = Path(os.path.abspath(str(candidate)))
    for configured_root in configured.split(os.pathsep):
        if not configured_root.strip():
            continue
        root_input = Path(configured_root).expanduser()
        if root_input.is_symlink() or not root_input.exists() or not root_input.is_dir():
            continue
        root = root_input.resolve(strict=True)
        try:
            relative = lexical.relative_to(root)
        except ValueError:
            continue
        current = root
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                raise PermissionError("Selected transcript path contains a symlink")
        try:
            resolved = lexical.resolve(strict=True)
            mode = lexical.lstat().st_mode
        except OSError as exc:
            raise FileNotFoundError("Selected transcript file is unavailable") from exc
        if resolved != lexical or not stat.S_ISREG(mode):
            raise PermissionError("Selected transcript must be a regular file without symlink components")
        if resolved.suffix.casefold() not in _ALLOWED_SUFFIXES:
            raise ValueError("Selected transcript must be a Markdown, text or JSON file")
        return resolved
    raise PermissionError("Selected transcript is outside DGM_TRANSCRIPT_IMPORT_ROOTS")


def _read_stable_source(path: Path) -> tuple[bytes, str]:
    before = path.stat()
    if before.st_size <= 0 or before.st_size > _MAX_SOURCE_BYTES:
        raise ValueError("Selected transcript is empty or exceeds the 16 MiB source limit")
    digest = hashlib.sha256()
    chunks: list[bytes] = []
    copied = 0
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            copied += len(chunk)
            if copied > _MAX_SOURCE_BYTES:
                raise ValueError("Selected transcript exceeds the 16 MiB source limit")
            digest.update(chunk)
            chunks.append(chunk)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
        raise ValueError("Selected transcript changed while it was being read")
    if copied != before.st_size:
        raise ValueError("Selected transcript size changed while it was being read")
    return b"".join(chunks), digest.hexdigest()


def _markdown_messages(text: str) -> tuple[list[dict[str, Any]], str | None]:
    lines = text.splitlines()
    title = None
    title_line_index = None
    # Only an H1 as the first non-empty line is document metadata. A later
    # heading is message body and must be preserved, never silently removed.
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        match = re.match(r"^#\s+(.+?)\s*#*\s*$", line)
        if match:
            title = match.group(1).strip()[:500] or None
            title_line_index = index
        break
    messages: list[dict[str, Any]] = []
    current_role: str | None = None
    current_lines: list[str] = []
    found_marker = False
    fence_char: str | None = None
    fence_len = 0

    def flush() -> None:
        nonlocal current_lines
        body = "\n".join(current_lines).strip("\n")
        # Preserve an explicitly marked turn even when empty; unmarked
        # preamble is kept only when it carries actual text.
        if body.strip() or current_role is not None:
            messages.append({"role": current_role, "text": body})
        current_lines = []

    for index, line in enumerate(lines):
        if index == title_line_index:
            continue
        fence = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if fence:
            marker = fence.group(1)
            if fence_char is None:
                fence_char, fence_len = marker[0], len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                fence_char, fence_len = None, 0
            current_lines.append(line)
            continue
        # A speaker marker inside a fenced code block is quoted content,
        # not a turn boundary; attributing it would guess authorship.
        match = _ROLE_MARKER.match(line) if fence_char is None else None
        if match:
            found_marker = True
            flush()
            current_role = match.group(1).casefold()
            if match.group(2):
                current_lines.append(match.group(2))
        else:
            current_lines.append(line)
    if found_marker:
        flush()
        return messages, title
    # Without an explicit speaker marker, preserve the complete file as one
    # message and never infer who authored it.
    body_lines = [line for index, line in enumerate(lines) if index != title_line_index]
    body = "\n".join(body_lines)
    return ([{"role": None, "text": body}] if body.strip() else []), title

def _parse_transcript(raw: bytes, suffix: str, operator_conversation_id: str | None,
                      operator_title: str | None) -> tuple[str, str | None, list[dict[str, Any]], str]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("Transcript must be valid UTF-8 text") from exc
    if not text.strip():
        raise ValueError("Transcript contains no text")
    conversation_id = operator_conversation_id.strip() if operator_conversation_id else None
    title = operator_title.strip() if operator_title else None
    messages: list[dict[str, Any]]
    if suffix.casefold() == ".json":
        try:
            payload = json.loads(
                text,
                object_pairs_hook=_reject_duplicate_json_keys,
                parse_constant=lambda value: (_ for _ in ()).throw(ValueError(f"Invalid JSON constant: {value}")),
            )
        except (json.JSONDecodeError, RecursionError) as exc:
            raise ValueError("Transcript JSON is malformed") from exc
        if isinstance(payload, list):
            raw_messages = payload
        elif isinstance(payload, dict):
            if "conversation_id" in payload:
                file_conversation_id = payload["conversation_id"]
                if not isinstance(file_conversation_id, str) or not file_conversation_id.strip() or len(file_conversation_id) > 500:
                    raise ValueError("Transcript JSON conversation_id must be a non-empty string up to 500 characters")
                if conversation_id is None:
                    conversation_id = file_conversation_id.strip()
            if "title" in payload:
                file_title = payload["title"]
                if not isinstance(file_title, str) or len(file_title) > 500:
                    raise ValueError("Transcript JSON title must be a string up to 500 characters")
                if title is None:
                    title = file_title.strip() or None
            raw_messages = payload.get("messages")
        else:
            raise ValueError("Transcript JSON root must be an object or a message array")
        if not isinstance(raw_messages, list) or not raw_messages:
            raise ValueError("Transcript JSON must contain a non-empty messages array")
        messages = []
        for item in raw_messages:
            if not isinstance(item, dict):
                raise ValueError("Every transcript JSON message must be an object")
            body = item.get("text") if "text" in item else item.get("content")
            if not isinstance(body, str):
                raise ValueError("Every transcript JSON message needs a string text or content field")
            role = item.get("role") if "role" in item else None
            if role is not None and (not isinstance(role, str) or not role.strip() or len(role) > 100):
                raise ValueError("Explicit transcript role must be a non-empty string up to 100 characters")
            timestamp = item.get("timestamp") if "timestamp" in item else None
            if timestamp is not None:
                if not isinstance(timestamp, str) or len(timestamp) > 128:
                    raise ValueError("Explicit transcript timestamp must be a string up to 128 characters")
                timestamp = timestamp.strip() or None
                if timestamp is not None:
                    try:
                        datetime.fromisoformat(timestamp.replace("Z", "+00:00").replace("z", "+00:00"))
                    except ValueError as exc:
                        raise ValueError("Explicit transcript timestamp must be ISO-8601") from exc
            messages.append({"role": role.strip().casefold() if role else None, "text": body, "timestamp": timestamp})
    else:
        messages, file_title = _markdown_messages(text)
        if title is None:
            title = file_title
    if not messages or not any(message["text"].strip() for message in messages):
        raise ValueError("Transcript contains no importable messages")
    if len(messages) > _MAX_MESSAGES:
        raise ValueError("Transcript exceeds the 5000-message limit")
    total_chars = 0
    for message in messages:
        body = message["text"]
        if len(body) > _MAX_MESSAGE_CHARS:
            raise ValueError("Transcript message exceeds the 100,000-character limit")
        total_chars += len(body)
        if total_chars > _MAX_TOTAL_CHARS:
            raise ValueError("Transcript exceeds the 10,000,000-character aggregate text limit")
    if conversation_id is not None and (not conversation_id or len(conversation_id) > 500):
        raise ValueError("conversation_id must contain 1 to 500 characters")
    if title is not None and len(title) > 500:
        raise ValueError("title must not exceed 500 characters")
    return conversation_id or "", title, messages, text


class OperatorTranscriptRawImporter:
    """Import one explicitly selected local transcript as raw, unclassified evidence."""

    def __init__(self, vault_importer: VaultRawEvidenceImporter | None = None) -> None:
        self.raw = vault_importer or VaultRawEvidenceImporter()

    def import_file(self, *, source_path: str, project_id: str, provider: str,
                    operator_subject: str, conversation_id: str | None = None,
                    title: str | None = None) -> dict[str, Any]:
        project = canonical_project_id(project_id)
        if provider not in _ALLOWED_PROVIDERS:
            raise ValueError("provider must be one of grok, gemini, claude, deepseek, qwen or other")
        if not isinstance(operator_subject, str) or not operator_subject.strip() or len(operator_subject) > 200:
            raise ValueError("Authenticated operator identity is invalid")
        source = _allowlisted_file(source_path)
        raw, digest = _read_stable_source(source)
        resolved_id, resolved_title, messages, _ = _parse_transcript(
            raw, source.suffix, conversation_id, title,
        )
        # This is an internal storage key, not a guessed source conversation ID.
        # The provenance explicitly records that no conversation ID was supplied.
        stored_conversation_id = resolved_id or f"local-source:{digest}"
        imported_at = _now()
        source_relative_path = None
        for configured_root in os.environ.get("DGM_TRANSCRIPT_IMPORT_ROOTS", "").split(os.pathsep):
            if not configured_root.strip():
                continue
            root = Path(configured_root).expanduser().resolve()
            try:
                source_relative_path = source.relative_to(root).as_posix()
                break
            except ValueError:
                continue
        if source_relative_path is None:
            raise PermissionError("Selected transcript no longer belongs to its configured allowlist root")
        archive_relpath = "operator-selected/" + source_relative_path
        prepared: list[tuple[Any, ...]] = []
        for sequence, message in enumerate(messages):
            body = message["text"]
            message_id = f"message-{sequence:06d}"
            author = message["role"] or "unknown"
            provenance = {
                "source_kind": "operator_selected_local_transcript",
                "source_sha256": digest,
                "source_filename": source.name,
                "source_relative_path": source_relative_path,
                "source_size_bytes": len(raw),
                "source_format": source.suffix.casefold().lstrip("."),
                "provider": provider,
                "conversation_id": resolved_id or None,
                "conversation_id_storage_key": stored_conversation_id,
                "title": resolved_title,
                "message_id": message_id,
                "sequence": sequence,
                "role": author,
                "timestamp": message.get("timestamp"),
                "operator_subject": operator_subject,
                "imported_at": imported_at,
            }
            prepared.append((
                project, digest, stored_conversation_id, message_id, sequence, provider,
                author, body, message.get("timestamp"), _json(provenance), body.casefold(),
            ))

        # Read-only conflict preflight avoids even creating the database on a
        # cross-project collision; the same condition is rechecked under lock.
        if self.raw.database_path.is_file():
            with self.raw._connect(read_only=True) as db:
                exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_evidence_sources'"
                ).fetchone()
                if exists:
                    existing = db.execute(
                        "SELECT project_id FROM raw_evidence_sources WHERE source_sha256=?", (digest,)
                    ).fetchone()
                    if existing is not None and existing["project_id"] != project:
                        raise TranscriptProjectConflict(
                            "This exact transcript is already assigned to another project; no records were written"
                        )
                    if existing is not None:
                        return {
                            "status": "already_imported", "project_id": project, "source_sha256": digest,
                            "messages_imported": 0, "messages_duplicate": len(prepared),
                            "classification": "raw_unclassified", "kind": None, "verified": False,
                            "provider_contacted": False, "source_modified": False, "idempotent": True,
                        }

        self.raw._ensure_schema()
        db = self.raw._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT project_id FROM raw_evidence_sources WHERE source_sha256=?", (digest,)
            ).fetchone()
            if existing is not None and existing["project_id"] != project:
                raise TranscriptProjectConflict(
                    "This exact transcript is already assigned to another project; no records were written"
                )
            if existing is not None:
                db.commit()
                return {
                    "status": "already_imported", "project_id": project, "source_sha256": digest,
                    "messages_imported": 0, "messages_duplicate": len(prepared),
                    "classification": "raw_unclassified", "kind": None, "verified": False,
                    "provider_contacted": False, "source_modified": False, "idempotent": True,
                }
            db.execute(
                "INSERT INTO raw_evidence_sources(source_sha256,project_id,archive_relpath,provider,"
                "conversation_count,message_count,imported_at) VALUES(?,?,?,?,?,?,?)",
                (digest, project, archive_relpath, provider, 1, len(prepared), imported_at),
            )
            db.executemany(
                "INSERT INTO raw_source_messages(project_id,source_sha256,conversation_id,message_id,sequence,"
                "provider,author,message_text,timestamp,provenance_json,search_text) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                prepared,
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

        return {
            "status": "completed", "project_id": project, "source_sha256": digest,
            "conversation_id": resolved_id or None, "title": resolved_title,
            "messages_imported": len(prepared), "messages_duplicate": 0,
            "classification": "raw_unclassified", "kind": None, "verified": False,
            "provider_contacted": False, "source_modified": False, "unified_search_only": True,
            "atomic": True, "message_count": len(prepared),
        }
