"""Import RecoveryLedger rows and legacy domain-memory files as raw evidence.

The source stores are opened read-only. Legacy domain files are deliberately treated
as opaque UTF-8 evidence because older MemoryEngine versions wrote str(content),
not JSON serialization, despite the .json suffix. No parsing or promotion occurs.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.conversation_intelligence.project_memory_search import canonical_project_id
from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawEvidenceImporter
from core.storage.storage_manager import storage_manager

_DOMAINS = {"episodic", "semantic", "execution", "architecture"}
_DOMAIN_FILE = re.compile(r"^(episodic|semantic|execution|architecture)_([0-9]{13})\.json$")
_LEDGER_TABLES: dict[str, tuple[str, ...]] = {
    "recovery_sources": (
        "provider", "source_id", "title", "source_date", "source_url",
        "original_location", "project_key", "capture_status", "raw_archive_path",
        "raw_sha256", "completeness", "index_status", "repo_status", "tree_revision",
        "deletion_status", "last_error", "attempts", "created_at", "updated_at",
    ),
    "recovery_cursor": (
        "pipeline", "last_provider", "last_source_date", "last_source_id", "updated_at",
    ),
    "recovery_events": ("event_id", "provider", "source_id", "event", "detail", "occurred_at"),
    "recovery_retry_queue": ("provider", "source_id", "reason", "requested_at"),
}
_MAX_LEDGER_BYTES = 16 * 1024 * 1024
_MAX_DOMAIN_FILES = 100
_MAX_DOMAIN_FILE_BYTES = 2 * 1024 * 1024
_MAX_TOTAL_BYTES = 16 * 1024 * 1024
_MAX_RECORDS = 5000
_MAX_RECORD_CHARS = 100_000
_MAX_TOTAL_TEXT_CHARS = 10_000_000


class RecoveryDomainImportConflict(ValueError):
    """A source or source record is already bound to another project."""


class RecoveryDomainRawEvidenceImporter:
    """Atomically append unclassified source records to the existing Vault raw store."""

    def __init__(
        self,
        *,
        recovery_ledger_path: str | Path | None = None,
        memory_directory: str | Path | None = None,
        raw_importer: VaultRawEvidenceImporter | None = None,
    ) -> None:
        configured = os.environ.get("DGM_RECOVERY_LEDGER_PATH", "").strip()
        self.recovery_ledger_path = Path(
            recovery_ledger_path or configured or (Path.home() / ".dgm-mat" / "recovery-ledger.sqlite3")
        ).expanduser()
        self.memory_directory = Path(
            memory_directory or (storage_manager.base_path / "memory")
        ).expanduser()
        self.raw_importer = raw_importer or VaultRawEvidenceImporter()

    @staticmethod
    def _sha256(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _validate_operator(operator_subject: str) -> str:
        if type(operator_subject) is not str or not operator_subject.strip() or len(operator_subject) > 200:
            raise PermissionError("An authenticated OPERATOR subject is required")
        return operator_subject.strip()

    def _read_ledger_records(self) -> tuple[str, list[dict[str, Any]], int]:
        path = self.recovery_ledger_path
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError("RecoveryLedger database is unavailable or unsafe")
        resolved = path.resolve(strict=True)
        size = resolved.stat().st_size
        wal_path = Path(str(resolved) + "-wal")
        if wal_path.is_symlink():
            raise ValueError("RecoveryLedger WAL sidecar must not be a symlink")
        wal_size = wal_path.stat().st_size if wal_path.is_file() else 0
        total_source_bytes = size + wal_size
        if size <= 0 or total_source_bytes > _MAX_LEDGER_BYTES:
            raise ValueError("RecoveryLedger database and WAL exceed the 16 MiB limit")

        # Open a bounded private copy: a read-only WAL open of the original
        # would create -wal/-shm sidecars beside the source, mutating its
        # directory despite the source_modified=False contract.
        snapshot_dir = tempfile.TemporaryDirectory(prefix="dgm-ledger-snapshot-")
        snapshot = Path(snapshot_dir.name) / resolved.name
        shutil.copyfile(resolved, snapshot)
        if wal_path.is_file():
            shutil.copyfile(wal_path, Path(str(snapshot) + "-wal"))
        if snapshot.stat().st_size != size:
            snapshot_dir.cleanup()
            raise ValueError("RecoveryLedger source changed while being read")
        db = sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True, timeout=5.0)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA query_only=ON")
            tables = {
                row["name"] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            records: list[dict[str, Any]] = []
            expected_tables = set(_LEDGER_TABLES)
            if tables - {"sqlite_sequence"} != expected_tables:
                raise ValueError("RecoveryLedger schema is incomplete or contains unknown tables")
            for table, expected_columns in _LEDGER_TABLES.items():
                actual = tuple(
                    row["name"] for row in db.execute(f"PRAGMA table_info({table})").fetchall()
                )
                if actual != expected_columns:
                    raise ValueError(f"RecoveryLedger schema mismatch in {table}")
                rows = db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for row_index, row in enumerate(rows):
                    item = dict(row)
                    if table == "recovery_sources":
                        record_id = f"{item['provider']}:{item['source_id']}"
                    elif table == "recovery_events":
                        record_id = str(item["event_id"])
                    elif table == "recovery_retry_queue":
                        record_id = f"{item['provider']}:{item['source_id']}"
                    else:
                        record_id = str(item["pipeline"])
                    raw_text = self._json(item)
                    records.append({
                        "source_ref": f"{resolved.name}#{table}",
                        "source_record_id": record_id,
                        "conversation_id": f"recovery_ledger:{table}",
                        "message_id": record_id,
                        "provider": "recovery_ledger",
                        "author": "unknown",
                        "raw_text": raw_text,
                        "content_bytes": raw_text.encode("utf-8"),
                        "record_position": row_index,
                    })
                    if len(records) > _MAX_RECORDS:
                        raise ValueError("Recovery/domain import exceeds the 5000-record limit")
        finally:
            db.close()
            snapshot_dir.cleanup()
        return resolved.name, records, total_source_bytes

    def _read_domain_files(self) -> tuple[list[dict[str, Any]], int]:
        folder = self.memory_directory
        if folder.is_symlink():
            raise ValueError("Domain memory directory must not be a symlink")
        if not folder.exists():
            return [], 0
        root = folder.resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Domain memory path is not a directory")
        candidates: list[Path] = []
        for item in root.iterdir():
            if item.suffix.casefold() != ".json":
                continue
            if item.is_symlink() or not item.is_file():
                raise ValueError("Domain memory source contains an unsafe file")
            match = _DOMAIN_FILE.fullmatch(item.name)
            if match and match.group(1) in _DOMAINS:
                candidates.append(item)
            elif any(item.name.startswith(domain + "_") for domain in _DOMAINS):
                raise ValueError("Domain memory filename is malformed")
        candidates.sort(key=lambda item: item.name.casefold())
        if len(candidates) > _MAX_DOMAIN_FILES:
            raise ValueError("Domain memory import exceeds the 100-file limit")

        records: list[dict[str, Any]] = []
        total_bytes = 0
        for position, item in enumerate(candidates):
            resolved = item.resolve(strict=True)
            try:
                resolved.relative_to(root)
            except ValueError as exc:
                raise ValueError("Domain memory source escapes its directory") from exc
            size = resolved.stat().st_size
            if size <= 0 or size > _MAX_DOMAIN_FILE_BYTES:
                raise ValueError("Domain memory file is empty or exceeds the 2 MiB limit")
            total_bytes += size
            if total_bytes > _MAX_TOTAL_BYTES:
                raise ValueError("Domain memory files exceed the 16 MiB aggregate limit")
            raw = resolved.read_bytes()
            if len(raw) != size:
                raise ValueError("Domain memory source changed while being read")
            try:
                raw_text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("Domain memory source is not valid UTF-8") from exc
            records.append({
                "source_ref": f"memory/{resolved.name}",
                "source_record_id": resolved.name,
                "conversation_id": "legacy_domain_memory",
                "message_id": resolved.name,
                "provider": "legacy_domain_memory",
                "author": "unknown",
                "raw_text": raw_text,
                "content_bytes": raw,
                "record_position": position,
            })
        return records, total_bytes

    def import_sources(self, *, project_id: str, operator_subject: str) -> dict[str, Any]:
        # Both gates run before reading sources or opening a writable evidence store.
        project = canonical_project_id(project_id)
        operator = self._validate_operator(operator_subject)

        ledger_name, ledger_records, ledger_bytes = self._read_ledger_records()
        domain_records, domain_bytes = self._read_domain_files()
        records = ledger_records + domain_records
        if len(records) > _MAX_RECORDS:
            raise ValueError("Recovery/domain import exceeds the 5000-record limit")
        if ledger_bytes + domain_bytes > _MAX_TOTAL_BYTES:
            raise ValueError("Recovery/domain import exceeds the 16 MiB aggregate source limit")

        total_chars = 0
        prepared: list[dict[str, Any]] = []
        imported_at = self._now()
        for record in records:
            text = record["raw_text"]
            if not isinstance(text, str) or len(text) > _MAX_RECORD_CHARS:
                raise ValueError("A raw source record exceeds the 100,000-character limit")
            total_chars += len(text)
            if total_chars > _MAX_TOTAL_TEXT_CHARS:
                raise ValueError("Recovery/domain import exceeds the 10,000,000-character text limit")
            source_sha = self._sha256(record["content_bytes"])
            provenance = {
                "source_kind": record["provider"],
                "source_ref": record["source_ref"],
                "source_record_id": record["source_record_id"],
                "record_position": record["record_position"],
                "source_sha256": source_sha,
                "record_sha256": source_sha,
                "project_id": project,
                "imported_at": imported_at,
                "imported_by": operator,
            }
            prepared.append({
                **record,
                "source_sha256": source_sha,
                "project_id": project,
                "timestamp": None,
                "provenance": provenance,
                "search_text": text.casefold(),
            })

        # Schema creation happens only after every source and record passed preflight.
        self.raw_importer._ensure_schema()
        db = self.raw_importer._connect()
        inserted_sources = 0
        inserted_records = 0
        duplicates = 0
        try:
            db.execute("BEGIN IMMEDIATE")
            source_projects: dict[str, str] = {}
            message_projects: dict[tuple[str, str, str], str] = {}
            for item in prepared:
                source_row = db.execute(
                    "SELECT project_id FROM raw_evidence_sources WHERE source_sha256=?",
                    (item["source_sha256"],),
                ).fetchone()
                if source_row is not None:
                    source_projects[item["source_sha256"]] = source_row["project_id"]
                    if source_row["project_id"] != project:
                        raise RecoveryDomainImportConflict(
                            "Source provenance is already bound to another project"
                        )
                key = (item["source_sha256"], item["conversation_id"], item["message_id"])
                existing = db.execute(
                    "SELECT project_id FROM raw_source_messages "
                    "WHERE source_sha256=? AND conversation_id=? AND message_id=?",
                    key,
                ).fetchone()
                if existing is not None:
                    message_projects[key] = existing["project_id"]
                    if existing["project_id"] != project:
                        raise RecoveryDomainImportConflict(
                            "Source record is already bound to another project"
                        )

            # No inserts occur until every source/project binding has passed preflight.
            source_groups: dict[str, list[dict[str, Any]]] = {}
            for item in prepared:
                source_groups.setdefault(item["source_sha256"], []).append(item)
            for source_sha, items in source_groups.items():
                source_exists = source_sha in source_projects
                if not source_exists:
                    first = items[0]
                    db.execute(
                        "INSERT INTO raw_evidence_sources("
                        "source_sha256,project_id,archive_relpath,provider,"
                        "conversation_count,message_count,imported_at"
                        ") VALUES(?,?,?,?,?,?,?)",
                        (
                            source_sha, project, first["source_ref"], first["provider"],
                            len({entry["conversation_id"] for entry in items}),
                            len(items), imported_at,
                        ),
                    )
                    inserted_sources += 1
                for item in items:
                    key = (source_sha, item["conversation_id"], item["message_id"])
                    if key in message_projects:
                        duplicates += 1
                        continue
                    db.execute(
                        "INSERT INTO raw_source_messages("
                        "project_id,source_sha256,conversation_id,message_id,sequence,"
                        "provider,author,message_text,timestamp,provenance_json,search_text"
                        ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            project, source_sha, item["conversation_id"], item["message_id"],
                            item["record_position"], item["provider"], item["author"],
                            item["raw_text"], None, self._json(item["provenance"]),
                            item["search_text"],
                        ),
                    )
                    inserted_records += 1
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

        return {
            "status": "completed",
            "project_id": project,
            "sources": {
                "recovery_ledger": {"database": ledger_name, "records_seen": len(ledger_records)},
                "domain_memory": {"files_seen": len(domain_records), "directory": "memory"},
            },
            "records_seen": len(prepared),
            "records_imported": inserted_records,
            "records_duplicate": duplicates,
            "classification": "raw_unclassified",
            "kind": None,
            "verified": False,
            "provider_contacted": False,
            "source_modified": False,
            "atomic": True,
        }
