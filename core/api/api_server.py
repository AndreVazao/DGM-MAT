# Path: C:\ProgramasGodMode\DGM-MAT\core\api\api_server.py
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from shared.config.settings import API_HOST, API_PORT
from core.realtime.websocket_manager import manager
from core.api.runtime_api import router as runtime_router
from core.api.mobile_bridge import router as mobile_router
from core.api.usb_recovery_api import router as usb_recovery_router
from core.operator.usb_recovery import start_usb_recovery_monitor
from core.api.governance_api import router as governance_router
from core.api.dgm_hub_agents_api import router as dgm_hub_agents_router
from core.api.provider_execution_api import router as provider_execution_router
from core.api.recovery_api import router as recovery_router
from core.api.browser_capture_api import router as browser_capture_router
from core.api.browser_operator_api import router as browser_operator_router
from core.api.browser_consult_api import router as browser_consult_router
from core.api.repository_learning_api import router as repository_learning_router
from core.api.auto_help_api import router as auto_help_router
from core.api.conversation_archive_api import router as conversation_archive_router
from core.api.patch_owner_api import router as patch_owner_router
from core.api.operator_review_api import router as operator_review_router
from core.api.local_auth_api import (
    router as local_auth_router,
    session_manager,
    extension_session_manager,
)
from core.api.auth_middleware import LocalSessionAuthMiddleware
from core.federation.node_identity import local_node
from core.federation.rendezvous_client import RendezvousClient
from core.organization.dgm_hub_meeting_observer import get_hub_meeting_observer
from core.vault.github_reference_verifier import GitHubReferenceVerifierWorker


app = FastAPI(title="DGM-MAT API")
_github_reference_verifier_worker: GitHubReferenceVerifierWorker | None = None

def _cors_allowed_origins() -> list[str]:
    origins = ["http://127.0.0.1:8181", "http://localhost:8181", "https://localhost"]
    extension_id = os.getenv("DGM_CHROME_EXTENSION_ID", "").strip()
    if len(extension_id) == 32 and all(char in "abcdefghijklmnop" for char in extension_id):
        origins.append("chrome-extension://" + extension_id)
    return origins


app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_allowed_origins(),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-DGM-Governance-Credential"],
)

app.include_router(runtime_router)
app.include_router(mobile_router)
app.include_router(usb_recovery_router)
app.include_router(governance_router)
app.include_router(dgm_hub_agents_router)
app.include_router(provider_execution_router)
app.include_router(recovery_router)
app.include_router(browser_capture_router)
app.include_router(browser_operator_router)
app.include_router(browser_consult_router)
app.include_router(repository_learning_router)
app.include_router(auto_help_router)
app.include_router(conversation_archive_router)
app.include_router(local_auth_router)
app.include_router(patch_owner_router)
app.include_router(operator_review_router)


@app.get("/health")
def health():
    return {"status": "healthy", "service": "dgm-mat"}


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)


def _tailscale_endpoint() -> str | None:
    try:
        payload = json.loads(
            subprocess.check_output(
                ["tailscale", "status", "--json"],
                text=True,
                timeout=3,
            )
        )
        self_node = payload.get("Self", {})
        dns_name = str(self_node.get("DNSName") or "").rstrip(".")
        if dns_name:
            return "https://" + dns_name
        ipv4 = next(
            (str(ip) for ip in self_node.get("TailscaleIPs", []) if "." in str(ip)),
            None,
        )
        return "http://" + ipv4 + ":8181" if ipv4 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _register_rendezvous() -> None:
    try:
        endpoint = _tailscale_endpoint()
        RendezvousClient().register(
            node_id=local_node.node_id,
            node_type="home-pc",
            name=local_node.hostname,
            endpoint=endpoint,
            capabilities=[
                "api",
                "cockpit",
                "mobile-chat",
                "conversation-intelligence",
                "filesystem",
                "git",
                "telescope",
                "ollama-local-ai",
            ],
            version="phase-45-mobile-cockpit",
            ttl_seconds=180,
        )
    except Exception:
        return


