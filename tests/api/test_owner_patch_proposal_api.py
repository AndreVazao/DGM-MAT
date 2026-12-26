from __future__ import annotations
from pathlib import Path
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
    monkeypatch.setattr(patch_owner_api, "_read_execution_json", lambda path: {"status": "APPLIED"})
    monkeypatch.setattr(patch_owner_api, "_verify_applied_manifest", lambda row, project, execution, manifest: {"after_sha256": json.loads(execution["apply_result_json"])["after_sha256"]})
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
    monkeypatch.setattr(patch_owner_api, "_read_execution_json", lambda path: {"status": "APPLIED"})
    monkeypatch.setattr(patch_owner_api, "_verify_applied_manifest", lambda row, project, execution, manifest: {"after_sha256": json.loads(execution["apply_result_json"])["after_sha256"]})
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



def _seed_recovery_execution(client, owner, monkeypatch, tmp_path, status):
    import sqlite3
    _execution_allowlist(monkeypatch, tmp_path)
    data, confirmed = _prepare_execution(client, owner, monkeypatch)
    destination = tmp_path / "isolated-copies" / data["proposal_id"]
    evidence = tmp_path / "patch-evidence" / data["proposal_id"]
    destination.mkdir()
    evidence.mkdir()
    (evidence / "backup" / "src").mkdir(parents=True)
    (evidence / "backup" / "tests").mkdir(parents=True)
    source = tmp_path / "repo"
    before = {
        "src/module.py": hashlib.sha256((source / "src/module.py").read_bytes()).hexdigest(),
        "tests/test_module.py": hashlib.sha256((source / "tests/test_module.py").read_bytes()).hexdigest(),
    }
    final_bytes = {
        "src/module.py": b"VALUE = 2\n",
        "tests/test_module.py": (source / "tests/test_module.py").read_bytes(),
    }
    final = {path: hashlib.sha256(raw).hexdigest() for path, raw in final_bytes.items()}
    for relative in before:
        (evidence / "backup" / relative).write_bytes((source / relative).read_bytes())
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(final_bytes[relative])
    files = {
        relative: {
            "backup": "backup/" + relative, "before_sha256": before[relative],
            "after_sha256": final[relative], "mode": 0o600,
            "backup_complete": True, "applied": relative == "src/module.py",
        } for relative in before
    }
    manifest = {
        "schema_version": 1, "status": "APPLIED" if status != "APPLYING" else "APPLYING",
        "approval_id": confirmed["approval_id"], "approval_consumed": True,
        "proposal_sha256": data["proposal_sha256"], "base_sha256": data["base_sha256"],
        "context_sha256": data["context_sha256"], "project_id": "project-a",
        "repository_id": "repo-a", "source_root": str(source),
        "destination": str(destination),
        "destination_identity": {"device": destination.stat().st_dev, "inode": destination.stat().st_ino},
        "files": files, "rollback": {"attempted": False, "verified": None},
        "final_sha256": final, "changed_files": ["src/module.py"],
    }
    (evidence / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    apply_result = {
        "status": "applied_to_isolated_copy", "approval_id": confirmed["approval_id"],
        "approval_consumed": True, "destination": str(destination),
        "evidence_directory": str(evidence), "changed_files": ["src/module.py"],
        "before_sha256": before, "after_sha256": final,
        "error_code": None, "rollback_verified": None,
    }
    db = sqlite3.connect(tmp_path / "owner-patch.sqlite3")
    db.execute(
        "INSERT INTO dgm_owner_patch_executions(proposal_id,status,destination,evidence_directory,apply_result_json,test_result_json) VALUES(?,?,?,?,?,NULL)",
        (data["proposal_id"], status, str(destination), str(evidence),
         json.dumps(apply_result) if status in {"TESTING", "TEST_UNAVAILABLE"} else None),
    )
    db.execute("UPDATE patch_approvals SET status='CONSUMED',consumed_at_utc='2026-12-25T00:00:00.000000Z' WHERE approval_id=?", (confirmed["approval_id"],))
    db.commit()
    db.close()
    copy_sha = hashlib.sha256(json.dumps(dict(sorted(final.items())), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return data, confirmed, destination, evidence, manifest, apply_result, copy_sha


def _fake_copy_loader(copy_sha):
    def load(self, evidence_directory, test_paths, expected_proposal_sha256,
             expected_file_sha256, expected_source_root, expected_destination):
        return (
            Path(evidence_directory), Path(expected_destination), Path(expected_source_root),
            expected_proposal_sha256, dict(expected_file_sha256), tuple(test_paths), copy_sha,
        )
    return load


def test_http_recover_interrupted_applying_from_journal_rolls_back(owner_api, monkeypatch):
    client, owner, _, _, tmp_path = owner_api
    data, confirmed, destination, evidence, manifest, _, _ = _seed_recovery_execution(
        client, owner, monkeypatch, tmp_path, "APPLYING",
    )
    from core.execution_fabric.transactional_isolated_patch_applier import PatchApplyResult
    monkeypatch.setattr(
        patch_owner_api.TransactionalIsolatedPatchApplier, "recover_interrupted",
        staticmethod(lambda path: PatchApplyResult(
            "recovered_rollback", confirmed["approval_id"], True, str(destination), str(evidence),
            ("src/module.py",), ExecutionProposal.source_sha256, {}, None, True,
        )),
    )
    response = client.post(f"/operator/patch-proposals/{data['proposal_id']}/recover", headers=owner)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ROLLED_BACK"
    state = client.get(f"/operator/patch-proposals/{data['proposal_id']}/execution", headers=owner).json()
    assert state["status"] == "ROLLED_BACK"
    assert state["apply_result"]["rollback_verified"] is True
    assert client.post(f"/operator/patch-proposals/{data['proposal_id']}/recover", headers=owner).status_code == 409


def test_http_recover_interrupted_applying_without_journal_is_terminal_honest(owner_api, monkeypatch):
    import sqlite3
    client, owner, _, _, tmp_path = owner_api
    _execution_allowlist(monkeypatch, tmp_path)
    data, confirmed = _prepare_execution(client, owner, monkeypatch)
    destination = tmp_path / "isolated-copies" / data["proposal_id"]
    evidence = tmp_path / "patch-evidence" / data["proposal_id"]
    destination.mkdir()
    evidence.mkdir()
    db = sqlite3.connect(tmp_path / "owner-patch.sqlite3")
    db.execute(
        "INSERT INTO dgm_owner_patch_executions(proposal_id,status,destination,evidence_directory) VALUES(?,?,?,?)",
        (data["proposal_id"], "APPLYING", str(destination), str(evidence)),
    )
    db.commit()
    db.close()
    response = client.post(f"/operator/patch-proposals/{data['proposal_id']}/recover", headers=owner)
    assert response.status_code == 200
    assert response.json()["status"] == "APPLY_RECOVERY_REQUIRED"
    assert response.json()["apply_result"]["success"] is False
    assert response.json()["apply_result"]["approval_consumed"] is False


def test_http_recover_testing_with_persisted_runner_result(owner_api, monkeypatch):
    client, owner, _, _, tmp_path = owner_api
    data, _, _, evidence, manifest, _, copy_sha = _seed_recovery_execution(
        client, owner, monkeypatch, tmp_path, "TESTING",
    )
    monkeypatch.setattr(patch_owner_api.IsolatedCopyTestRunner, "_load_copy", _fake_copy_loader(copy_sha))
    result_path = evidence / "test-run-result.json"
    runner_result = {
        "status": "passed", "proposal_sha256": data["proposal_sha256"],
        "copy_sha256": copy_sha, "post_run_copy_sha256": copy_sha,
        "test_paths": ["tests/test_module.py"], "exit_code": 0,
        "stdout": "1 passed", "stderr": "", "output_truncated": False,
        "duration_ms": 10, "network_isolation": "linux_bwrap_net_pid_mount_namespaces_verified",
        "result_file": str(result_path), "error_code": None,
    }
    result_path.write_text(json.dumps(runner_result), encoding="utf-8")
    response = client.post(f"/operator/patch-proposals/{data['proposal_id']}/recover", headers=owner)
    assert response.status_code == 200, response.text
    # A persisted result cannot be authenticated (exit/stdout are forgeable
    # from evidence alone): recovery reopens the verified copy for a real
    # rerun instead of adopting passed/failed.
    assert response.json()["status"] == "APPLIED"
    assert response.json()["retry_ready"] is True
    assert response.json()["recovered_result_status"] == "passed"
    assert response.json()["recovered_result_adopted"] is False
    state = client.get(f"/operator/patch-proposals/{data['proposal_id']}/execution", headers=owner).json()
    assert state["status"] == "APPLIED"


def test_http_recover_testing_without_result_reopens_same_verified_copy(owner_api, monkeypatch):
    client, owner, _, _, tmp_path = owner_api
    data, _, _, _, _, _, copy_sha = _seed_recovery_execution(
        client, owner, monkeypatch, tmp_path, "TESTING",
    )
    monkeypatch.setattr(patch_owner_api.IsolatedCopyTestRunner, "_load_copy", _fake_copy_loader(copy_sha))
    response = client.post(f"/operator/patch-proposals/{data['proposal_id']}/recover", headers=owner)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "APPLIED"
    assert response.json()["reapplied"] is False


def test_http_test_unavailable_can_retry_same_copy_without_reapplying(owner_api, monkeypatch):
    import sqlite3
    from core.execution_fabric.isolated_copy_test_runner import IsolatedTestRunResult
    client, owner, _, _, tmp_path = owner_api
    data, _, _, evidence, _, _, copy_sha = _seed_recovery_execution(
        client, owner, monkeypatch, tmp_path, "TEST_UNAVAILABLE",
    )
    monkeypatch.setattr(patch_owner_api.IsolatedCopyTestRunner, "_load_copy", _fake_copy_loader(copy_sha))
    monkeypatch.setattr(patch_owner_api, "_verify_applied_manifest", lambda row, project, execution, manifest: {"after_sha256": json.loads(execution["apply_result_json"])["after_sha256"]})
    old_result = {
        "status": "network_isolation_unavailable", "proposal_sha256": data["proposal_sha256"],
        "copy_sha256": copy_sha, "post_run_copy_sha256": None,
        "test_paths": ["tests/test_module.py"], "result_file": str(evidence / "test-run-result.json"),
        "network_isolation": "not_proven", "error_code": "network_isolation_unavailable",
    }
    (evidence / "test-run-result.json").write_text(json.dumps(old_result), encoding="utf-8")
    db = sqlite3.connect(tmp_path / "owner-patch.sqlite3")
    db.execute("UPDATE dgm_owner_patch_executions SET test_result_json=? WHERE proposal_id=?",
               (json.dumps(old_result), data["proposal_id"]))
    db.commit()
    db.close()
    ready = client.post(f"/operator/patch-proposals/{data['proposal_id']}/recover", headers=owner)
    assert ready.status_code == 200 and ready.json()["retry_ready"] is True
    class AvailableRunner:
        def __init__(self, **kwargs): pass
        def _load_copy(self, *args, **kwargs):
            return _fake_copy_loader(copy_sha)(self, *args, **kwargs)
        def run(self, evidence_directory, test_paths, **kwargs):
            assert kwargs["result_filename"] == "test-run-result-retry-1.json"
            return IsolatedTestRunResult(
                "passed", data["proposal_sha256"], copy_sha, copy_sha,
                tuple(test_paths), 0, "1 passed", "", False, 12,
                "linux_bwrap_net_pid_mount_namespaces_verified",
                str(Path(evidence_directory) / kwargs["result_filename"]), None,
            )
    monkeypatch.setattr(patch_owner_api, "IsolatedCopyTestRunner", AvailableRunner)
    retried = client.post(
        f"/operator/patch-proposals/{data['proposal_id']}/tests",
        headers=owner, json={"test_paths": ["tests/test_module.py"]},
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "TEST_PASSED"
    state = client.get(f"/operator/patch-proposals/{data['proposal_id']}/execution", headers=owner).json()
    assert state["status"] == "TEST_PASSED"
    assert state["apply_result"]["status"] == "applied_to_isolated_copy"


def test_http_recover_recovery_required_state_from_interrupted_apply(owner_api, monkeypatch):
    import sqlite3
    client, owner, _, _, tmp_path = owner_api
    data, confirmed, destination, evidence, manifest, _, _ = _seed_recovery_execution(
        client, owner, monkeypatch, tmp_path, "APPLYING",
    )
    db = sqlite3.connect(tmp_path / "owner-patch.sqlite3")
    db.execute("UPDATE dgm_owner_patch_executions SET status='RECOVERY_REQUIRED' WHERE proposal_id=?",
               (data["proposal_id"],))
    db.commit(); db.close()
    monkeypatch.setattr(
        patch_owner_api.TransactionalIsolatedPatchApplier, "recover_interrupted",
        staticmethod(lambda path: PatchApplyResult(
            "recovered_rollback", confirmed["approval_id"], True, str(destination), str(evidence),
            ("src/module.py",), ExecutionProposal.source_sha256, {}, None, True,
        )),
    )
    response = client.post(f"/operator/patch-proposals/{data['proposal_id']}/recover", headers=owner)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ROLLED_BACK"


def test_http_recover_pre_manifest_crash_before_consumption_is_retryable(owner_api, monkeypatch):
    import sqlite3
    client, owner, _, _, tmp_path = owner_api
    _execution_allowlist(monkeypatch, tmp_path)
    data, confirmed = _prepare_execution(client, owner, monkeypatch)
    destination = tmp_path / "isolated-copies" / data["proposal_id"]
    evidence = tmp_path / "patch-evidence" / data["proposal_id"]
    db = sqlite3.connect(tmp_path / "owner-patch.sqlite3")
    db.execute(
        "INSERT INTO dgm_owner_patch_executions(proposal_id,status,destination,evidence_directory) VALUES(?,?,?,?)",
        (data["proposal_id"], "APPLYING", str(destination), str(evidence)),
    )
    db.commit(); db.close()
    response = client.post(f"/operator/patch-proposals/{data['proposal_id']}/recover", headers=owner)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "REJECTED" and response.json()["retry_ready"] is True
    assert response.json()["apply_result"]["approval_consumed"] is False
    state = client.get(f"/operator/patch-proposals/{data['proposal_id']}/execution", headers=owner).json()
    assert state["status"] == "NOT_STARTED"


def test_http_recover_refuses_execution_still_running_in_process(owner_api, monkeypatch):
    client, owner, _, _, tmp_path = owner_api
    data, _, _, _, _, _, copy_sha = _seed_recovery_execution(
        client, owner, monkeypatch, tmp_path, "TESTING",
    )
    monkeypatch.setattr(patch_owner_api.IsolatedCopyTestRunner, "_load_copy", _fake_copy_loader(copy_sha))
    patch_owner_api._mark_active(data["proposal_id"])
    try:
        response = client.post(f"/operator/patch-proposals/{data['proposal_id']}/recover", headers=owner)
    finally:
        patch_owner_api._unmark_active(data["proposal_id"])
    assert response.status_code == 409
    state = client.get(f"/operator/patch-proposals/{data['proposal_id']}/execution", headers=owner).json()
    assert state["status"] == "TESTING"


def test_http_owner_can_list_only_own_recent_proposals(owner_api, monkeypatch):
    client, owner, reader, _, _ = owner_api
    monkeypatch.setattr(patch_owner_api, "ReadOnlyPatchProposalEngine", FakeEngine)
    created = create(client, owner).json()
    response = client.get("/operator/patch-proposals?limit=20", headers=owner)
    assert response.status_code == 200
    assert response.json()["count"] == 1
    assert response.json()["proposals"][0]["proposal_id"] == created["proposal_id"]
    assert client.get("/operator/patch-proposals", headers=reader).status_code == 403
    other_token, _ = session_manager.create_session(subject="other-operator", scopes={"local-client", "operator"})
    other = {"Authorization": "Bearer " + other_token}
    assert client.get("/operator/patch-proposals", headers=other).json()["count"] == 0


def test_http_owner_rejection_is_durable_and_prevents_confirmation(owner_api, monkeypatch):
    client, owner, _, _, tmp_path = owner_api
    monkeypatch.setattr(patch_owner_api, "ReadOnlyPatchProposalEngine", FakeEngine)
    data = create(client, owner).json()
    original = (tmp_path / "repo" / "src" / "module.py").read_text(encoding="utf-8")
    rejected = client.post(f"/operator/patch-proposals/{data['proposal_id']}/reject", headers=owner)
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "REJECTED"
    detail = client.get(f"/operator/patch-proposals/{data['proposal_id']}", headers=owner).json()
    assert detail["status"] == "REJECTED"
    assert detail["audit"][-1]["event_type"] == "OWNER_REJECTED"
    confirmation_response = client.post(
        f"/operator/patch-proposals/{data['proposal_id']}/confirm",
        headers=owner,
        json=confirmation(data),
    )
    assert confirmation_response.status_code == 409
    assert (tmp_path / "repo" / "src" / "module.py").read_text(encoding="utf-8") == original
    assert client.post(f"/operator/patch-proposals/{data['proposal_id']}/reject", headers=owner).status_code == 409

def _set_lease(tmp_path, proposal_id, owner_id, expiry):
    import sqlite3
    with sqlite3.connect(tmp_path / "owner-patch.sqlite3") as db:
        db.execute("UPDATE dgm_owner_patch_executions SET owner_id=?,owner_pid=4242,heartbeat_at_utc='2026-01-01T00:00:00Z',lease_expires_at_utc=? WHERE proposal_id=?",
                   (owner_id, expiry, proposal_id))

def test_http_recover_refuses_live_lease_from_another_process(owner_api, monkeypatch):
    client, owner, _, _, tmp_path = owner_api
    data, _, _, _, _, _, copy_sha = _seed_recovery_execution(client, owner, monkeypatch, tmp_path, "TESTING")
    monkeypatch.setattr(patch_owner_api.IsolatedCopyTestRunner, "_load_copy", _fake_copy_loader(copy_sha))
    _set_lease(tmp_path, data["proposal_id"], "other-process-instance", "2999-01-01T00:00:00Z")
    response = client.post(f"/operator/patch-proposals/{data['proposal_id']}/recover", headers=owner)
    assert response.status_code == 409
    state = client.get(f"/operator/patch-proposals/{data['proposal_id']}/execution", headers=owner).json()
    assert state["status"] == "TESTING" and state["owner_id"] == "other-process-instance"

def test_http_recover_expired_lease_reconciles_from_evidence(owner_api, monkeypatch):
    client, owner, _, _, tmp_path = owner_api
    data, _, _, _, _, _, copy_sha = _seed_recovery_execution(client, owner, monkeypatch, tmp_path, "TESTING")
    monkeypatch.setattr(patch_owner_api.IsolatedCopyTestRunner, "_load_copy", _fake_copy_loader(copy_sha))
    _set_lease(tmp_path, data["proposal_id"], "dead-process-instance", "2000-01-01T00:00:00Z")
    response = client.post(f"/operator/patch-proposals/{data['proposal_id']}/recover", headers=owner)
    assert response.status_code == 200, response.text
    assert response.json()["retry_ready"] is True
    state = client.get(f"/operator/patch-proposals/{data['proposal_id']}/execution", headers=owner).json()
    assert state["owner_id"] is None  # lease released after recovery

def test_http_tests_refuse_live_lease_from_another_process(owner_api, monkeypatch):
    client, owner, _, _, tmp_path = owner_api
    data, _, _, _, _, _, copy_sha = _seed_recovery_execution(client, owner, monkeypatch, tmp_path, "TEST_UNAVAILABLE")
    monkeypatch.setattr(patch_owner_api.IsolatedCopyTestRunner, "_load_copy", _fake_copy_loader(copy_sha))
    _set_lease(tmp_path, data["proposal_id"], "other-process-instance", "2999-01-01T00:00:00Z")
    response = client.post(f"/operator/patch-proposals/{data['proposal_id']}/tests", headers=owner,
                           json={"test_paths": ["tests/test_module.py"]})
    assert response.status_code == 409

def test_http_list_before_any_proposal_is_empty_and_creates_no_database(owner_api):
    client, owner, _, _, tmp_path = owner_api
    response = client.get("/operator/patch-proposals", headers=owner)
    assert response.status_code == 200 and response.json() == {"proposals": [], "count": 0}
    assert not (tmp_path / "owner-patch.sqlite3").exists()

def test_http_review_page_sees_and_confirms_proposal_from_another_local_client(owner_api, monkeypatch):
    client, owner, _, _, _ = owner_api
    monkeypatch.setattr(patch_owner_api, "ReadOnlyPatchProposalEngine", FakeEngine)
    data = create(client, owner).json()
    review_token, _ = session_manager.create_session(subject="dgm-mat-operator-review", scopes={"local-client", "operator"})
    review = {"Authorization": "Bearer " + review_token}
    listed = client.get("/operator/patch-proposals", headers=review).json()
    assert listed["count"] == 1 and listed["proposals"][0]["integrity_ok"] is True
    confirmed = client.post(f"/operator/patch-proposals/{data['proposal_id']}/confirm", headers=review, json=confirmation(data))
    assert confirmed.status_code == 201, confirmed.text
    detail = client.get(f"/operator/patch-proposals/{data['proposal_id']}", headers=review).json()
    assert detail["status"] == "CONFIRMED" and detail["approval_audit"][0]["event_type"] == "CREATED"

def test_http_list_marks_tampered_proposal_without_hiding_others(owner_api, monkeypatch):
    import sqlite3
    client, owner, _, _, tmp_path = owner_api
    monkeypatch.setattr(patch_owner_api, "ReadOnlyPatchProposalEngine", FakeEngine)
    data = create(client, owner).json()
    db = sqlite3.connect(tmp_path / "owner-patch.sqlite3")
    payload = json.loads(db.execute("SELECT payload_json FROM dgm_owner_patch_proposals").fetchone()[0])
    payload["diff"] = "tampered"
    db.execute("UPDATE dgm_owner_patch_proposals SET payload_json=?", (json.dumps(payload),)); db.commit(); db.close()
    listed = client.get("/operator/patch-proposals", headers=owner)
    assert listed.status_code == 200
    item = listed.json()["proposals"][0]
    assert item["proposal_id"] == data["proposal_id"] and item["integrity_ok"] is False
    assert "integridade falhada" in item["objective"]
