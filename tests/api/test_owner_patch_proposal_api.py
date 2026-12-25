from __future__ import annotations
import hashlib, json
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from core.api import patch_owner_api
from core.api.auth_middleware import LocalSessionAuthMiddleware
from core.api.local_auth_api import extension_session_manager, session_manager

@pytest.fixture
def owner_api(monkeypatch, tmp_path):
    monkeypatch.setenv("DGM_OWNER_PATCH_DB_PATH", str(tmp_path / "owner-patch.sqlite3"))
    monkeypatch.setenv("DGM_PATCH_PROJECT_ALLOWLIST", json.dumps({"project-a":{"repository_id":"repo-a","repo_root":str(tmp_path/"repo"),"files":["src/module.py"]}}))
    (tmp_path/"repo"/"src").mkdir(parents=True)
    (tmp_path/"repo"/"src"/"module.py").write_text("VALUE = 1\n", encoding="utf-8")
    app=FastAPI()
    app.include_router(patch_owner_api.router)
    app.add_middleware(LocalSessionAuthMiddleware, routes=app.router.routes, session_manager=session_manager, additional_session_managers=(extension_session_manager,))
    token,_=session_manager.create_session(subject="owner-test",scopes={"local-client","operator"})
    reader,_=session_manager.create_session(subject="reader-test",scopes={"local-client"})
    extension,_=extension_session_manager.create_session(subject="extension-test",scopes={"browser-capture"})
    return TestClient(app), {"Authorization":"Bearer "+token}, {"Authorization":"Bearer "+reader}, {"Authorization":"Bearer "+extension}, tmp_path

