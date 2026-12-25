from __future__ import annotations

import re
import sqlite3

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.api.repository_learning_api import repository_learning_service
from core.conversation_intelligence.telescope_archive_importer import TelescopeArchiveImporter

router = APIRouter(prefix="/runtime/conversations", tags=["conversation-archive"])
telescope_archive_importer = TelescopeArchiveImporter()


@router.get("/telescope/status")
def telescope_archive_status():
    """Return import coverage only; never return transcript content."""
    return telescope_archive_importer.get_status()


@router.post("/telescope/import")
def import_telescope_conversations():
    """Import the operator-approved Telescope export, preserving user/assistant roles."""
    try:
        repositories = repository_learning_service.list_repositories(200)
        return telescope_archive_importer.import_latest(repositories=repositories)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


class VaultRawImportRequest(BaseModel):
    project_id: str = Field(min_length=2, max_length=128)
    selected_pool_source_sha256: list[str] = Field(default_factory=list, max_length=100)

    model_config = ConfigDict(extra="forbid")

    @field_validator("selected_pool_source_sha256")
    @classmethod
    def validate_pool_source_selection(cls, values: list[str]) -> list[str]:
        if any(not re.fullmatch(r"[a-fA-F0-9]{64}", value) for value in values):
            raise ValueError("Selected shared-pool source identifiers must be SHA-256 hex digests")
        if len({value.casefold() for value in values}) != len(values):
            raise ValueError("Duplicate shared-pool source selections are not allowed")
        return values


def _require_vault_operator(request: Request) -> None:
    principal = getattr(request.state, "dgm_principal", {}) or {}
    if not isinstance(principal, dict):
        raise HTTPException(status_code=403, detail="Authenticated operator scope is required.")
    scopes = set(principal.get("scopes") or ())
    if not principal.get("session_id") or "operator" not in scopes:
        raise HTTPException(status_code=403, detail="Authenticated operator scope is required.")


@router.post("/vault/raw-import")
def import_vault_raw_evidence(payload: VaultRawImportRequest, request: Request):
    """Import raw Vault messages as unclassified, project-bound source evidence."""
    _require_vault_operator(request)
    from core.conversation_intelligence.project_memory_search import canonical_project_id
    from core.conversation_intelligence.vault_raw_evidence_importer import (
        VaultProjectAssignmentConflict,
        VaultRawEvidenceImporter,
    )
    try:
        canonical_project_id(payload.project_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        return VaultRawEvidenceImporter().import_project(
            payload.project_id,
            selected_pool_source_sha256=payload.selected_pool_source_sha256,
        )
    except VaultProjectAssignmentConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Vault root or selected archive is unavailable.") from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail="Local Vault read/write failed.") from exc


@router.get("/vault/raw-pool")
def list_vault_raw_pool_sources(request: Request):
    """List bounded shared-pool source digests; importing still requires explicit selection."""
    _require_vault_operator(request)
    from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawEvidenceImporter
    try:
        return VaultRawEvidenceImporter().list_pool_sources()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail="Local Vault pool inventory is unavailable.") from exc


@router.get("/vault/raw-search")
def search_vault_raw_evidence(
    request: Request,
    project_id: str = Query(..., min_length=2, max_length=128),
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=20, ge=1, le=50),
):
    """Read-only lexical search over raw source messages bound to one explicit project."""
    _require_vault_operator(request)
    from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawEvidenceImporter
    try:
        return VaultRawEvidenceImporter().search(project_id=project_id, query=q, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail="Local Vault search store is unavailable.") from exc


class VaultRawClassificationItem(BaseModel):
    source_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    conversation_id: str = Field(min_length=1, max_length=500)
    message_id: str = Field(min_length=1, max_length=500)
    kind: str = Field(pattern=r"^(user_intent|ai_proposal|user_decision)$")

    model_config = ConfigDict(extra="forbid")


class VaultRawClassificationRequest(BaseModel):
    project_id: str = Field(min_length=2, max_length=128)
    items: list[VaultRawClassificationItem] = Field(min_length=1, max_length=100)

    model_config = ConfigDict(extra="forbid")


@router.post("/vault/raw-classifications")
def classify_vault_raw_evidence(payload: VaultRawClassificationRequest, request: Request):
    """Explicitly classify raw Vault messages; never creates verified facts."""
    _require_vault_operator(request)
    from core.conversation_intelligence.project_memory_search import canonical_project_id
    from core.conversation_intelligence.vault_raw_evidence_importer import (
        VaultRawClassificationConflict,
        VaultRawClassificationNotFound,
        VaultRawEvidenceImporter,
    )
    try:
        project = canonical_project_id(payload.project_id)
        items = [item.model_dump() for item in payload.items]
        return VaultRawEvidenceImporter().classify_messages(
            project_id=project,
            items=items,
            operator_subject=str(request.state.dgm_principal.get("subject") or "operator"),
        )
    except VaultRawClassificationNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except VaultRawClassificationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail="Local Vault classification store is unavailable.") from exc


