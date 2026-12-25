import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

from core.execution_fabric.worktree_runtime import WorktreeRuntime
from core.sandbox.isolated_runtime import IsolatedRuntime
from core.execution_fabric.isolated_copy_test_runner import (
    IsolatedCopyRunnerError,
    IsolatedCopyTestRunner,
    BOOTSTRAP,
    _safe_test_path,
)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_applied_copy(tmp_path: Path):
    original, copy, evidence = tmp_path / "original", tmp_path / "isolated-copy", tmp_path / "evidence"
    original.mkdir()
    copy.mkdir()
    evidence.mkdir()
    network_guard = (
        "import os, socket, time\n"
        f"ORIGINAL_ROOT = {str(original)!r}\n"
        "def test_fork_child_is_confined_to_pid_namespace():\n"
        "    if not hasattr(os, 'fork'): return\n"
        "    child = os.fork()\n"
        "    if child == 0:\n"
        "        time.sleep(60)\n"
        "        os._exit(0)\n"
        "    assert child > 0\n"
        "def test_original_checkout_is_masked():\n"
        "    assert not os.path.exists(os.path.join(ORIGINAL_ROOT, 'README.md'))\n"
        "def test_external_socket_denied():\n"
        "    try: socket.create_connection(('1.1.1.1', 53), timeout=1)\n"
        "    except OSError: return\n"
        "    raise AssertionError('external socket unexpectedly succeeded')\n"
        "def test_dns_denied():\n"
        "    try: socket.getaddrinfo('dgm-mat-network-probe.invalid', 443)\n"
        "    except OSError: return\n"
        "    raise AssertionError('DNS unexpectedly succeeded')\n"
    ).encode("utf-8")
    after_files = {
        "tests/test_sample.py": b"def test_ok():\n    assert 2 + 2 == 4\n",
        "src/module.py": b"VALUE = 42\n",
        "tests/test_network_guard.py": network_guard,
    }
    before_files = dict(after_files)
    before_files["src/module.py"] = b"VALUE = 1\n"
    hashes, records = {}, {}
    backup_root = evidence / "backup"
    backup_root.mkdir()
    for relative, after_raw in after_files.items():
        before_raw = before_files[relative]
        copy_path = copy / relative
        source_path = original / relative
        backup_path = backup_root / relative
        for path in (copy_path, source_path, backup_path):
            path.parent.mkdir(parents=True, exist_ok=True)
        copy_path.write_bytes(after_raw)
        source_path.write_bytes(before_raw)
        backup_path.write_bytes(before_raw)
        before_sha, after_sha = digest(before_raw), digest(after_raw)
        hashes[relative] = after_sha
        records[relative] = {
            "backup": "backup/" + relative,
            "before_sha256": before_sha,
            "after_sha256": after_sha,
            "mode": 0o644,
            "backup_complete": True,
            "applied": before_sha != after_sha,
        }
    (original / "README.md").write_text("original stays intact\n", encoding="utf-8")
    manifest = {
        "schema_version": 1,
        "status": "APPLIED",
        "approval_id": "approval-test",
        "approval_consumed": True,
        "proposal_sha256": "a" * 64,
        "source_root": str(original),
        "destination": str(copy),
        "destination_identity": {"device": copy.stat().st_dev, "inode": copy.stat().st_ino},
        "files": records,
        "final_sha256": hashes,
        "changed_files": ["src/module.py"],
    }
    (evidence / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return original, copy, evidence, hashes


def run(runner, evidence, hashes, paths, original, copy):
    return runner.run(
        evidence, paths, expected_proposal_sha256="a" * 64,
        expected_file_sha256=hashes, expected_source_root=original,
        expected_destination=copy,
    )


def test_legacy_git_worktree_execution_is_disabled():
    runtime = WorktreeRuntime.__new__(WorktreeRuntime)
    assert runtime.execute_in_worktree("legacy-task", ["python", "-m", "pytest", "-q", "tests"]) is None

    adapter = IsolatedRuntime(worktree_runtime=runtime)
    result = adapter.run_safe("/not-used", ["python", "-m", "pytest"], "legacy-task")
    assert result["status"] == "rejected"
    assert result["error_code"] == "network_isolation_unavailable"


def test_closed_path_catalog_rejects_escape_and_options():
    assert _safe_test_path("tests/test_sample.py") == "tests/test_sample.py"
    for value in ("../tests/test_sample.py", "tests/../../secret.py", "/tmp/test.py", "-k"):
        with pytest.raises(IsolatedCopyRunnerError):
            _safe_test_path(value)


def test_runner_refuses_copy_not_marked_applied(tmp_path):
    original, copy, evidence, hashes = make_applied_copy(tmp_path)
    path = evidence / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["status"] = "APPLYING"
    path.write_text(json.dumps(manifest))
    result = run(IsolatedCopyTestRunner(), evidence, hashes, ["tests/test_sample.py"], original, copy)
    assert result.status == "refused"
    assert result.error_code == "copy_not_successfully_applied"
    assert result.exit_code is None


def test_runner_requires_complete_durable_backup(tmp_path):
    original, copy, evidence, hashes = make_applied_copy(tmp_path)
    (evidence / "backup" / "src/module.py").unlink()
    result = run(IsolatedCopyTestRunner(), evidence, hashes, ["tests/test_sample.py"], original, copy)
    assert result.status == "refused"
    assert result.error_code == "backup_file_set_mismatch"


def test_runner_refuses_if_original_checkout_changed_after_apply(tmp_path):
    original, copy, evidence, hashes = make_applied_copy(tmp_path)
    (original / "src/module.py").write_text("VALUE = 99\n", encoding="utf-8")
    result = run(IsolatedCopyTestRunner(), evidence, hashes, ["tests/test_sample.py"], original, copy)
    assert result.status == "refused"
    assert result.error_code == "original_checkout_changed"


def test_runner_rejects_test_file_not_in_manifest(tmp_path):
    original, copy, evidence, hashes = make_applied_copy(tmp_path)
    result = run(IsolatedCopyTestRunner(), evidence, hashes, ["tests/test_missing.py"], original, copy)
    assert result.status == "refused"
    assert result.error_code == "test_path_not_in_applied_copy_manifest"


def test_runner_rejects_symlink_and_file_set_drift(tmp_path):
    original, copy, evidence, hashes = make_applied_copy(tmp_path)
    path = copy / "tests/test_sample.py"
    path.unlink()
    try:
        path.symlink_to(copy / "src/module.py")
    except OSError:
        pytest.skip("Symlink creation is not permitted on this host")
    result = run(IsolatedCopyTestRunner(), evidence, hashes, ["tests/test_sample.py"], original, copy)
    assert result.status == "refused"
    assert result.error_code == "copy_contains_symlink"


def test_runner_rejects_hardlinked_copy_files(tmp_path):
    original, copy, evidence, hashes = make_applied_copy(tmp_path)
    target = copy / "tests/test_sample.py"
    external = tmp_path / "outside-copy-hardlink.txt"
    external.write_bytes(target.read_bytes())
    target.unlink()
    try:
        os.link(external, target)
    except OSError:
        pytest.skip("Hardlink creation is not permitted on this host")
    result = run(IsolatedCopyTestRunner(), evidence, hashes, ["tests/test_sample.py"], original, copy)
    assert result.status == "refused"
    assert result.error_code == "copy_file_hardlink_denied"


def test_runner_rejects_replaced_copy_directory_identity(tmp_path):
    original, copy, evidence, hashes = make_applied_copy(tmp_path)
    path = evidence / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["destination_identity"]["inode"] += 1
    path.write_text(json.dumps(manifest))
    result = run(IsolatedCopyTestRunner(), evidence, hashes, ["tests/test_sample.py"], original, copy)
    assert result.status == "refused"
    assert result.error_code == "copy_directory_identity_mismatch"


def test_unavailable_platform_never_launches_project_tests(tmp_path, monkeypatch):
    original, copy, evidence, hashes = make_applied_copy(tmp_path)
    monkeypatch.setattr(sys, "platform", "win32")
    result = run(IsolatedCopyTestRunner(), evidence, hashes, ["tests/test_sample.py"], original, copy)
    assert result.status == "network_isolation_unavailable"
    assert result.exit_code is None
    assert result.network_isolation == "not_proven"
    persisted = json.loads((evidence / "test-run-result.json").read_text())
    assert persisted["proposal_sha256"] == "a" * 64
    assert persisted["exit_code"] is None


@pytest.mark.parametrize(("exit_code", "expected"), [(0, "passed"), (1, "failed"), (124, "timed_out")])
def test_pass_fail_timeout_result_binding_and_output_redaction(tmp_path, monkeypatch, exit_code, expected):
    original, copy, evidence, hashes = make_applied_copy(tmp_path)
    runner = IsolatedCopyTestRunner()
    monkeypatch.setattr(runner, "_trusted_bwrap", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr(runner, "_probe_network", lambda _: True)
    mountpoint = tmp_path / "runner-mountpoint"
    mountpoint.mkdir()
    monkeypatch.setattr(runner, "_create_mountpoint", lambda *_: mountpoint)

    def fake_capture(command, copy):
        assert "-m" in command and "pytest" in command
        assert "tests/test_sample.py" in command
        assert "--" in command
        assert str(copy) in command
        assert "--chdir" in command
        return exit_code, "password=secret-value-123", "test output", True, 17

    monkeypatch.setattr(runner, "_capture", fake_capture)
    result = run(runner, evidence, hashes, ["tests/test_sample.py"], original, copy)
    assert result.status == expected
    assert result.proposal_sha256 == "a" * 64
    assert result.copy_sha256
    assert result.exit_code == exit_code
    assert "[REDACTED]" in result.stdout
    assert "secret-value-123" not in result.stdout
    assert result.output_truncated is True
    assert result.result_file is not None
    persisted = json.loads(Path(result.result_file).read_text())
    assert persisted["result_file"] == result.result_file


def test_runner_requires_the_trusted_in_memory_apply_hashes(tmp_path):
    original, copy, evidence, hashes = make_applied_copy(tmp_path)
    altered = dict(hashes)
    altered["src/module.py"] = "0" * 64
    result = run(IsolatedCopyTestRunner(), evidence, altered, ["tests/test_sample.py"], original, copy)
    assert result.status == "refused"
    assert result.error_code == "manifest_not_bound_to_apply_result"


def test_linux_network_probe_fails_closed_when_namespace_not_created(tmp_path, monkeypatch):
    original, copy, evidence, hashes = make_applied_copy(tmp_path)
    runner = IsolatedCopyTestRunner()
    monkeypatch.setattr(runner, "_trusted_bwrap", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr(runner, "_probe_network", lambda _: False)
    mountpoint = tmp_path / "runner-mountpoint"
    mountpoint.mkdir()
    monkeypatch.setattr(runner, "_create_mountpoint", lambda *_: mountpoint)
    result = run(runner, evidence, hashes, ["tests/test_sample.py"], original, copy)
    assert result.status == "network_isolation_unavailable"
    assert result.exit_code is None
    assert result.network_isolation == "not_proven"
    assert not (copy / "test-run-result.json").exists()


def test_process_tree_and_resource_limits_are_part_of_the_enforced_bootstrap():
    assert "resource.RLIMIT_NPROC" in BOOTSTRAP
    assert "resource.RLIMIT_CPU" in BOOTSTRAP
    assert "resource.RLIMIT_FSIZE" in BOOTSTRAP


def test_linux_sandbox_uses_clear_environment_and_disables_external_plugins(tmp_path):
    _, copy, _, _ = make_applied_copy(tmp_path)
    runner = IsolatedCopyTestRunner()
    mountpoint = Path("/var/tmp/dgm-prefix-test")
    prefix = runner._sandbox_prefix("/usr/bin/bwrap", copy, tmp_path / "original", mountpoint, 123)
    assert "--clearenv" in prefix
    assert "PYTEST_DISABLE_PLUGIN_AUTOLOAD" in prefix
    assert "PYTEST_ADDOPTS" in prefix
    assert "OPENAI_API_KEY" not in prefix
    assert "GITHUB_TOKEN" not in prefix
    assert "HTTP_PROXY" not in prefix
    assert "--unshare-net" in prefix
    assert "--unshare-pid" in prefix
    assert "--die-with-parent" in prefix
    assert prefix.index("--tmpfs") < prefix.index("--bind")


def test_network_bootstrap_rejects_host_namespace_external_interface_and_route():
    assert 'os.stat("/proc/self/ns/net").st_ino' in BOOTSTRAP
    assert "inode == expected" in BOOTSTRAP
    assert 'socket.if_nameindex()} != {"lo"}' in BOOTSTRAP
    assert 'fields[1] == "00000000"' in BOOTSTRAP


def test_socket_and_dns_are_denied_inside_a_real_network_namespace(tmp_path):
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux network namespace required")
    original, copy, evidence, hashes = make_applied_copy(tmp_path)
    result = run(
        IsolatedCopyTestRunner(timeout_seconds=20),
        evidence, hashes, ["tests/test_network_guard.py"], original, copy,
    )
    if result.status == "network_isolation_unavailable":
        assert result.exit_code is None
        return
    assert result.status == "passed", result.stderr


def test_original_checkout_is_never_the_test_copy(tmp_path):
    original, copy, evidence, _ = make_applied_copy(tmp_path)
    assert original != copy
    assert json.loads((evidence / "manifest.json").read_text())["destination"] == str(copy)
    assert (original / "README.md").read_text(encoding="utf-8") == "original stays intact\n"


def test_user_namespace_fallback_masks_proc_and_host_roots(tmp_path):
    _, copy, evidence, _ = make_applied_copy(tmp_path)
    runner = IsolatedCopyTestRunner()
    prefix = runner._sandbox_prefix(
        "/usr/bin/bwrap", copy, tmp_path / "original",
        Path("/var/tmp/dgm-prefix-test"), 123, evidence,
        user_namespace_fallback=True,
    )
    assert "--unshare-user" in prefix
    assert "--unshare-net" in prefix and "--unshare-pid" in prefix
    # /proc is masked, never the host process table, in the fallback backend.
    assert prefix[prefix.index("/proc") - 1] == "--tmpfs"
    for masked in ("/var/tmp", "/sys", "/home", "/tmp"):
        assert masked in prefix
    # Copy bind happens after masking so host paths stay hidden.
    assert prefix.index("--tmpfs") < prefix.index("--bind")


def test_runner_refuses_to_reexecute_when_result_already_recorded(tmp_path):
    original, copy, evidence, hashes = make_applied_copy(tmp_path)
    (evidence / "test-run-result.json").write_text("{}", encoding="utf-8")
    result = run(
        IsolatedCopyTestRunner(), evidence, hashes,
        ["tests/test_sample.py"], original, copy,
    )
    assert result.status == "refused"
    assert result.error_code == "test_result_already_exists"
    assert result.exit_code is None


def test_redaction_catches_secret_glued_to_preceding_text():
    from core.execution_fabric.isolated_copy_test_runner import _redact

    assert "supersecretvalue123" not in _redact(
        'write("\\napi_key=supersecretvalue123\\n")'
    )
