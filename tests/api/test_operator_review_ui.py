from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.api.auth_middleware import LocalSessionAuthMiddleware
from core.api.local_auth_api import (
    extension_session_manager,
    router as local_auth_router,
    session_manager,
)
from core.api.operator_review_api import router as operator_review_router


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(local_auth_router)
    app.include_router(operator_review_router)
    app.add_middleware(
        LocalSessionAuthMiddleware,
        routes=app.router.routes,
        session_manager=session_manager,
        additional_session_managers=(extension_session_manager,),
    )
    return app


def test_review_page_is_loopback_only_and_has_no_external_resources():
    app = _app()
    local = TestClient(app, client=("127.0.0.1", 43111))
    response = local.get("/operator/review")
    assert response.status_code == 200
    assert "connect-src 'self'" in response.headers["content-security-policy"]
    assert response.headers["cache-control"] == "no-store"
    assert "fetch(path" in response.text
    assert 'id="connect-button"' in response.text
    assert 'addEventListener("click",start)' in response.text
    assert "start();" not in response.text
    assert "https://" not in response.text
    assert "http://" not in response.text

    remote = TestClient(app, client=("192.0.2.10", 43112))
    denied = remote.get("/operator/review")
    assert denied.status_code == 403


def test_operator_review_pairing_grants_operator_only_to_loopback_client(monkeypatch):
    from core.api import local_auth_api
    monkeypatch.setattr(local_auth_api, "_attempts", {})
    app = _app()
    local = TestClient(app, client=("127.0.0.1", 43113))
    issued = local.get("/auth/pairing-code")
    assert issued.status_code == 200
    paired = local.post(
        "/auth/pair",
        json={
            "code": issued.json()["pairing_code"],
            "client_id": "dgm-mat-operator-review",
        },
    )
    assert paired.status_code == 201
    principal = session_manager.authenticate(paired.json()["access_token"])
    assert principal is not None
    assert principal.scopes == frozenset({"local-client", "operator"})

    remote_code = local.get("/auth/pairing-code").json()["pairing_code"]
    remote = TestClient(app, client=("192.0.2.11", 43114))
    remote_pair = remote.post(
        "/auth/pair",
        json={
            "code": remote_code,
            "client_id": "dgm-mat-operator-review",
        },
    )
    assert remote_pair.status_code == 403