RENDEZVOUS_ENABLED_ENV = "DGM_RENDEZVOUS_ENABLED"
RENDEZVOUS_INTERVAL_ENV = "DGM_RENDEZVOUS_INTERVAL_SECONDS"
DEFAULT_RENDEZVOUS_INTERVAL_SECONDS = 20 * 60


def _rendezvous_interval_seconds() -> int:
    """Return a bounded heartbeat interval; default to 20 minutes."""
    try:
        configured = int(os.getenv(RENDEZVOUS_INTERVAL_ENV, str(DEFAULT_RENDEZVOUS_INTERVAL_SECONDS)))
    except (TypeError, ValueError):
        configured = DEFAULT_RENDEZVOUS_INTERVAL_SECONDS
    return max(60, min(configured, 24 * 60 * 60))


def _rendezvous_heartbeat() -> None:
    interval = _rendezvous_interval_seconds()
    while True:
        _register_rendezvous()
        time.sleep(interval)


@app.on_event("startup")
def start_rendezvous_heartbeat() -> None:
    # Disabled by default until mobile/federation deployment is intentionally activated.
    if os.getenv(RENDEZVOUS_ENABLED_ENV, "0").strip().lower() not in {"1", "true", "yes", "on"}:
        return
    thread = threading.Thread(
        target=_rendezvous_heartbeat,
        name="dgm-rendezvous-heartbeat",
        daemon=True,
    )
    thread.start()


@app.on_event("startup")
def start_github_reference_verifier() -> None:
    """Verify newly indexed public repository references in bounded background batches."""
    global _github_reference_verifier_worker
    try:
        _github_reference_verifier_worker = GitHubReferenceVerifierWorker()
        _github_reference_verifier_worker.start()
    except Exception:
        logging.getLogger(__name__).exception(
            "GitHub reference verifier could not start; API startup continues safely."
        )


@app.on_event("shutdown")
def stop_github_reference_verifier() -> None:
    worker = _github_reference_verifier_worker
    if worker is not None:
        worker.stop()


@app.on_event("startup")
def start_usb_recovery() -> None:
    # The monitor only performs safe ADB reconnection; it never wipes app/device data.
    start_usb_recovery_monitor()


def _run_vault_bootstrap() -> None:
    try:
        from core.vault.bootstrap import bootstrap_vault

        report = bootstrap_vault()
        logging.getLogger(__name__).info(
            "DGM-MAT Vault bootstrap %s: %s conversations archived, %s duplicates, tree %s",
            report["status"],
            report["progress_sync"]["conversations_archived"],
            report["progress_sync"]["duplicates_detected"],
            report["repository_tree"]["snapshot_id"],
        )
    except Exception:
        logging.getLogger(__name__).exception(
            "DGM-MAT Vault bootstrap failed; source runtime and repository data were preserved"
        )


@app.on_event("startup")
def start_vault_bootstrap() -> None:
    # Opt-in until the first real Windows performance and persistence acceptance.
    if os.getenv("DGM_VAULT_BOOTSTRAP_ENABLED", "0").strip().lower() not in {"1", "true", "yes", "on"}:
        return
    thread = threading.Thread(
        target=_run_vault_bootstrap,
        name="dgm-vault-bootstrap",
        daemon=True,
    )
    thread.start()


def _sibling_repository_roots() -> list[Path]:
    """Resolve sibling checkouts for source runs and frozen Windows executables."""
    roots: list[Path] = []
    if getattr(sys, "frozen", False):
        executable = Path(sys.executable).resolve()
        if len(executable.parents) >= 3:
            # Standard install: <repos>\\DGM-MAT\\installed\\DGM-MAT.exe
            roots.append(executable.parents[2])
    source_root = Path(__file__).resolve().parents[3]
    if source_root not in roots:
        roots.append(source_root)
    return roots


