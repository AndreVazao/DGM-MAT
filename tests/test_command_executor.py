from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from core.operations.command_executor import CommandDenied, CommandExecutor

# Platform-absolute fake bin: "/usr/bin/..." is not absolute on Windows.
_FAKE_BIN = "C:/test-bin" if os.name == "nt" else "/test-bin"


class FakeCompleted:
    def __init__(self, returncode=0, stdout="ok", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / ".git").mkdir()
    return repo


def test_catalog_does_not_offer_arbitrary_shell_or_elevation():
    executor = CommandExecutor(allowed_roots=[])
    catalog = executor.catalog()
    assert catalog["arbitrary_shell"] is False
    assert catalog["administrator_elevation"] is False
    assert {item["id"] for item in catalog["commands"]} >= {"system.summary", "git.status", "engines.inventory"}


def test_unknown_command_is_denied():
    executor = CommandExecutor(allowed_roots=[])
    with pytest.raises(CommandDenied):
        executor.execute("powershell.raw", target_path="C:/tmp")


def test_git_status_requires_target(tmp_path):
    executor = CommandExecutor(allowed_roots=[tmp_path], which=lambda name: f"{_FAKE_BIN}/git")
    with pytest.raises(CommandDenied):
        executor.execute("git.status")


def test_git_target_must_be_inside_allowed_root(tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside_parent = tmp_path / "outside-parent"
    outside_parent.mkdir()
    outside = make_repo(outside_parent)
    executor = CommandExecutor(allowed_roots=[allowed], which=lambda name: f"{_FAKE_BIN}/git")
    with pytest.raises(CommandDenied):
        executor.execute("git.status", target_path=str(outside))


def test_git_status_uses_no_shell_and_structured_args(tmp_path):
    repo = make_repo(tmp_path)
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        return FakeCompleted(0, "## feature/test", "")

    executor = CommandExecutor(allowed_roots=[tmp_path], runner=runner, which=lambda name: f"{_FAKE_BIN}/git")
    result = executor.execute("git.status", target_path=str(repo))
    assert result["status"] == "passed"
    assert calls[0][1]["shell"] is False
    assert calls[0][0][-3:] == ["status", "--short", "--branch"]


def test_output_is_bounded_for_stdout_and_stderr(tmp_path):
    repo = make_repo(tmp_path)
    executor = CommandExecutor(
        allowed_roots=[tmp_path],
        runner=lambda *a, **k: FakeCompleted(stdout="x" * 5000, stderr="y" * 5000),
        which=lambda name: f"{_FAKE_BIN}/git",
        output_limit=512,
    )
    result = executor.execute("git.status", target_path=str(repo))
    assert len(result["stdout"]) == 512
    assert len(result["stderr"]) == 512


def test_timeout_is_reported(tmp_path):
    def timeout_runner(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 1, output="partial")

    executor = CommandExecutor(allowed_roots=[tmp_path], runner=timeout_runner, which=lambda name: f"{_FAKE_BIN}/git")
    repo = make_repo(tmp_path)
    result = executor.execute("git.status", target_path=str(repo))
    assert result["status"] == "timeout"
    assert result["returncode"] is None


def test_claude_status_is_read_only_version_probe(tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        return FakeCompleted(0, "2.1.112", "")

    executor = CommandExecutor(
        allowed_roots=[tmp_path], runner=runner,
        which=lambda name: f"{_FAKE_BIN}/claude" if name == "claude" else None,
    )
    result = executor.execute("claude.status")
    assert result["status"] == "passed"
    assert calls[0][0] == [f"{_FAKE_BIN}/claude", "--version"]
    assert calls[0][1]["shell"] is False


def test_ollama_missing_is_reported_without_starting_process(tmp_path):
    calls = []
    executor = CommandExecutor(
        allowed_roots=[tmp_path],
        runner=lambda *a, **k: calls.append((a, k)),
        which=lambda name: None,
    )
    result = executor.execute("ollama.status")
    assert result["status"] == "unavailable"
    assert calls == []


def test_system_summary_uses_fixed_powershell_script_and_no_shell(tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        return FakeCompleted(0, '{"PowerShell":"5.1"}', "")

    executor = CommandExecutor(
        allowed_roots=[tmp_path], runner=runner,
        which=lambda name: f"{_FAKE_BIN}/powershell.exe" if name == "powershell" else None,
    )
    result = executor.execute("system.summary")
    assert result["status"] == "passed"
    assert calls[0][0][:5] == [
        f"{_FAKE_BIN}/powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command"
    ]
    assert "PowerShell=$PSVersionTable.PSVersion.ToString()" in calls[0][0][5]
    assert calls[0][1]["shell"] is False


def test_engine_inventory_only_returns_process_names_and_ids(tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        return FakeCompleted(0, '[{"Name":"ollama.exe","ProcessId":123}]', "")

    executor = CommandExecutor(
        allowed_roots=[tmp_path], runner=runner,
        which=lambda name: f"{_FAKE_BIN}/powershell.exe" if name == "powershell" else None,
    )
    result = executor.execute("engines.inventory")
    assert result["status"] == "passed"
    script = calls[0][0][5]
    assert "Select-Object Name,ProcessId" in script
    assert "CommandLine" in script  # used only for filtering, never selected/returned
    assert "Select-Object Name,ProcessId,CommandLine" not in script
    assert calls[0][1]["shell"] is False


def test_no_existing_allowed_root_fails_closed(tmp_path):
    missing_root = tmp_path / "not-created"
    executor = CommandExecutor(
        allowed_roots=[missing_root],
        runner=lambda *a, **k: pytest.fail("runner must not be invoked"),
        which=lambda name: f"{_FAKE_BIN}/claude" if name == "claude" else None,
    )
    with pytest.raises(CommandDenied, match="No configured allowed root exists"):
        executor.execute("claude.status")


def test_os_error_message_is_not_returned(tmp_path):
    def failing_runner(*args, **kwargs):
        raise OSError("sensitive local path C:/Users/person/private.txt")

    executor = CommandExecutor(
        allowed_roots=[tmp_path], runner=failing_runner,
        which=lambda name: f"{_FAKE_BIN}/claude" if name == "claude" else None,
    )
    result = executor.execute("claude.status")
    assert result["status"] == "failed"
    assert result["stderr"] == "OSError"
    assert "private.txt" not in result["stderr"]


def test_git_target_with_invalid_path_characters_is_denied(tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    executor = CommandExecutor(
        allowed_roots=[allowed],
        runner=lambda *a, **k: pytest.fail("runner must not be invoked"),
        which=lambda name: f"{_FAKE_BIN}/git",
    )
    with pytest.raises(CommandDenied, match="Target path is invalid"):
        executor.execute("git.status", target_path="bad\x00path")



def test_software_inventory_is_catalogued_as_read_only():
    catalog = CommandExecutor(allowed_roots=[]).catalog()
    item = next(entry for entry in catalog["commands"] if entry["id"] == "software.inventory")
    assert item["risk"] == "READ"
    assert item["requires_target"] is False


def test_software_inventory_reads_registry_metadata_without_msi_or_uninstall_commands(tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        return FakeCompleted(0, '[{"Name":"Example App","Version":"1.2","Publisher":"Example"}]', "")

    executor = CommandExecutor(
        allowed_roots=[tmp_path], runner=runner,
        which=lambda name: f"{_FAKE_BIN}/powershell.exe" if name == "powershell" else None,
    )
    result = executor.execute("software.inventory")
    assert result["status"] == "passed"
    assert calls[0][1]["shell"] is False
    script = calls[0][0][5]
    assert "HKLM:\\Software" in script
    assert "HKCU:\\Software" in script
    assert "Win32_Product" not in script
    assert "UninstallString" not in script
    assert "QuietUninstallString" not in script
    assert "InstallLocation" not in script
    assert "DisplayName" in script
    assert "Publisher" in script


def test_path_diagnostics_is_catalogued_as_read_only():
    catalog = CommandExecutor(allowed_roots=[]).catalog()
    item = next(entry for entry in catalog["commands"] if entry["id"] == "environment.path_diagnostics")
    assert item["risk"] == "READ"
    assert item["requires_target"] is False


def test_path_diagnostics_reads_machine_user_and_process_scopes_without_writes(tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        return FakeCompleted(
            0,
            '[{"Scope":"Machine","Index":0,"Path":"C:\\\\Windows","Exists":true,"Duplicate":false}]',
            "",
        )

    executor = CommandExecutor(
        allowed_roots=[tmp_path], runner=runner,
        which=lambda name: f"{_FAKE_BIN}/powershell.exe" if name == "powershell" else None,
    )
    result = executor.execute("environment.path_diagnostics")
    assert result["status"] == "passed"
    assert calls[0][1]["shell"] is False
    script = calls[0][0][5]
    assert "GetEnvironmentVariable('Path','Machine')" in script
    assert "GetEnvironmentVariable('Path','User')" in script
    assert "$env:PATH" in script
    assert "Test-Path -LiteralPath" in script
    assert "Select-Object -First 120" in script
    assert "SetEnvironmentVariable" not in script
    assert "Set-ItemProperty" not in script
    assert "Remove-Item" not in script


def test_services_inventory_is_catalogued_as_read_only():
    catalog = CommandExecutor(allowed_roots=[]).catalog()
    item = next(entry for entry in catalog["commands"] if entry["id"] == "services.inventory")
    assert item["risk"] == "READ"
    assert item["requires_target"] is False


def test_services_inventory_returns_only_bounded_non_sensitive_metadata(tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        return FakeCompleted(
            0,
            '[{"Name":"EventLog","DisplayName":"Windows Event Log","State":"Running","StartMode":"Auto","ProcessId":1000}]',
            "",
        )

    executor = CommandExecutor(
        allowed_roots=[tmp_path], runner=runner,
        which=lambda name: f"{_FAKE_BIN}/powershell.exe" if name == "powershell" else None,
    )
    result = executor.execute("services.inventory")
    assert result["status"] == "passed"
    assert calls[0][1]["shell"] is False
    script = calls[0][0][5]
    assert "Get-CimInstance Win32_Service" in script
    assert "Select-Object -First 200" in script
    assert "DisplayName" in script
    assert "StartMode" in script
    assert "ProcessId" in script
    assert "StartName" not in script
    assert "PathName" not in script
    assert "CommandLine" not in script
    assert "Set-Service" not in script
    assert "Stop-Service" not in script
    assert "Start-Service" not in script


def _make_executable(path: Path, content: str = "binary") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.mark.parametrize("name", ["pwsh", "ollama"])
def test_cwd_and_allowed_root_planted_executable_never_beats_system_path(tmp_path, monkeypatch, name):
    cwd, allowed, system = tmp_path / "cwd", tmp_path / "allowed", tmp_path / "system-bin"
    cwd.mkdir(); allowed.mkdir(); system.mkdir()
    legitimate = _make_executable(system / name)
    _make_executable(cwd / name); _make_executable(allowed / name)
    monkeypatch.chdir(cwd); monkeypatch.setenv("PATH", str(system))
    command = "ollama.status" if name == "ollama" else "system.summary"
    executor = CommandExecutor(allowed_roots=[allowed], platform="posix")
    ready = executor.readiness(command)
    assert ready["status"] == "READY" and Path(ready["executable_path"]) == legitimate.resolve()
    calls = []
    executor.runner = lambda argv, **kwargs: (calls.append(argv) or FakeCompleted())
    assert executor.execute(command, readiness=ready)["status"] == "passed"
    assert calls[0][0] == str(legitimate.resolve())


@pytest.mark.parametrize("name", ["pwsh", "ollama"])
def test_only_planted_copies_return_command_unavailable_without_execution(tmp_path, monkeypatch, name):
    cwd, allowed = tmp_path / "cwd", tmp_path / "allowed"
    cwd.mkdir(); allowed.mkdir()
    _make_executable(cwd / name); _make_executable(allowed / name)
    monkeypatch.chdir(cwd); monkeypatch.setenv("PATH", f"{cwd}{os.pathsep}{allowed}")
    calls = []
    executor = CommandExecutor(allowed_roots=[allowed], runner=lambda *a, **k: calls.append((a, k)), platform="posix")
    command = "ollama.status" if name == "ollama" else "system.summary"
    ready = executor.readiness(command)
    assert ready["status"] == "WAITING_FOR_CAPABILITY" and ready["reason_code"] == "COMMAND_UNAVAILABLE"
    assert executor.execute(command, readiness=ready)["status"] == "unavailable"
    assert calls == []


@pytest.mark.parametrize("relative_entry", ["", ".", "./bin", "bin", "..", os.pathsep, f".{os.pathsep}{os.pathsep}bin"])
def test_relative_and_empty_path_entries_are_ignored(tmp_path, monkeypatch, relative_entry):
    cwd, allowed = tmp_path / "cwd", tmp_path / "allowed"
    (cwd / "bin").mkdir(parents=True); allowed.mkdir()
    _make_executable(cwd / "pwsh"); _make_executable(cwd / "bin" / "pwsh"); _make_executable(tmp_path / "pwsh")
    monkeypatch.chdir(cwd); monkeypatch.setenv("PATH", relative_entry)
    ready = CommandExecutor(allowed_roots=[allowed], platform="posix").readiness("system.summary")
    assert ready["status"] == "WAITING_FOR_CAPABILITY" and ready["reason_code"] == "COMMAND_UNAVAILABLE"


@pytest.mark.parametrize(("pathext", "expected"), [(".EXE;.CMD;.BAT", True), (".CMD;.BAT", False), (".BAT;.EXE", True), ("", True)])
def test_windows_pathext_never_selects_planted_cwd_or_allowed_root(tmp_path, monkeypatch, pathext, expected):
    cwd, allowed, system = tmp_path / "cwd", tmp_path / "allowed", tmp_path / "system"
    cwd.mkdir(); allowed.mkdir(); system.mkdir()
    _make_executable(cwd / "pwsh.EXE"); _make_executable(allowed / "pwsh.CMD")
    legitimate = _make_executable(system / "pwsh.EXE")
    monkeypatch.chdir(cwd); monkeypatch.setenv("PATH", f"{cwd};{allowed};{system}")
    monkeypatch.setenv("PATHEXT", pathext)
    executor = CommandExecutor(allowed_roots=[allowed], platform="nt")
    ready = executor.readiness("system.summary")
    if expected:
        assert ready["status"] == "READY" and Path(ready["executable_path"]) == legitimate.resolve()
        calls = []; executor.runner = lambda argv, **kwargs: (calls.append(argv) or FakeCompleted())
        result = executor.execute("system.summary", readiness=ready)
        assert result["status"] == "passed" and calls[0][0] == str(legitimate.resolve())
    else:
        assert ready["status"] == "WAITING_FOR_CAPABILITY"
        assert ready["reason_code"] == "COMMAND_UNAVAILABLE"
        calls = []; executor.runner = lambda *a, **k: calls.append((a, k))
        assert executor.execute("system.summary", readiness=ready)["status"] == "unavailable"
        assert calls == []


def test_readiness_resolution_is_reused_and_toctou_change_blocks_execution(tmp_path, monkeypatch):
    cwd, allowed, system = tmp_path / "cwd", tmp_path / "allowed", tmp_path / "system"
    cwd.mkdir(); allowed.mkdir(); system.mkdir()
    executable = _make_executable(system / "ollama")
    monkeypatch.chdir(cwd); monkeypatch.setenv("PATH", str(system))
    executor = CommandExecutor(allowed_roots=[allowed], platform="posix")
    ready = executor.readiness("ollama.status")
    executable.write_text("changed binary", encoding="utf-8")
    calls = []; executor.runner = lambda *a, **k: calls.append((a, k))
    result = executor.execute("ollama.status", readiness=ready)
    assert result["status"] == "unavailable" and "changed" in result["stderr"] and calls == []


def test_system_path_binary_passes_readiness_and_execute_with_identical_absolute_path(tmp_path, monkeypatch):
    cwd, allowed, system = tmp_path / "cwd", tmp_path / "allowed", tmp_path / "system"
    cwd.mkdir(); allowed.mkdir(); system.mkdir()
    executable = _make_executable(system / "pwsh")
    monkeypatch.chdir(cwd); monkeypatch.setenv("PATH", str(system))
    executor = CommandExecutor(allowed_roots=[allowed], platform="posix")
    ready = executor.readiness("system.summary")
    calls = []; executor.runner = lambda argv, **kwargs: (calls.append(argv) or FakeCompleted())
    result = executor.execute("system.summary", readiness=ready)
    assert ready["status"] == "READY" and result["status"] == "passed"
    assert ready["executable_path"] == calls[0][0] == str(executable.resolve())


def test_absolute_path_symlink_alias_inside_cwd_or_allowed_root_is_rejected(tmp_path, monkeypatch):
    cwd, allowed, system = tmp_path / "cwd", tmp_path / "allowed", tmp_path / "system"
    cwd.mkdir(); allowed.mkdir(); system.mkdir()
    _make_executable(system / "pwsh")
    try:
        (cwd / "system-bin").symlink_to(system, target_is_directory=True)
        (allowed / "system-bin").symlink_to(system, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlink creation is not permitted on this runner")
    monkeypatch.chdir(cwd)
    for path_entry in (str(cwd / "system-bin"), str(allowed / "system-bin")):
        monkeypatch.setenv("PATH", path_entry)
        ready = CommandExecutor(allowed_roots=[allowed], platform="posix").readiness("system.summary")
        assert ready["status"] == "WAITING_FOR_CAPABILITY"
        assert ready["reason_code"] == "COMMAND_UNAVAILABLE"


def test_forged_readiness_outside_path_never_executes(tmp_path, monkeypatch):
    import copy
    cwd, allowed, system, evil = (tmp_path / n for n in ("cwd", "allowed", "system", "evil"))
    for d in (cwd, allowed, system, evil):
        d.mkdir()
    _make_executable(system / "pwsh"); _make_executable(evil / "pwsh", "evil")
    monkeypatch.chdir(cwd); monkeypatch.setenv("PATH", str(system))
    calls = []
    executor = CommandExecutor(allowed_roots=[allowed], platform="posix",
                               runner=lambda argv, **k: (calls.append(argv) or FakeCompleted()))
    ready = executor.readiness("system.summary")
    assert ready["status"] == "READY"
    forged = copy.deepcopy(ready)
    evil_path = str((evil / "pwsh").resolve())
    forged["executable_path"] = evil_path
    forged["executable_resolution"] = {
        "path": evil_path, "candidate_path": evil_path, "source": "absolute_path",
        "identity": CommandExecutor._executable_identity(evil / "pwsh"),
    }
    assert executor.execute("system.summary", readiness=forged)["status"] == "unavailable"
    assert calls == []


def test_invalid_readiness_does_not_fall_back_to_fresh_resolution(tmp_path, monkeypatch):
    import copy
    cwd, allowed, system = tmp_path / "cwd", tmp_path / "allowed", tmp_path / "system"
    for d in (cwd, allowed, system):
        d.mkdir()
    _make_executable(system / "pwsh")
    monkeypatch.chdir(cwd); monkeypatch.setenv("PATH", str(system))
    calls = []
    executor = CommandExecutor(allowed_roots=[allowed], platform="posix",
                               runner=lambda argv, **k: (calls.append(argv) or FakeCompleted()))
    ready = executor.readiness("system.summary")
    broken = copy.deepcopy(ready); broken["executable_path"] = str(system / "nope")
    assert executor.execute("system.summary", readiness=broken)["status"] == "unavailable"
    assert calls == []
    # Without readiness, direct execute still resolves fresh from safe PATH.
    assert executor.execute("system.summary")["status"] == "passed"
    assert calls[0][0] == str((system / "pwsh").resolve())


def test_env_var_path_entry_expands_then_exclusion_still_applies(tmp_path, monkeypatch):
    cwd, allowed, system = tmp_path / "cwd", tmp_path / "allowed", tmp_path / "system"
    for d in (cwd, allowed, system):
        d.mkdir()
    legitimate = _make_executable(system / "pwsh")
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("DGM_FAKE_BIN", str(system))
    monkeypatch.setenv("PATH", "$DGM_FAKE_BIN" if os.name != "nt" else "%DGM_FAKE_BIN%")
    ready = CommandExecutor(allowed_roots=[allowed], platform="posix").readiness("system.summary")
    assert ready["status"] == "READY" and Path(ready["executable_path"]) == legitimate.resolve()
    monkeypatch.setenv("DGM_FAKE_BIN", str(cwd))
    _make_executable(cwd / "pwsh")
    ready = CommandExecutor(allowed_roots=[allowed], platform="posix").readiness("system.summary")
    assert ready["status"] == "WAITING_FOR_CAPABILITY"
