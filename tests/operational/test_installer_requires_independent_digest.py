from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_windows_installer_requires_independent_executable_digest_before_mutation():
    script = (ROOT / "scripts" / "install_windows_update.ps1").read_text(
        encoding="utf-8"
    )

    digest_parameter = script.index("[string]$ExpectedExeSha256")
    digest_validation = script.index("$packageHash = (Get-FileHash")
    backup_root_creation = script.index(
        'New-Item -ItemType Directory -Path $BackupRoot -Force'
    )
    runtime_stop = script.index("Request-GracefulRuntimeShutdown -ExecutablePath")

    assert digest_parameter < digest_validation < runtime_stop < backup_root_creation
    assert digest_validation < runtime_stop
    assert "^[A-Fa-f0-9]{64}$" in script
    assert "[StringComparison]::OrdinalIgnoreCase" in script
    assert "No installation changes were made" in script
    assert "package_sha256_verified_before_mutation = $true" in script


def test_windows_build_publishes_executable_digest_as_separate_artifact_file():
    workflow = (ROOT / ".github" / "workflows" / "build-windows.yml").read_text(
        encoding="utf-8"
    )

    assert 'publish\\DGM-MAT.exe.sha256' in workflow
    assert '"$exeHash  DGM-MAT.exe"' in workflow
    assert "Executable SHA-256 sidecar missing or malformed" in workflow


def test_windows_update_starts_full_runtime_and_requires_queue_worker_readiness():
    script = (ROOT / "scripts" / "install_windows_update.ps1").read_text(encoding="utf-8")
    launcher = (ROOT / "Install-DGM-MAT-Update.bat").read_text(encoding="utf-8")

    assert 'start --mode full' in script
    assert 'import psutil' in script
    assert '$runtimeStarted = $true' in script
    assert 'UPDATE_INSTALLED_RUNTIME_START_FAILED' in script
    assert 'The runtime remains stopped' not in script
    assert 'Full runtime and queue-worker readiness passed' in launcher
    assert 'runtime startup/readiness failed' in launcher


def test_update_failure_messages_match_bounded_process_cleanup_behavior():
    script = (ROOT / "scripts" / "install_windows_update.ps1").read_text(encoding="utf-8")
    launcher = (ROOT / "Install-DGM-MAT-Update.bat").read_text(encoding="utf-8")
    guide = (ROOT / "docs" / "operations" / "WINDOWS_UPDATE_V1.md").read_text(encoding="utf-8")

    assert "may have stopped only the child process it spawned" in script
    assert "No automatic process termination was attempted" not in launcher
    assert "A graceful shutdown may already have been requested" in launcher
    assert "pode terminar apenas o processo-filho" in guide


def test_runtime_start_failure_reports_error_without_throwing_before_exit_code():
    script = (ROOT / "scripts" / "install_windows_update.ps1").read_text(encoding="utf-8")
    failure_block = script.split("if (-not $runtimeStarted) {", 1)[1].split("\n}", 1)[0]

    assert 'Write-Host "ERROR: UPDATE_INSTALLED_RUNTIME_START_FAILED:' in failure_block
    assert "Write-Error" not in failure_block
    assert "return 3" in failure_block



def test_runtime_failure_manifest_is_persisted_before_python_probe_and_startup():
    script = (ROOT / "scripts" / "install_windows_update.ps1").read_text(encoding="utf-8")
    manifest_write = script.index('$manifest | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $manifestPath')
    python_probe = script.index('& $candidate -c "import psutil"')
    service_start = script.index('& $pythonPath $launcherTarget start --mode full')
    assert manifest_write < python_probe < service_start
    assert 'catch {\n    $runtimeStartMessage = "Runtime startup raised' in script
    assert 'pre-start rollback manifest remains' in script


def test_python_psutil_probe_restores_error_preference_and_continues_candidates():
    script = (ROOT / "scripts" / "install_windows_update.ps1").read_text(encoding="utf-8")
    probe = script.split('& $candidate -c "import psutil"', 1)[0].rsplit('foreach ($candidate', 1)[1]
    assert '$savedErrorActionPreference = $ErrorActionPreference' in probe
    assert '$ErrorActionPreference = "Continue"' in probe
    assert '$ErrorActionPreference = $savedErrorActionPreference' in script
    assert '$candidateExitCode = $LASTEXITCODE' in script


def test_wrapper_forwards_installed_runtime_failure_exit_code_three():
    script = (ROOT / "scripts" / "install_dgm_mat_update.ps1").read_text(encoding="utf-8")
    assert '$installerResult = @(& $installer' in script
    assert '$installerResult -contains 3' in script
    assert 'exit 3' in script


def test_success_message_has_direct_cockpit_launch_fallback():
    launcher = (ROOT / "Install-DGM-MAT-Update.bat").read_text(encoding="utf-8")
    assert 'Open DGM-MAT Chat from the desktop shortcut when available.' in launcher
    assert '--cockpit-only' in launcher


def test_windows_update_guide_documents_pre_start_manifest_and_python_probe():
    guide = (ROOT / "docs" / "operations" / "WINDOWS_UPDATE_V1.md").read_text(encoding="utf-8")
    assert "Antes de tentar iniciar o runtime, grava" in guide
    assert "a procura continua" in guide
    assert "O wrapper encaminha explicitamente esse código" in guide
