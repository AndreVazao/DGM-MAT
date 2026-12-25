import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from core.execution_fabric.content_addressed_approval_store import (
    ContentAddressedApprovalStore,
    PatchApprovalStateError,
)
from core.execution_fabric.transactional_isolated_patch_applier import (
    SimulatedProcessInterruption,
    TransactionalIsolatedPatchApplier,
)

OPERATOR = {"subject": "andre.operator", "scopes": ["operator"]}
PROJECT = "DGM-MAT"
REPOSITORY = "repo-main"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def base_digest(hashes: dict[str, str]) -> str:
    payload = json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()
    return digest(payload)


def proposal_for(root: Path, *, bad_hunk: bool = False) -> dict:
    originals = {
        "src/a.txt": b"alpha=1\nkeep-a\n",
        "src/b.txt": b"beta=1\nkeep-b\n",
    }
    hashes = {}
    for relative, raw in originals.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        hashes[relative] = digest(raw)

    old_a = "not-alpha=1" if bad_hunk else "alpha=1"
    diff = (
        "diff --git a/src/a.txt b/src/a.txt\n"
        "index 1111111..2222222 100644\n"
        "--- a/src/a.txt\n"
        "+++ b/src/a.txt\n"
        "@@ -1 +1 @@\n"
        f"-{old_a}\n"
        "+alpha=2\n"
        "diff --git a/src/b.txt b/src/b.txt\n"
        "index 3333333..4444444 100644\n"
        "--- a/src/b.txt\n"
        "+++ b/src/b.txt\n"
        "@@ -1 +1 @@\n"
        "-beta=1\n"
        "+beta=2\n"
    )
    return {
        "status": "proposed",
        "reason": None,
        "project_id": PROJECT,
        "repository_id": REPOSITORY,
        "objective": "Update two bounded values.",
        "diff": diff,
        "rationale": "Deterministic test proposal.",
        "risks": [],
        "tests": [],
        "base_sha256": base_digest(hashes),
        "source_sha256": hashes,
        "provenance": {"provider": "test-double"},
        "proposal_sha256": digest(diff.encode()),
        "read_only": True,
        "applied": False,
    }


def setup(tmp_path: Path, *, bad_hunk: bool = False):
    source = tmp_path / "original"
    source.mkdir()
    proposal = proposal_for(source, bad_hunk=bad_hunk)
    db = tmp_path / "approval.sqlite3"
    store = ContentAddressedApprovalStore(db)
    context = TransactionalIsolatedPatchApplier.context_sha256(
        project_id=PROJECT,
        repository_id=REPOSITORY,
        source_sha256=proposal["source_sha256"],
    )
    approval = store.create(
        principal=OPERATOR,
        proposal_sha256=proposal["proposal_sha256"],
        base_sha256=proposal["base_sha256"],
        context_sha256=context,
        project_id=PROJECT,
        repository_identity=REPOSITORY,
        expires_in_seconds=300,
    )
    allowlist = {
        PROJECT: {
            "repository_id": REPOSITORY,
            "repo_root": str(source),
            "files": ["src/a.txt", "src/b.txt"],
        }
    }
    return source, proposal, store, approval, allowlist


def apply(tmp_path, source, proposal, store, approval, allowlist, **kwargs):
    engine = TransactionalIsolatedPatchApplier()
    return engine.apply(
        approval_store=store,
        approval_id=approval.approval_id,
        principal=OPERATOR,
        proposal=proposal,
        project_id=PROJECT,
        repository_id=REPOSITORY,
        source_root=source,
        allowed_paths=["src/a.txt", "src/b.txt"],
        project_allowlist=allowlist,
        destination=tmp_path / "isolated-copy",
        evidence_directory=tmp_path / "evidence",
        **kwargs,
    )