def _pc_cockpit_directory() -> Path | None:
    """Find the optional PC cockpit without making it a backend dependency.

    The backend remains fully usable when the frontend repository is absent.
    An explicit path wins; otherwise look for the sibling checkout used by the
    standard local GodMode layout.
    """
    configured = os.getenv("DGM_PC_COCKPIT_PATH")
    # An explicit but invalid path is treated as unavailable; do not silently
    # switch to a different checkout than the operator configured.
    candidates = (
        [Path(configured)]
        if configured
        else [root / "DGM-Cockpit-Frontend" for root in _sibling_repository_roots()]
    )
    for candidate in candidates:
        if (
            candidate
            and candidate.is_dir()
            and (candidate / "index.html").is_file()
            and (candidate / "app.js").is_file()
            and (candidate / "styles.css").is_file()
        ):
            return candidate
    return None


def _mobile_ui_directory() -> Path | None:
    configured = os.getenv("DGM_MOBILE_UI_PATH")
    pc_configured = os.getenv("DGM_PC_COCKPIT_PATH")
    candidates = (
        [Path(configured)]
        if configured
        else [root / "DGM-MAT-Mobile" / "web" for root in _sibling_repository_roots()]
    )
    pc_path = Path(pc_configured).resolve() if pc_configured else None
    for candidate in candidates:
        if not candidate or not candidate.is_dir() or not (candidate / "index.html").is_file():
            continue
        resolved = candidate.resolve()
        # Migrate the legacy setup where DGM_MOBILE_UI_PATH pointed at the PC
        # cockpit. Do not mount that same interface at both /app and /cockpit.
        if candidate.name.casefold() == "dgm-cockpit-frontend" or (pc_path and resolved == pc_path):
            continue
        return candidate
    return None


mobile_ui = _mobile_ui_directory()
if mobile_ui:
    app.mount("/app", StaticFiles(directory=str(mobile_ui), html=True), name="mobile-app")

# The PC cockpit is optional and separate from the mobile/PWA shell. If it is
# missing, the API still starts normally and all backend capabilities remain
# available to other local clients.
pc_cockpit = _pc_cockpit_directory()
if pc_cockpit:
    app.mount("/cockpit", StaticFiles(directory=str(pc_cockpit), html=True), name="pc-cockpit")

# Enforce the route inventory after all HTTP/WebSocket routes and the optional UI mount are registered.
# Keep this middleware outermost; it validates sessions before route handlers run.
app.add_middleware(
    LocalSessionAuthMiddleware,
    routes=app.router.routes,
    session_manager=session_manager,
    additional_session_managers=(extension_session_manager,),
)


_api_server = None
_api_server_lock = threading.RLock()


def request_api_shutdown() -> bool:
    """Ask the active Uvicorn server to stop after the current request completes."""
    with _api_server_lock:
        server = _api_server
        if server is None:
            return False
        server.should_exit = True
        return True


def run_api():
    import uvicorn

    global _api_server
    server = uvicorn.Server(
        uvicorn.Config(app, host=API_HOST, port=API_PORT, log_level="info")
    )
    with _api_server_lock:
        _api_server = server
    try:
        server.run()
    finally:
        with _api_server_lock:
            if _api_server is server:
                _api_server = None


# DGM-HUB passive meeting observer. It only polls the local read-only history API.
@app.on_event("startup")
def start_dgm_hub_meeting_observer() -> None:
    enabled = os.getenv("DGM_HUB_OBSERVER_ENABLED", "1").strip().casefold()
    if enabled in {"0", "false", "no", "off", "disabled"}:
        return
    try:
        get_hub_meeting_observer().start()
    except Exception:
        logging.getLogger(__name__).exception(
            "DGM-HUB observer could not start; DGM-MAT API startup continues safely."
        )


@app.on_event("shutdown")
def stop_dgm_hub_meeting_observer() -> None:
    try:
        get_hub_meeting_observer().stop()
    except Exception:
        logging.getLogger(__name__).exception("DGM-HUB observer shutdown failed.")


@app.on_event("shutdown")
def signal_runtime_owner_after_api_drain() -> None:
    """Wake the runtime owner only after Uvicorn has drained active API requests."""
    from core.runtime.runtime_control import request_runtime_shutdown

    request_runtime_shutdown()
