# Path: C:\\ProgramasGodMode\\DGM-MAT\\core\\api\\local_auth_api.py
"""Loopback-only bootstrap-to-session endpoint; existing routes are not yet enforced."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, constr

from core.api.local_sessions import LocalSessionManager

router = APIRouter(prefix="/auth", tags=["local-auth"])
session_manager = LocalSessionManager(ttl_seconds=1800)
# The Chrome extension receives only the two narrow browser scopes and an 8-hour
# local session. It never receives the operator scope.
EXTENSION_SESSION_SCOPES = frozenset({"browser-capture", "browser-consult-control"})
extension_session_manager = LocalSessionManager(ttl_seconds=8 * 60 * 60)
MOBILE_PAIR_CLIENT_IDS = frozenset({"dgm-mat-mobile-android", "dgm-mat-mobile-web"})
LOCAL_REVIEW_CLIENT_ID = "dgm-mat-operator-review"
_lock = threading.Lock()
_attempts: dict[str, list[float]] = {}
_RATE_WINDOW_SECONDS = 60.0
_MAX_ATTEMPTS_PER_WINDOW = 8
def _allowed_origins() -> set[str]:
    origins = {
        "http://127.0.0.1:8181",
        "http://localhost:8181",
        "https://localhost",
    }
    extension_id = os.getenv("DGM_CHROME_EXTENSION_ID", "").strip()
    if len(extension_id) == 32 and all(char in "abcdefghijklmnop" for char in extension_id):
        origins.add("chrome-extension://" + extension_id)
    return origins


class SessionRequest(BaseModel):
    client_id: constr(strip_whitespace=True, min_length=1, max_length=64)

    model_config = ConfigDict(extra="forbid")

class PairingRequest(BaseModel):
    code: constr(strip_whitespace=True, min_length=8, max_length=64)
    client_id: constr(strip_whitespace=True, min_length=1, max_length=64)

    model_config = ConfigDict(extra="forbid")


_pairing_lock = threading.Lock()
_pairing_digest: bytes | None = None
_pairing_expires_at = 0.0
_PAIRING_TTL_SECONDS = 300


def _bootstrap_path() -> Path:
    override = os.getenv("DGM_LOCAL_BOOTSTRAP_FILE")
    if override:
        return Path(override)
    local_app_data = os.getenv("LOCALAPPDATA")
    if not local_app_data:
        raise HTTPException(status_code=503, detail="Local bootstrap credential is not configured.")
    return Path(local_app_data) / "DGM-MAT" / "security" / "bootstrap.token"


def _read_bootstrap_token() -> str:
    try:
        token = _bootstrap_path().read_text(encoding="utf-8")
    except OSError:
        raise HTTPException(status_code=503, detail="Local bootstrap credential is not configured.")
    if not token or len(token) < 60 or token != token.strip():
        raise HTTPException(status_code=503, detail="Local bootstrap credential is invalid.")
    return token


def _is_loopback(request: Request) -> bool:
    client = request.client
    if client is None:
        return False
    host = client.host.strip("[]").casefold()
    return host == "localhost" or host == "127.0.0.1" or host == "::1"


def _check_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin is not None and origin not in _allowed_origins():
        raise HTTPException(status_code=403, detail="Origin is not allowed for local pairing.")


def _rate_limit(client_key: str) -> None:
    now = time.monotonic()
    with _lock:
        recent = [stamp for stamp in _attempts.get(client_key, []) if now - stamp < _RATE_WINDOW_SECONDS]
        if len(recent) >= _MAX_ATTEMPTS_PER_WINDOW:
            _attempts[client_key] = recent
            raise HTTPException(status_code=429, detail="Too many local session attempts.")
        recent.append(now)
        _attempts[client_key] = recent


@router.post("/session", status_code=201)
def create_local_session(
    payload: SessionRequest,
    request: Request,
    authorization: Optional[str] = Header(default=None),
):
    """Exchange a protected PC-local bootstrap secret for a short-lived session."""
    if not _is_loopback(request):
        raise HTTPException(status_code=403, detail="Local session issuance is loopback-only.")
    _check_origin(request)
    client_key = request.client.host if request.client else "unknown"
    _rate_limit(client_key)
    expected = _read_bootstrap_token()
    if not isinstance(authorization, str):
        raise HTTPException(status_code=401, detail="Bootstrap bearer credential required.")
    scheme, separator, supplied = authorization.partition(" ")
    if not separator or scheme.casefold() != "bearer" or not supplied or supplied.strip() != supplied:
        raise HTTPException(status_code=401, detail="Bootstrap bearer credential required.")
    if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Invalid bootstrap credential.")

    # Scope is chosen by server policy, never supplied by the caller.
    if payload.client_id == "dgm-mat-chrome-extension":
        token, principal = extension_session_manager.create_session(
            subject=payload.client_id,
            scopes=set(EXTENSION_SESSION_SCOPES),
        )
    else:
        token, principal = session_manager.create_session(
            subject=payload.client_id,
            scopes={"local-client", "operator"},
        )
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": int(principal.expires_at - principal.issued_at),
        "expires_at": principal.expires_at,
        "session_id": principal.session_id,
        "scopes": sorted(principal.scopes),
    }


@router.get("/pairing-code")
def create_pairing_code(request: Request, response: Response):
    """Issue a one-time code only to a browser on the PC itself."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    global _pairing_digest, _pairing_expires_at
    if not _is_loopback(request):
        raise HTTPException(status_code=403, detail="Pairing code can only be created on the DGM-MAT PC.")
    _check_origin(request)
    client_key = "pairing-code:" + (request.client.host if request.client else "unknown")
    _rate_limit(client_key)
    code = secrets.token_urlsafe(12)
    digest = hashlib.sha256(code.encode("utf-8")).digest()
    with _pairing_lock:
        _pairing_digest = digest
        _pairing_expires_at = time.monotonic() + _PAIRING_TTL_SECONDS
    return {
        "pairing_code": code,
        "expires_in": _PAIRING_TTL_SECONDS,
        "instructions": "Introduz este código na aplicação DGM-MAT no telemóvel. Só pode ser usado uma vez.",
    }