def test_multifile_apply_creates_allowlisted_copy_and_preserves_original(tmp_path):
    source, proposal, store, approval, allowlist = setup(tmp_path)
    (source / ".env").write_text("API_KEY=not-for-copy-123456", encoding="utf-8")
    (source / "binary.bin").write_bytes(b"\x00\x01\x02")
    (source / ".git").mkdir()
    (source / ".git" / "config").write_text("not copied", encoding="utf-8")
    originals = {
        "src/a.txt": (source / "src/a.txt").read_bytes(),
        "src/b.txt": (source / "src/b.txt").read_bytes(),
    }

    result = apply(tmp_path, source, proposal, store, approval, allowlist)

    assert result.status == "applied_to_isolated_copy"
    assert result.approval_consumed is True
    assert result.rollback_verified is None
    assert (tmp_path / "isolated-copy/src/a.txt").read_bytes() == b"alpha=2\nkeep-a\n"
    assert (tmp_path / "isolated-copy/src/b.txt").read_bytes() == b"beta=2\nkeep-b\n"
    assert {p.relative_to(tmp_path / "isolated-copy").as_posix() for p in (tmp_path / "isolated-copy").rglob("*") if p.is_file()} == {
        "src/a.txt", "src/b.txt"
    }
    assert {path: (source / path).read_bytes() for path in originals} == originals
    manifest = json.loads((tmp_path / "evidence/manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "APPLIED"
    assert all(item["backup_complete"] for item in manifest["files"].values())
    assert (tmp_path / "evidence/proposal.diff").read_text(encoding="utf-8") == proposal["diff"]


def test_hunk_that_does_not_match_real_source_is_rejected_before_consumption(tmp_path):
    source, proposal, store, approval, allowlist = setup(tmp_path, bad_hunk=True)

    result = apply(tmp_path, source, proposal, store, approval, allowlist)

    assert result.status == "rejected_before_consumption"
    assert result.approval_consumed is False
    assert not (tmp_path / "isolated-copy").exists()
    assert not (tmp_path / "evidence").exists()
    events = store.list_audit(approval.approval_id, principal=OPERATOR)
    assert [event["event_type"] for event in events] == ["CREATED"]


def test_changed_base_is_rejected_before_approval_consumption(tmp_path):
    source, proposal, store, approval, allowlist = setup(tmp_path)
    (source / "src/a.txt").write_bytes(b"alpha=changed\nkeep-a\n")

    result = apply(tmp_path, source, proposal, store, approval, allowlist)

    assert result.status == "rejected_before_consumption"
    assert result.approval_consumed is False
    assert not (tmp_path / "isolated-copy").exists()
    assert not (tmp_path / "evidence").exists()
    events = store.list_audit(approval.approval_id, principal=OPERATOR)
    assert [event["event_type"] for event in events] == ["CREATED"]


def test_mid_apply_failure_rolls_back_every_copy_file_byte_for_byte(tmp_path):
    source, proposal, store, approval, allowlist = setup(tmp_path)
    original = {
        "src/a.txt": (source / "src/a.txt").read_bytes(),
        "src/b.txt": (source / "src/b.txt").read_bytes(),
    }

    def fail_after_first_file(stage, relative):
        if stage == "after_patch_file" and relative == "src/a.txt":
            raise InterruptedError("simulated process interruption")

    result = apply(
        tmp_path, source, proposal, store, approval, allowlist,
        fault_hook=fail_after_first_file,
    )

    assert result.status == "approval_consumed_apply_failed"
    assert result.approval_consumed is True
    assert result.rollback_verified is True
    assert {path: (tmp_path / "isolated-copy" / path).read_bytes() for path in original} == original
    assert {path: (source / path).read_bytes() for path in original} == original
    manifest = json.loads((tmp_path / "evidence/manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "ROLLED_BACK"
    with pytest.raises(PatchApprovalStateError):
        store.consume(
            approval.approval_id,
            principal=OPERATOR,
            proposal_sha256=proposal["proposal_sha256"],
            base_sha256=proposal["base_sha256"],
            context_sha256=TransactionalIsolatedPatchApplier.context_sha256(
                project_id=PROJECT, repository_id=REPOSITORY,
                source_sha256=proposal["source_sha256"],
            ),
            project_id=PROJECT,
            repository_identity=REPOSITORY,
        )


def test_symlink_source_is_rejected_without_consumption(tmp_path):
    source, proposal, store, approval, allowlist = setup(tmp_path)
    target = tmp_path / "external.txt"
    target.write_text("alpha=1\nkeep-a\n", encoding="utf-8")
    link = source / "src" / "a.txt"
    link.unlink()
    link.symlink_to(target)

    result = apply(tmp_path, source, proposal, store, approval, allowlist)

    assert result.status == "rejected_before_consumption"
    assert result.approval_consumed is False
    assert not (tmp_path / "isolated-copy").exists()


def test_secret_source_is_rejected_without_consumption(tmp_path):
    source, proposal, store, approval, allowlist = setup(tmp_path)
    (source / "src/a.txt").write_text("password = 'secretvalue12345'\n", encoding="utf-8")

    result = apply(tmp_path, source, proposal, store, approval, allowlist)

    assert result.status == "rejected_before_consumption"
    assert result.approval_consumed is False


def test_existing_destination_or_evidence_is_rejected_without_consumption(tmp_path):
    source, proposal, store, approval, allowlist = setup(tmp_path)
    (tmp_path / "isolated-copy").mkdir()

    result = apply(tmp_path, source, proposal, store, approval, allowlist)

    assert result.status == "rejected_before_consumption"
    assert result.approval_consumed is False
    assert list((tmp_path / "isolated-copy").iterdir()) == []


def test_failure_during_backup_never_starts_patch_write(tmp_path):
    source, proposal, store, approval, allowlist = setup(tmp_path)

    def fail_after_backup(stage, relative):
        if stage == "after_backup_file":
            assert not (tmp_path / "isolated-copy").exists()
            raise OSError("simulated backup interruption")

    result = apply(
        tmp_path, source, proposal, store, approval, allowlist,
        fault_hook=fail_after_backup,
    )

    assert result.status == "approval_consumed_apply_failed"
    assert result.approval_consumed is True
    assert result.rollback_verified is None
    manifest = json.loads((tmp_path / "evidence/manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "FAILED_BEFORE_APPLY"
    assert not (tmp_path / "isolated-copy").exists()



def test_hard_interruption_leaves_durable_journal_for_explicit_recovery(tmp_path):
    source, proposal, store, approval, allowlist = setup(tmp_path)
    original = {
        "src/a.txt": (source / "src/a.txt").read_bytes(),
        "src/b.txt": (source / "src/b.txt").read_bytes(),
    }

    def interrupt_after_first_file(stage, relative):
        if stage == "after_patch_file" and relative == "src/a.txt":
            raise SimulatedProcessInterruption()

    interrupted = apply(
        tmp_path, source, proposal, store, approval, allowlist,
        fault_hook=interrupt_after_first_file,
    )

    assert interrupted.status == "approval_consumed_interrupted_recovery_required"
    assert interrupted.approval_consumed is True
    assert interrupted.rollback_verified is None
    manifest_before = json.loads((tmp_path / "evidence/manifest.json").read_text(encoding="utf-8"))
    assert manifest_before["status"] == "APPLYING"

    recovered = TransactionalIsolatedPatchApplier.recover_interrupted(tmp_path / "evidence")

    assert recovered.status == "recovered_rollback"
    assert recovered.rollback_verified is True
    assert {path: (tmp_path / "isolated-copy" / path).read_bytes() for path in original} == original
    assert {path: (source / path).read_bytes() for path in original} == original
    manifest_after = json.loads((tmp_path / "evidence/manifest.json").read_text(encoding="utf-8"))
    assert manifest_after["status"] == "ROLLED_BACK"



def test_context_file_not_touched_by_diff_is_still_copied_and_verified(tmp_path):
    source, proposal, store, old_approval, allowlist = setup(tmp_path)
    proposal["diff"] = proposal["diff"].split("diff --git a/src/b.txt", 1)[0]
    proposal["proposal_sha256"] = digest(proposal["diff"].encode())
    context = TransactionalIsolatedPatchApplier.context_sha256(
        project_id=PROJECT,
        repository_id=REPOSITORY,
        source_sha256=proposal["source_sha256"],
    )
    approval = store.create(
        principal=OPERATOR,
        proposal_sha256=proposal["proposal_sha256"],
        base_sha256=proposal["base_sha256"],
        context_sha256=context,
        project_id=PROJECT,
        repository_identity=REPOSITORY,
        expires_in_seconds=300,
    )

    result = apply(tmp_path, source, proposal, store, approval, allowlist)

    assert result.status == "applied_to_isolated_copy"
    assert result.changed_files == ("src/a.txt",)
    assert (tmp_path / "isolated-copy/src/a.txt").read_bytes() == b"alpha=2\nkeep-a\n"
    assert (tmp_path / "isolated-copy/src/b.txt").read_bytes() == b"beta=1\nkeep-b\n"
    assert result.after_sha256["src/b.txt"] == result.before_sha256["src/b.txt"]


def test_index_mode_disagreeing_with_source_executable_bit_is_rejected(tmp_path):
    source, proposal, store, approval, allowlist = setup(tmp_path)
    proposal["diff"] = proposal["diff"].replace(
        "index 1111111..2222222 100644", "index 1111111..2222222 100755"
    )
    proposal["proposal_sha256"] = digest(proposal["diff"].encode())
    approval = store.create(
        principal=OPERATOR,
        proposal_sha256=proposal["proposal_sha256"],
        base_sha256=proposal["base_sha256"],
        context_sha256=TransactionalIsolatedPatchApplier.context_sha256(
            project_id=PROJECT, repository_id=REPOSITORY,
            source_sha256=proposal["source_sha256"],
        ),
        project_id=PROJECT,
        repository_identity=REPOSITORY,
        expires_in_seconds=300,
    )

    result = apply(tmp_path, source, proposal, store, approval, allowlist)

    assert result.status == "rejected_before_consumption"
    assert result.approval_consumed is False
    assert not (tmp_path / "isolated-copy").exists()
    assert not (tmp_path / "evidence").exists()


@pytest.mark.parametrize(
    "stage", ["after_approval_consumed", "after_backup_file"]
)
def test_interruption_before_destination_exists_is_recoverable(tmp_path, stage):
    source, proposal, store, approval, allowlist = setup(tmp_path)

    def interrupt(current, relative):
        if current == stage:
            raise SimulatedProcessInterruption()

    interrupted = apply(
        tmp_path, source, proposal, store, approval, allowlist,
        fault_hook=interrupt,
    )
    assert interrupted.status == "approval_consumed_interrupted_recovery_required"
    assert not (tmp_path / "isolated-copy").exists()

    recovered = TransactionalIsolatedPatchApplier.recover_interrupted(
        tmp_path / "evidence"
    )

    assert recovered.rollback_verified is None
    manifest = json.loads((tmp_path / "evidence/manifest.json").read_text())
    assert manifest["status"] == "FAILED_BEFORE_APPLY"


def test_tampered_manifest_destination_does_not_write_victim(tmp_path):
    source, proposal, store, approval, allowlist = setup(tmp_path)

    def interrupt(stage, relative):
        if stage == "after_patch_file" and relative == "src/a.txt":
            raise SimulatedProcessInterruption()

    apply(tmp_path, source, proposal, store, approval, allowlist, fault_hook=interrupt)
    victim = tmp_path / "victim"
    (victim / "src").mkdir(parents=True)
    (victim / "src/a.txt").write_bytes(b"alpha=2\nkeep-a\n")
    (victim / "src/b.txt").write_bytes(b"beta=1\nkeep-b\n")
    manifest_path = tmp_path / "evidence/manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["destination"] = str(victim)
    victim_stat = victim.stat()
    manifest["destination_identity"] = {
        "device": victim_stat.st_dev, "inode": victim_stat.st_ino,
    }
    manifest_path.write_text(json.dumps(manifest))

    recovered = TransactionalIsolatedPatchApplier.recover_interrupted(
        tmp_path / "evidence"
    )

    assert recovered.rollback_verified is False
    assert (victim / "src/a.txt").read_bytes() == b"alpha=2\nkeep-a\n"
    assert (victim / "src/b.txt").read_bytes() == b"beta=1\nkeep-b\n"


def test_corrupt_manifest_fails_closed_and_rollback_can_be_retried(tmp_path):
    from core.execution_fabric.transactional_isolated_patch_applier import (
        PatchCopyError,
    )

    source, proposal, store, approval, allowlist = setup(tmp_path)
    original = {
        "src/a.txt": (source / "src/a.txt").read_bytes(),
        "src/b.txt": (source / "src/b.txt").read_bytes(),
    }

    def interrupt(stage, relative):
        if stage == "after_patch_file" and relative == "src/a.txt":
            raise SimulatedProcessInterruption()

    apply(tmp_path, source, proposal, store, approval, allowlist, fault_hook=interrupt)
    manifest_path = tmp_path / "evidence/manifest.json"
    good_manifest = manifest_path.read_text()
    manifest_path.write_text("{not json")
    with pytest.raises(PatchCopyError):
        TransactionalIsolatedPatchApplier.recover_interrupted(tmp_path / "evidence")
    manifest_path.write_text(good_manifest)

    backup = tmp_path / "evidence/backup/src/b.txt"
    good_backup = backup.read_bytes()
    backup.write_bytes(b"tampered\n")
    first = TransactionalIsolatedPatchApplier.recover_interrupted(tmp_path / "evidence")
    assert first.rollback_verified is False
    backup.write_bytes(good_backup)
    second = TransactionalIsolatedPatchApplier.recover_interrupted(tmp_path / "evidence")
    assert second.rollback_verified is True
    assert {
        path: (tmp_path / "isolated-copy" / path).read_bytes() for path in original
    } == original
