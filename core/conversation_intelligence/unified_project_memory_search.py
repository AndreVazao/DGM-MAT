from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

from core.conversation_intelligence.project_memory_search import (
    ProjectScopedMemorySearch,
    canonical_project_id,
    project_memory_store_paths,
)
from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawEvidenceImporter

_TOKEN = re.compile(r"[^\W_][\w.-]{0,63}", re.UNICODE)
_KINDS = {"raw_source_evidence", "user_intent", "ai_proposal", "user_decision", "verified_fact"}
_KNOWLEDGE_KINDS = {
    "intent": "user_intent",
    "proposal": "ai_proposal",
    "decision": "user_decision",
    "verified_fact": "verified_fact",
}
_MAX_STORE_RESULTS = 50


class UnifiedProjectMemorySearch:
    """One bounded, read-only query across explicit project-scoped memory stores."""

    MAX_QUERY_CHARS = 200
    MAX_LIMIT = 50

    def __init__(self, *, knowledge_stores=None, raw_importer=None) -> None:
        self._knowledge_stores = knowledge_stores
        self._raw_importer = raw_importer

    @staticmethod
    def _matches(text: str, tokens: list[str]) -> list[str]:
        present = {token.casefold() for token in _TOKEN.findall(text or "")}
        return [token for token in tokens if token in present]

    @staticmethod
    def _sort_key(item: dict[str, Any]) -> tuple:
        return (
            -len(item["matched_terms"]),
            item["kind"],
            item["category"],
            item.get("store", ""),
            item.get("record_id", ""),
            item.get("source_sha256", ""),
            item.get("conversation_id", ""),
            item.get("message_id", ""),
        )

    def search(
        self,
        *,
        project_id: str,
        query: str,
        kind: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        project = canonical_project_id(project_id)
        if type(query) is not str or not query.strip() or len(query) > self.MAX_QUERY_CHARS:
            raise ValueError("query must be a non-empty string of at most 200 characters")
        if type(limit) is not int or not 1 <= limit <= self.MAX_LIMIT:
            raise ValueError("limit must be an integer between 1 and 50")
        if kind is not None and kind not in _KINDS:
            raise ValueError("unsupported unified memory kind")
        tokens = list(dict.fromkeys(token.casefold() for token in _TOKEN.findall(query)))
        if len(tokens) > 12:
            raise ValueError("query must contain at most 12 unique searchable tokens")
        if not tokens:
            raise ValueError("query must contain at least one searchable token")

        results: list[dict[str, Any]] = []
        stores: list[dict[str, Any]] = []
        unavailable: list[str] = []
        classified_message_keys: set[tuple[str, str, str]] = set()
        classification_resolution_complete = False

        # Raw Vault records and their explicit classifications share one
        # physical store. The classified form wins for the same source message.
        raw_status = "not_present"
        raw_count = 0
        try:
            raw_importer = self._raw_importer or VaultRawEvidenceImporter()
            raw_path = raw_importer.database_path
            if raw_path.is_file():
                # Resolve every classified identity independently of query and result caps.
                with raw_importer._connect(read_only=True) as classification_db:
                    table = classification_db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_message_classifications'"
                    ).fetchone()
                    if table is None:
                        raw_status = "classification_index_unavailable"
                    else:
                        offset = 0
                        page_size = 500
                        while True:
                            key_page = classification_db.execute(
                                "SELECT source_sha256,conversation_id,message_id "
                                "FROM raw_message_classifications WHERE project_id=? "
                                "ORDER BY source_sha256,conversation_id,message_id LIMIT ? OFFSET ?",
                                (project, page_size, offset),
                            ).fetchall()
                            classified_message_keys.update((
                                str(row["source_sha256"] or ""),
                                str(row["conversation_id"] or ""),
                                str(row["message_id"] or ""),
                            ) for row in key_page)
                            if len(key_page) < page_size:
                                classification_resolution_complete = True
                                break
                            offset += len(key_page)
                raw_result = raw_importer.search(
                    project_id=project, query=query, limit=_MAX_STORE_RESULTS,
                )
                raw_status = raw_result.get("status", "unknown")
                if raw_status in {"ok", "no_results", "empty_query"}:
                    raw_status = "searched"
                elif raw_status != "index_unavailable":
                    raw_status = "unavailable"
                for raw in raw_result.get("items", []):
                    matched = self._matches(raw.get("text", ""), tokens)
                    if not matched:
                        continue
                    key = (
                        str(raw.get("source_sha256") or ""),
                        str(raw.get("conversation_id") or ""),
                        str(raw.get("message_id") or ""),
                    )
                    if kind not in (None, "raw_source_evidence"):
                        continue
                    results.append({
                        **raw,
                        "kind": "raw_source_evidence",
                        "category": "raw_evidence",
                        "record_type": "raw_source_evidence",
                        "verified_fact": False,
                        "matched_terms": matched,
                        "store": "raw_vault",
                    })
                    raw_count += 1

                if kind != "verified_fact":
                    for classification_kind in ("user_intent", "ai_proposal", "user_decision"):
                        classified = raw_importer.search_classified(
                            project_id=project,
                            kind=classification_kind,
                            query=query,
                            limit=None,
                        )
                        classified_status = classified.get("status", "unknown")
                        if classified_status in {"index_unavailable", "classification_index_unavailable"}:
                            raw_status = "index_unavailable"
                            classification_resolution_complete = False
                        elif classified_status not in {"ok", "no_results"}:
                            raw_status = "unavailable"
                            classification_resolution_complete = False
                        for entry in classified.get("items", []):
                            matched = self._matches(entry.get("text", ""), tokens)
                            if not matched:
                                continue
                            key = (
                                str(entry.get("source_sha256") or ""),
                                str(entry.get("conversation_id") or ""),
                                str(entry.get("message_id") or ""),
                            )
                            if kind not in (None, classification_kind):
                                continue
                            results.append({
                                **entry,
                                "kind": classification_kind,
                                "category": "raw_classification",
                                "record_type": "classified_raw_evidence",
                                "verified_fact": False,
                                "matched_terms": matched,
                                "store": "raw_vault",
                                "provenance": {
                                    **(entry.get("provenance") or {}),
                                    "raw_source_link": {
                                        "source_sha256": key[0],
                                        "conversation_id": key[1],
                                        "message_id": key[2],
                                    },
                                },
                            })
                            raw_count += 1
                stores.append({
                    "name": "raw_vault",
                    "status": raw_status,
                    "records_returned_before_deduplication": raw_count,
                })
                if raw_status in {"unavailable", "index_unavailable"}:
                    unavailable.append("raw_vault")
            else:
                classification_resolution_complete = True
                stores.append({"name": "raw_vault", "status": "not_present", "records_returned_before_deduplication": 0})
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            stores.append({
                "name": "raw_vault",
                "status": "unavailable",
                "error": type(exc).__name__,
                "records_returned_before_deduplication": 0,
            })
            unavailable.append("raw_vault")

        # Never present raw as definitive when the classification index was incomplete.
        if not classification_resolution_complete:
            results = [item for item in results if item.get("kind") != "raw_source_evidence"]
            if "raw_vault" not in unavailable:
                unavailable.append("raw_vault")
            if raw_status not in {"unavailable", "index_unavailable", "classification_index_unavailable"}:
                raw_status = "classification_resolution_incomplete"
            for store in stores:
                if store.get("name") == "raw_vault" and store.get("status") == "searched":
                    store["status"] = raw_status

        # Suppress the raw row whenever its explicit classification is present.
        if classified_message_keys:
            results = [
                item for item in results
                if not (
                    item.get("kind") == "raw_source_evidence"
                    and (
                        str(item.get("source_sha256") or ""),
                        str(item.get("conversation_id") or ""),
                        str(item.get("message_id") or ""),
                    ) in classified_message_keys
                )
            ]

        try:
            knowledge_stores = self._knowledge_stores
            if knowledge_stores is None:
                knowledge_stores = project_memory_store_paths()
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            knowledge_stores = []
            stores.append({
                "name": "knowledge_store_discovery",
                "status": "unavailable",
                "error": type(exc).__name__,
                "records_returned_before_deduplication": 0,
            })
            unavailable.append("knowledge_store_discovery")

        for store_name, database in knowledge_stores:
            try:
                path = Path(database)
                if not path.is_file():
                    stores.append({"name": store_name, "status": "not_present", "records_returned_before_deduplication": 0})
                    continue
                if ProjectScopedMemorySearch.store_requires_existing_shm(path) or ProjectScopedMemorySearch.store_is_unreadable(path):
                    stores.append({"name": store_name, "status": "unavailable", "records_returned_before_deduplication": 0})
                    unavailable.append(store_name)
                    continue
                if not ProjectScopedMemorySearch.store_has_knowledge(path):
                    stores.append({"name": store_name, "status": "not_initialized", "records_returned_before_deduplication": 0})
                    continue
                if kind == "raw_source_evidence":
                    stores.append({"name": store_name, "status": "not_requested_by_kind_filter", "records_returned_before_deduplication": 0})
                    continue
                found = ProjectScopedMemorySearch(path, read_only=True).search(
                    project_id=project, query=query, limit=_MAX_STORE_RESULTS,
                )
                store_status = found.get("status", "unknown")
                count = 0
                for entry in found.get("items", []):
                    record_type = entry.get("record_type")
                    item_kind = _KNOWLEDGE_KINDS.get(record_type)
                    if item_kind is None or (kind is not None and kind != item_kind):
                        continue
                    item = {
                        **entry,
                        "kind": item_kind,
                        "category": "project_knowledge",
                        "record_type": record_type,
                        "verified_fact": item_kind == "verified_fact",
                        "store": store_name,
                        "matched_terms": list(entry.get("matched_terms") or []),
                    }
                    results.append(item)
                    count += 1
                stores.append({
                    "name": store_name,
                    "status": "index_unavailable" if store_status == "index_unavailable" else "searched",
                    "records_returned_before_deduplication": count,
                })
                if store_status == "index_unavailable":
                    unavailable.append(store_name)
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                stores.append({
                    "name": store_name,
                    "status": "unavailable",
                    "error": type(exc).__name__,
                    "records_returned_before_deduplication": 0,
                })
                unavailable.append(store_name)

        results.sort(key=self._sort_key)
        page = results[:limit]
        if unavailable:
            status = "partial_store_unavailable" if page else "store_unavailable"
        else:
            status = "ok" if page else "no_results"
        return {
            "status": status,
            "project_id": project,
            "query": query,
            "kind": kind,
            "limit": limit,
            "count": len(page),
            "items": page,
            "stores": stores,
            "stores_unavailable": sorted(set(unavailable)),
            "source": "local_unified_project_memory",
            "read_only": True,
            "network_used": False,
            "provider_contacted": False,
            "ranking": "matched_token_count_desc_then_kind_category_store_record_identity",
            "deduplication": "classified_raw_message_replaces_raw_source_message",
            "classification_resolution": {
                "status": "complete" if classification_resolution_complete else "incomplete",
                "keys_scanned": len(classified_message_keys),
                "raw_results_suppressed_when_incomplete": True,
            },
            "query_token_policy": "reject_more_than_12_unique_tokens",
        }
