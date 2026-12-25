from __future__ import annotations
import hashlib, json
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from core.api import patch_owner_api
from core.api.auth_middleware import LocalSessionAuthMiddleware
from core.api.local_auth_api import extension_session_manager, session_manager
from core.execution_fabric.transactional_isolated_patch_applier import PatchApplyResult
from core.execution_fabric.isolated_copy_test_runner import IsolatedTestRunResult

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


class ExecutionProposal(FakeProposal):
    source_sha256 = {
        "src/module.py": hashlib.sha256(b"VALUE = 1\n").hexdigest(),
        "tests/test_module.py": hashlib.sha256(b"def test_ok():\n    assert True\n").hexdigest(),
    }
    base_sha256 = hashlib.sha256(json.dumps(source_sha256, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

class ExecutionEngine:
    def __init__(self, *args, **kwargs): pass
    def propose(self, **kwargs):
        assert set(kwargs["allowed_paths"]) == {"src/module.py", "tests/test_module.py"}
        return ExecutionProposal()

def _prepare_execution(client, owner, monkeypatch):
    monkeypatch.setattr(patch_owner_api, "ReadOnlyPatchProposalEngine", ExecutionEngine)
    created = client.post("/operator/patch-proposals", headers=owner, json={
        "project_id": "project-a", "repository_id": "repo-a",
        "objective": "Correct the module", "allowed_paths": ["src/module.py", "tests/test_module.py"],
    })
    assert created.status_code == 201, created.text
    data = created.json()
    confirmed = client.post("/operator/patch-proposals/" + data["proposal_id"] + "/confirm", headers=owner, json=confirmation(data))
    assert confirmed.status_code == 201, confirmed.text
    return data, confirmed.json()


def _execution_allowlist(monkeypatch, tmp_path):
    project = {
        "repository_id": "repo-a",
        "repo_root": str(tmp_path / "repo"),
        "files": ["src/module.py", "tests/test_module.py"],
        "destination_root": str(tmp_path / "isolated-copies"),
        "evidence_root": str(tmp_path / "patch-evidence"),
        "test_files": ["tests/test_module.py"],
        "test_timeout_seconds": 30,
    }
    (tmp_path / "isolated-copies").mkdir(exist_ok=True)
    (tmp_path / "patch-evidence").mkdir(exist_ok=True)
    (tmp_path / "repo" / "tests").mkdir(exist_ok=True)
    (tmp_path / "repo" / "tests" / "test_module.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    monkeypatch.setenv("DGM_PATCH_PROJECT_ALLOWLIST", json.dumps({"project-a": project}))


def test_http_apply_and_test_pass_flow_is_durable_and_original_untouched(owner_api, monkeypatch):
    from types import SimpleNamespace
    client, owner, _, _, tmp_path = owner_api
    _execution_allowlist(monkeypatch, tmp_path)
    data, confirmed = _prepare_execution(client, owner, monkeypatch)

    class FakeApplier:
        def apply(self, **kwargs):
            assert kwargs["approval_id"] == confirmed["approval_id"]
            assert kwargs["source_root"] == str(tmp_path / "repo")
            assert kwargs["destination"] == tmp_path / "isolated-copies" / data["proposal_id"]
            return PatchApplyResult(
                status="applied_to_isolated_copy", approval_id=confirmed["approval_id"],
                approval_consumed=True, destination=str(kwargs["destination"]),
                evidence_directory=str(kwargs["evidence_directory"]), changed_files=("src/module.py",),
                before_sha256=ExecutionProposal.source_sha256,
                after_sha256={"src/module.py": "a" * 64, "tests/test_module.py": "c" * 64},
                error_code=None, rollback_verified=None,
            )
    class FakeRunner:
        def __init__(self, **kwargs): pass
        def run(self, *args, **kwargs):
            return IsolatedTestRunResult(
                status="passed", proposal_sha256=data["proposal_sha256"], copy_sha256="b" * 64,
                post_run_copy_sha256="b" * 64, test_paths=("tests/test_module.py",),
                exit_code=0, stdout="1 passed", stderr="", output_truncated=False,
                duration_ms=25, network_isolation="test-only", result_file="evidence/test-run-result.json",
                error_code=None,
            )
    monkeypatch.setattr(patch_owner_api, "TransactionalIsolatedPatchApplier", FakeApplier)
    monkeypatch.setattr(patch_owner_api, "IsolatedCopyTestRunner", FakeRunner)
    apply = client.post("/operator/patch-proposals/" + data["proposal_id"] + "/apply", headers=owner)
    assert apply.status_code == 200, apply.text
    assert apply.json()["status"] == "APPLIED"
    tests = client.post("/operator/patch-proposals/" + data["proposal_id"] + "/tests", headers=owner, json={"test_paths": ["tests/test_module.py"]})
    assert tests.status_code == 200, tests.text
    assert tests.json()["status"] == "TEST_PASSED"
    state = client.get("/operator/patch-proposals/" + data["proposal_id"] + "/execution", headers=owner)
    assert state.status_code == 200 and state.json()["status"] == "TEST_PASSED"
    assert (tmp_path / "repo" / "src" / "module.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_http_apply_failure_records_rollback_without_success(owner_api, monkeypatch):
    from types import SimpleNamespace
    client, owner, _, _, tmp_path = owner_api
    _execution_allowlist(monkeypatch, tmp_path)
    data, _ = _prepare_execution(client, owner, monkeypatch)
    class FailedApplier:
        def apply(self, **kwargs):
            return PatchApplyResult(
                status="approval_consumed_apply_failed", approval_id=kwargs["approval_id"],
                approval_consumed=True, destination=str(kwargs["destination"]),
                evidence_directory=str(kwargs["evidence_directory"]), changed_files=("src/module.py",),
                before_sha256={}, after_sha256={}, error_code="injected_failure", rollback_verified=True,
            )
    monkeypatch.setattr(patch_owner_api, "TransactionalIsolatedPatchApplier", FailedApplier)
    response = client.post("/operator/patch-proposals/" + data["proposal_id"] + "/apply", headers=owner)
    assert response.status_code == 503
    state = client.get("/operator/patch-proposals/" + data["proposal_id"] + "/execution", headers=owner).json()
    assert state["status"] == "ROLLED_BACK"
    assert state["apply_result"]["rollback_verified"] is True


def test_http_apply_expired_confirmation_requires_new_owner_confirmation(owner_api, monkeypatch):
    import sqlite3
    client, owner, _, _, tmp_path = owner_api
    _execution_allowlist(monkeypatch, tmp_path)
    data, confirmed = _prepare_execution(client, owner, monkeypatch)
    db = sqlite3.connect(tmp_path / "owner-patch.sqlite3")
    db.execute("UPDATE patch_approvals SET expires_at_utc='2000-01-01T00:00:00.000000Z' WHERE approval_id=?", (confirmed["approval_id"],))
    db.commit()
    db.close()
    apply = client.post("/operator/patch-proposals/" + data["proposal_id"] + "/apply", headers=owner)
    assert apply.status_code == 409 and "expired" in apply.text.lower()
    state = client.get("/operator/patch-proposals/" + data["proposal_id"], headers=owner).json()
    assert state["status"] == "PROPOSED" and state["approval_id"] is None
    assert state["audit"][-1]["event_type"] == "APPROVAL_EXPIRED_RECONFIRM_REQUIRED"
    renewed = client.post("/operator/patch-proposals/" + data["proposal_id"] + "/confirm", headers=owner, json=confirmation(data))
    assert renewed.status_code == 201 and renewed.json()["approval_id"] != confirmed["approval_id"]


def test_http_apply_replay_is_rejected_after_single_winner(owner_api, monkeypatch):
    from types import SimpleNamespace
    from concurrent.futures import ThreadPoolExecutor
    import threading
    client, owner, _, _, tmp_path = owner_api
    _execution_allowlist(monkeypatch, tmp_path)
    data, _ = _prepare_execution(client, owner, monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    class FakeApplier:
        def apply(self, **kwargs):
            entered.set()
            assert release.wait(3)
            return PatchApplyResult(
                status="applied_to_isolated_copy", approval_id=kwargs["approval_id"],
                approval_consumed=True, destination=str(kwargs["destination"]),
                evidence_directory=str(kwargs["evidence_directory"]), changed_files=("src/module.py",),
                before_sha256={}, after_sha256={"src/module.py": "a" * 64, "tests/test_module.py": "c" * 64},
                error_code=None, rollback_verified=None,
            )
    monkeypatch.setattr(patch_owner_api, "TransactionalIsolatedPatchApplier", FakeApplier)
    path = "/operator/patch-proposals/" + data["proposal_id"] + "/apply"
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.post, path, headers=owner)
        assert entered.wait(3)
        second = pool.submit(client.post, path, headers=owner)
        second_response = second.result(timeout=3)
        release.set()
        first_response = first.result(timeout=3)
    assert sorted([first_response.status_code, second_response.status_code]) == [200, 409]


def test_http_test_failure_and_test_replay_are_durable(owner_api, monkeypatch):
    from types import SimpleNamespace
    client, owner, _, _, tmp_path = owner_api
    _execution_allowlist(monkeypatch, tmp_path)
    data, _ = _prepare_execution(client, owner, monkeypatch)
    class FakeApplier:
        def apply(self, **kwargs):
            return PatchApplyResult(
                status="applied_to_isolated_copy", approval_id=kwargs["approval_id"],
                approval_consumed=True, destination=str(kwargs["destination"]),
                evidence_directory=str(kwargs["evidence_directory"]), changed_files=("src/module.py",),
                before_sha256={}, after_sha256={"src/module.py": "a" * 64, "tests/test_module.py": "c" * 64},
                error_code=None, rollback_verified=None,
            )
    class FailedRunner:
        def __init__(self, **kwargs): pass
        def run(self, *args, **kwargs):
            return IsolatedTestRunResult(
                status="failed", proposal_sha256=data["proposal_sha256"], copy_sha256="b" * 64,
                post_run_copy_sha256="b" * 64, test_paths=("tests/test_module.py",),
                exit_code=1, stdout="1 failed", stderr="", output_truncated=False,
                duration_ms=25, network_isolation="verified", result_file="evidence/test-run-result.json",
                error_code=None,
            )
    monkeypatch.setattr(patch_owner_api, "TransactionalIsolatedPatchApplier", FakeApplier)
    monkeypatch.setattr(patch_owner_api, "IsolatedCopyTestRunner", FailedRunner)
    assert client.post("/operator/patch-proposals/" + data["proposal_id"] + "/apply", headers=owner).status_code == 200
    path = "/operator/patch-proposals/" + data["proposal_id"] + "/tests"
    first = client.post(path, headers=owner, json={"test_paths": ["tests/test_module.py"]})
    assert first.status_code == 200 and first.json()["status"] == "TEST_FAILED"
    replay = client.post(path, headers=owner, json={"test_paths": ["tests/test_module.py"]})
    assert replay.status_code == 409


def test_http_apply_retry_after_rejection_before_consumption(owner_api, monkeypatch):
    from types import SimpleNamespace
    client, owner, _, _, tmp_path = owner_api
    _execution_allowlist(monkeypatch, tmp_path)
    data, confirmed = _prepare_execution(client, owner, monkeypatch)
    attempts = {"count": 0}
    class FlakyApplier:
        def apply(self, **kwargs):
            attempts["count"] += 1
            if attempts["count"] == 1:
                return PatchApplyResult(
                    status="rejected_before_consumption", approval_id=confirmed["approval_id"],
                    approval_consumed=False, destination=str(kwargs["destination"]),
                    evidence_directory=str(kwargs["evidence_directory"]), changed_files=(),
                    before_sha256={}, after_sha256={}, error_code="source_base_sha256_mismatch",
                    rollback_verified=None,
                )
            return PatchApplyResult(
                status="applied_to_isolated_copy", approval_id=confirmed["approval_id"],
                approval_consumed=True, destination=str(kwargs["destination"]),
                evidence_directory=str(kwargs["evidence_directory"]), changed_files=("src/module.py",),
                before_sha256={}, after_sha256={"src/module.py": "a" * 64, "tests/test_module.py": "c" * 64},
                error_code=None, rollback_verified=None,
            )
    monkeypatch.setattr(patch_owner_api, "TransactionalIsolatedPatchApplier", FlakyApplier)
    path = "/operator/patch-proposals/" + data["proposal_id"] + "/apply"
    first = client.post(path, headers=owner)
    assert first.status_code == 409 and first.json()["detail"]["status"] == "REJECTED"
    second = client.post(path, headers=owner)
    assert second.status_code == 200 and second.json()["status"] == "APPLIED"
    assert client.post(path, headers=owner).status_code == 409
