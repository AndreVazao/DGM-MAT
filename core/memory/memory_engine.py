from __future__ import annotations

import hashlib
import json
import math
import os
import uuid
from datetime import datetime, timezone
from typing import Any

from core.conversation_intelligence.unified_project_memory_search import UnifiedProjectMemorySearch
from core.conversation_intelligence.project_memory_search import canonical_project_id
from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawEvidenceImporter
from core.storage.storage_manager import storage_manager


class MemoryEngine:
    """Project-scoped memory facade over the existing local unified memory index."""

    DOMAINS = frozenset({"episodic", "semantic", "execution", "architecture"})

    def __init__(self, *, storage=None, raw_importer=None):
        self.domains = sorted(self.DOMAINS)
        self.storage = storage or storage_manager
        self.raw_importer = raw_importer or VaultRawEvidenceImporter()

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")

    def store_memory(self, domain: str, content: dict[str, Any], importance: float = 0.5, *, project_id: str | None = None) -> dict[str, Any]:
        """Persist valid JSON and append an unclassified, project-bound raw search record."""
        project = canonical_project_id(project_id)
        if type(domain) is not str or domain not in self.DOMAINS:
            raise ValueError("domain must be one of episodic, semantic, execution, architecture")
        if not isinstance(content, dict):
            raise ValueError("content must be a JSON object")
        if type(importance) not in {int, float} or not math.isfinite(float(importance)) or not 0 <= importance <= 1:
            raise ValueError("importance must be a finite number between 0 and 1")

        memory_id = uuid.uuid4().hex
        timestamp = self._now()
        record = {
            "schema": "dgm-mat.memory-engine-record.v1",
            "memory_id": memory_id,
            "project_id": project,
            "domain": domain,
            "importance": float(importance),
            "timestamp": timestamp,
            "content": content,
        }
        try:
            serialized = json.dumps(record, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
        except (TypeError, ValueError) as exc:
            raise ValueError("content must be JSON serializable") from exc
        if len(serialized) > 100_000:
            raise ValueError("serialized memory record exceeds the 100000-character searchable-record limit")
        digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
        filename = f"{domain}_{memory_id}.json"
        path = self.storage.get_path("memory", filename)
        temporary = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
        try:
            with temporary.open("x", encoding="utf-8", newline="") as stream:
                stream.write(serialized)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

        provenance = {
            "source_kind": "memory_engine",
            "source_ref": f"memory/{filename}",
            "source_sha256": digest,
            "project_id": project,
            "memory_id": memory_id,
            "domain": domain,
            "importance": float(importance),
            "stored_at": timestamp,
            "classification": "raw_unclassified",
            "verified": False,
        }
        conversation_id = f"memory_engine:{domain}"
        try:
            self.raw_importer._ensure_schema()
            with self.raw_importer._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                source = db.execute("SELECT project_id FROM raw_evidence_sources WHERE source_sha256=?", (digest,)).fetchone()
                if source is not None and source["project_id"] != project:
                    raise ValueError("memory source is already bound to another project")
                existing = db.execute(
                    "SELECT project_id FROM raw_source_messages WHERE source_sha256=? AND conversation_id=? AND message_id=?",
                    (digest, conversation_id, memory_id),
                ).fetchone()
                if existing is not None and existing["project_id"] != project:
                    raise ValueError("memory record is already bound to another project")
                if source is None:
                    db.execute(
                        "INSERT INTO raw_evidence_sources(source_sha256,project_id,archive_relpath,provider,conversation_count,message_count,imported_at) VALUES(?,?,?,?,?,?,?)",
                        (digest, project, f"memory/{filename}", "memory_engine", 1, 1, timestamp),
                    )
                if existing is None:
                    db.execute(
                        "INSERT INTO raw_source_messages(project_id,source_sha256,conversation_id,message_id,sequence,provider,author,message_text,timestamp,provenance_json,search_text) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (project, digest, conversation_id, memory_id, 0, "memory_engine", "unknown", serialized, timestamp, self._json(provenance), serialized.casefold()),
                    )
        except ValueError:
            path.unlink(missing_ok=True)
            raise
        except Exception as exc:
            path.unlink(missing_ok=True)
            raise RuntimeError("search_index_write_failed_memory_not_stored") from exc

        return {
            "status": "stored",
            "memory_id": memory_id,
            "project_id": project,
            "domain": domain,
            "kind": "raw_source_evidence",
            "category": "raw_evidence",
            "verified_fact": False,
            "classification": "raw_unclassified",
            "provenance": provenance,
            "path": str(path),
            "source_sha256": digest,
            "provider_contacted": False,
            "network_used": False,
        }

    def search_memory(self, query: str, domain: str | None = None, *, project_id: str | None = None, limit: int = 20) -> dict[str, Any]:
        """Search the existing bounded unified index; never infer project identity."""
        project = canonical_project_id(project_id)
        if domain is not None and (type(domain) is not str or domain not in self.DOMAINS):
            raise ValueError("domain must be one of episodic, semantic, execution, architecture")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("limit must be an integer between 1 and 50")
        # Domain filtering happens here, so fetch the widest bounded window
        # first; filtering after applying the caller's limit would drop
        # matching-domain records ranked below other domains.
        fetch_limit = 50 if domain is not None else limit
        result = UnifiedProjectMemorySearch(raw_importer=self.raw_importer).search(
            project_id=project, query=query, limit=fetch_limit
        )
        items = result["items"]
        if domain is not None:
            items = [
                item for item in items
                if isinstance(item.get("provenance"), dict)
                and (
                    item["provenance"].get("domain")
                    or (item["provenance"].get("raw_provenance") or {}).get("domain")
                ) == domain
            ][:limit]
        result = {**result, "items": items, "count": len(items), "requested_domain": domain}
        if not items and not result.get("stores_unavailable"):
            result["status"] = "no_results"
        return result

    def consolidate(self) -> dict[str, Any]:
        """Consolidation is unavailable until a bounded immutable algorithm exists."""
        return {
            "status": "not_implemented",
            "reason": "bounded_non_destructive_consolidation_not_implemented",
            "mutated": False,
            "history_rewritten": False,
            "provider_contacted": False,
            "network_used": False,
        }