class FakeProposal:
    status="proposed"; reason=None; diff="---"
    proposal_sha256=hashlib.sha256(b"---").hexdigest()
    source_sha256={"src/module.py":hashlib.sha256(b"VALUE = 1\n").hexdigest()}
    base_sha256=hashlib.sha256(json.dumps(source_sha256,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    def to_dict(self):
        return {"status":self.status,"project_id":"project-a","repository_id":"repo-a","objective":"Correct the module","diff":self.diff,"proposal_sha256":self.proposal_sha256,"base_sha256":self.base_sha256,"source_sha256":self.source_sha256,"read_only":True,"applied":False}

class FakeEngine:
    def __init__(self,*args,**kwargs): pass
    def propose(self,**kwargs):
        assert kwargs["project_id"]=="project-a" and kwargs["repository_id"]=="repo-a"
        assert kwargs["allowed_paths"]==["src/module.py"]
        return FakeProposal()

def create(client,headers):
    return client.post("/operator/patch-proposals",headers=headers,json={"project_id":"project-a","repository_id":"repo-a","objective":"Correct the module","allowed_paths":["src/module.py"]})

def confirmation(data):
    return {"proposal_sha256":data["proposal_sha256"],"base_sha256":data["base_sha256"],"context_sha256":data["context_sha256"]}

def test_http_auth_requires_operator_scope(owner_api,monkeypatch):
    client,owner,reader,extension,_=owner_api
    monkeypatch.setattr(patch_owner_api,"ReadOnlyPatchProposalEngine",FakeEngine)
    assert client.post("/operator/patch-proposals",json={}).status_code==401
    assert create(client,reader).status_code==403
    assert create(client,extension).status_code==403
    assert create(client,owner).status_code==201

def test_http_create_consult_confirm_and_audit_are_durable(owner_api,monkeypatch):
    client,owner,_,_,tmp_path=owner_api
    monkeypatch.setattr(patch_owner_api,"ReadOnlyPatchProposalEngine",FakeEngine)
    created=create(client,owner)
    assert created.status_code==201,created.text
    data=created.json()
    assert data["status"]=="PROPOSED" and data["saved"] is True and data["applied"] is False
    read=client.get("/operator/patch-proposals/"+data["proposal_id"],headers=owner)
    assert read.status_code==200 and read.json()["audit"][0]["event_type"]=="PROPOSAL_SAVED"
    confirmed=client.post("/operator/patch-proposals/"+data["proposal_id"]+"/confirm",headers=owner,json=confirmation(data))
    assert confirmed.status_code==201,confirmed.text
    assert confirmed.json()["status"]=="CONFIRMED" and confirmed.json()["applied"] is False
    persisted=client.get("/operator/patch-proposals/"+data["proposal_id"],headers=owner).json()
    assert persisted["status"]=="CONFIRMED" and persisted["approval_id"]==confirmed.json()["approval_id"]
    assert [item["event_type"] for item in persisted["audit"]]==["PROPOSAL_SAVED","OWNER_CONFIRMED"]
    audit=client.get("/operator/patch-proposals/"+data["proposal_id"]+"/audit",headers=owner)
    assert audit.status_code==200 and audit.json()["approval_audit"][0]["event_type"]=="CREATED"
    assert (tmp_path/"repo"/"src"/"module.py").read_text(encoding="utf-8")=="VALUE = 1\n"

def test_http_confirmation_replay_is_rejected(owner_api,monkeypatch):
    client,owner,_,_,_=owner_api
    monkeypatch.setattr(patch_owner_api,"ReadOnlyPatchProposalEngine",FakeEngine)
    data=create(client,owner).json()
    path="/operator/patch-proposals/"+data["proposal_id"]+"/confirm"
    assert client.post(path,headers=owner,json=confirmation(data)).status_code==201
    replay=client.post(path,headers=owner,json=confirmation(data))
    assert replay.status_code==409 and "replay" in replay.text.lower()

def test_http_confirmation_hash_mismatch_is_rejected_and_audited(owner_api,monkeypatch):
    client,owner,_,_,_=owner_api
    monkeypatch.setattr(patch_owner_api,"ReadOnlyPatchProposalEngine",FakeEngine)
    data=create(client,owner).json()
    wrong=confirmation(data); wrong["base_sha256"]="0"*64
    response=client.post("/operator/patch-proposals/"+data["proposal_id"]+"/confirm",headers=owner,json=wrong)
    assert response.status_code==409
    read=client.get("/operator/patch-proposals/"+data["proposal_id"],headers=owner)
    assert read.json()["status"]=="PROPOSED" and read.json()["audit"][-1]["event_type"]=="CONFIRM_REJECTED"

def test_http_proposal_failure_is_reported_without_fake_success(owner_api,monkeypatch):
    client,owner,_,_,_=owner_api
    class UnavailableEngine:
        def __init__(self,*args,**kwargs): pass
        def propose(self,**kwargs):
            return type("Unavailable",(),{"status":"unavailable","reason":"ollama_loopback_not_explicitly_configured","diff":None,"proposal_sha256":None,"base_sha256":None})()
    monkeypatch.setattr(patch_owner_api,"ReadOnlyPatchProposalEngine",UnavailableEngine)
    response=create(client,owner)
    assert response.status_code==503 and response.json()["detail"]["status"]=="unavailable"
    assert response.json()["detail"]["saved"] is False

def test_http_host_allowlist_mismatch_is_rejected(owner_api,monkeypatch):
    client,owner,_,_,_=owner_api
    monkeypatch.setattr(patch_owner_api,"ReadOnlyPatchProposalEngine",FakeEngine)
    response=client.post("/operator/patch-proposals",headers=owner,json={"project_id":"project-a","repository_id":"other-repo","objective":"Do not broaden scope","allowed_paths":["src/module.py"]})
    assert response.status_code==409


def test_http_duplicate_proposal_request_is_rejected(owner_api,monkeypatch):
    client,owner,_,_,_=owner_api
    monkeypatch.setattr(patch_owner_api,"ReadOnlyPatchProposalEngine",FakeEngine)
    first=create(client,owner)
    assert first.status_code==201
    duplicate=create(client,owner)
    assert duplicate.status_code==409


def test_context_hash_matches_isolated_applier_binding(owner_api,monkeypatch):
    from core.execution_fabric.transactional_isolated_patch_applier import TransactionalIsolatedPatchApplier
    client,owner,_,_,_=owner_api
    monkeypatch.setattr(patch_owner_api,"ReadOnlyPatchProposalEngine",FakeEngine)
    data=create(client,owner).json()
    assert data["context_sha256"]==TransactionalIsolatedPatchApplier.context_sha256(
        project_id="project-a",repository_id="repo-a",source_sha256=FakeProposal.source_sha256)

def test_get_before_create_creates_no_database(owner_api):
    client,owner,_,_,tmp_path=owner_api
    assert client.get("/operator/patch-proposals/nope",headers=owner).status_code==404
    assert not (tmp_path/"owner-patch.sqlite3").exists()

def test_tampered_payload_is_neither_served_nor_confirmed(owner_api,monkeypatch):
    import sqlite3
    client,owner,_,_,tmp_path=owner_api
    monkeypatch.setattr(patch_owner_api,"ReadOnlyPatchProposalEngine",FakeEngine)
    data=create(client,owner).json()
    db=sqlite3.connect(tmp_path/"owner-patch.sqlite3")
    payload=json.loads(db.execute("SELECT payload_json FROM dgm_owner_patch_proposals").fetchone()[0])
    payload["diff"]="tampered"
    db.execute("UPDATE dgm_owner_patch_proposals SET payload_json=?",(json.dumps(payload),)); db.commit(); db.close()
    assert client.get("/operator/patch-proposals/"+data["proposal_id"],headers=owner).status_code==503
    assert client.post("/operator/patch-proposals/"+data["proposal_id"]+"/confirm",headers=owner,json=confirmation(data)).status_code==409