@router.get("/vault/classified-search")
def search_classified_vault_evidence(
    request: Request,
    project_id: str = Query(..., min_length=2, max_length=128),
    kind: str = Query(...),
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=20, ge=1, le=50),
):
    """Search only explicitly classified records inside one explicit project."""
    _require_vault_operator(request)
    from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawEvidenceImporter
    try:
        return VaultRawEvidenceImporter().search_classified(
            project_id=project_id, kind=kind, query=q, limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail="Local Vault classification search is unavailable.") from exc


class VaultRawClassificationPair(BaseModel):
    record_id: str = Field(min_length=8, max_length=1800, pattern=r"^raw1_[A-Za-z0-9_-]+$")
    kind: str = Field(pattern=r"^(user_intent|ai_proposal|user_decision)$")

    model_config = ConfigDict(extra="forbid")


class VaultRawClassificationBatchRequest(BaseModel):
    project_id: str = Field(min_length=2, max_length=128)
    items: list[VaultRawClassificationPair] = Field(min_length=1, max_length=100)

    model_config = ConfigDict(extra="forbid")

    @field_validator("items")
    @classmethod
    def validate_unique_record_ids(cls, values: list[VaultRawClassificationPair]) -> list[VaultRawClassificationPair]:
        identifiers = [item.record_id for item in values]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("Duplicate record_id in classification batch")
        return values


@router.get("/vault/raw-unclassified")
def list_vault_raw_unclassified(
    request: Request,
    project_id: str = Query(..., min_length=2, max_length=128),
    limit: int = Query(default=25, ge=1, le=50),
    offset: int = Query(default=0, ge=0, le=100000),
    provider: str | None = Query(default=None, min_length=1, max_length=100),
    source: str | None = Query(default=None, min_length=1, max_length=240),
    role: str | None = Query(default=None, min_length=1, max_length=100),
    excerpt_chars: int = Query(default=240, ge=40, le=500),
):
    """Read-only paginated queue of raw messages awaiting explicit operator classification."""
    _require_vault_operator(request)
    from core.conversation_intelligence.vault_raw_evidence_importer import VaultRawEvidenceImporter
    try:
        return VaultRawEvidenceImporter().list_unclassified(
            project_id=project_id, limit=limit, offset=offset,
            provider=provider, source=source, role=role, excerpt_chars=excerpt_chars,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail="Local Vault review queue is unavailable.") from exc


@router.post("/vault/raw-classification-batches/preview")
def preview_vault_raw_classification_batch(payload: VaultRawClassificationBatchRequest, request: Request):
    """Read-only validation of every explicit record_id/kind pair before classification."""
    _require_vault_operator(request)
    from core.conversation_intelligence.vault_raw_evidence_importer import (
        VaultRawClassificationConflict,
        VaultRawClassificationNotFound,
        VaultRawEvidenceImporter,
    )
    try:
        return VaultRawEvidenceImporter().preview_classification_batch(
            project_id=payload.project_id,
            items=[item.model_dump() for item in payload.items],
        )
    except VaultRawClassificationNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except VaultRawClassificationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail="Local Vault classification preview is unavailable.") from exc


@router.post("/vault/raw-classification-batches")
def apply_vault_raw_classification_batch(payload: VaultRawClassificationBatchRequest, request: Request):
    """Apply one fully preflighted explicit classification batch atomically."""
    _require_vault_operator(request)
    from core.conversation_intelligence.vault_raw_evidence_importer import (
        VaultRawClassificationConflict,
        VaultRawClassificationNotFound,
        VaultRawEvidenceImporter,
    )
    try:
        return VaultRawEvidenceImporter().classify_record_batch(
            project_id=payload.project_id,
            items=[item.model_dump() for item in payload.items],
            operator_subject=str(request.state.dgm_principal.get("subject") or "operator"),
        )
    except VaultRawClassificationNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except VaultRawClassificationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail="Local Vault classification write failed.") from exc


class OperatorTranscriptRawImportRequest(BaseModel):
    source_path: str = Field(min_length=1, max_length=4096)
    project_id: str = Field(min_length=2, max_length=128)
    provider: str = Field(pattern=r"^(grok|gemini|claude|deepseek|qwen|other)$")
    conversation_id: str | None = Field(default=None, max_length=500)
    title: str | None = Field(default=None, max_length=500)

    model_config = ConfigDict(extra="forbid")


@router.post("/transcripts/raw-import")
def import_operator_selected_transcript(payload: OperatorTranscriptRawImportRequest, request: Request):
    """Import one explicitly selected local AI transcript as raw, unclassified evidence."""
    _require_vault_operator(request)
    from core.conversation_intelligence.operator_transcript_raw_importer import (
        OperatorTranscriptRawImporter,
        TranscriptProjectConflict,
    )
    try:
        return OperatorTranscriptRawImporter().import_file(
            source_path=payload.source_path,
            project_id=payload.project_id,
            provider=payload.provider,
            conversation_id=payload.conversation_id,
            title=payload.title,
            operator_subject=str(request.state.dgm_principal.get("subject") or "operator"),
        )
    except TranscriptProjectConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Selected local transcript is unavailable.") from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail="Local transcript or Vault storage operation failed.") from exc