@router.post("/pair", status_code=201)
def pair_mobile_client(payload: PairingRequest, request: Request):
    """Exchange a short-lived PC-local pairing code for an allowlisted scoped client session."""
    global _pairing_digest, _pairing_expires_at
    # A pairing code must not let a remote caller choose a privileged client
    # identity. The desktop cockpit uses the separate loopback-only bootstrap
    # exchange; remote pairing is limited to the mobile and browser clients.
    if (
        payload.client_id != "dgm-mat-chrome-extension"
        and payload.client_id not in MOBILE_PAIR_CLIENT_IDS
        and payload.client_id != LOCAL_REVIEW_CLIENT_ID
    ):
        raise HTTPException(status_code=400, detail="Unsupported pairing client.")
    # The desktop review page is strictly loopback-only. Existing mobile
    # pairing remains available to already paired clients over trusted paths.
    if payload.client_id == LOCAL_REVIEW_CLIENT_ID and not _is_loopback(request):
        raise HTTPException(status_code=403, detail="Operator review pairing is loopback-only.")
    _check_origin(request)
    client_key = "pair:" + (request.client.host if request.client else "unknown")
    _rate_limit(client_key)
    supplied_digest = hashlib.sha256(payload.code.encode("utf-8")).digest()
    with _pairing_lock:
        valid = (
            _pairing_digest is not None
            and time.monotonic() < _pairing_expires_at
            and hmac.compare_digest(supplied_digest, _pairing_digest)
        )
        if valid:
            _pairing_digest = None
            _pairing_expires_at = 0.0
    if not valid:
        raise HTTPException(status_code=401, detail="Código de emparelhamento inválido, expirado ou já utilizado.")

    if payload.client_id == "dgm-mat-chrome-extension":
        token, principal = extension_session_manager.create_session(
            subject=payload.client_id,
            scopes=set(EXTENSION_SESSION_SCOPES),
        )
    elif payload.client_id == LOCAL_REVIEW_CLIENT_ID:
        token, principal = session_manager.create_session(
            subject=payload.client_id,
            scopes={"local-client", "operator"},
        )
    else:
        token, principal = session_manager.create_session(
            subject=payload.client_id,
            scopes={"local-client", "mobile-read", "mobile-chat", "mobile-maintenance"},
        )
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": int(principal.expires_at - principal.issued_at),
        "expires_at": principal.expires_at,
        "session_id": principal.session_id,
        "scopes": sorted(principal.scopes),
    }
