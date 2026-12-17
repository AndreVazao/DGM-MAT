"""Allowlisted, bounded, read-only local command execution.

This v1 deliberately does not expose arbitrary shell text or administrator elevation.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class CommandSpec:
    command_id: str
    description: str
    risk: str
    requires_target: bool = False


CATALOG: tuple[CommandSpec, ...] = (
    CommandSpec("system.summary", "Read Windows/host and PowerShell runtime summary", "READ"),
    CommandSpec("software.inventory", "List installed application metadata from Windows uninstall registry", "READ"),
    CommandSpec("environment.path_diagnostics", "Inspect machine, user and process PATH entries without changing them", "READ"),
    CommandSpec("services.inventory", "List bounded Windows service metadata without changing service state", "READ"),
    CommandSpec("process.top", "List a bounded sample of processes", "READ"),
    CommandSpec("engines.inventory", "Observe running Ollama and Claude Code process names/IDs without managing them", "READ"),
    CommandSpec("git.status", "Read Git status for an authorized repository path", "READ", True),
    CommandSpec("ollama.status", "Check Ollama CLI availability and installed models", "READ"),
    CommandSpec("claude.status", "Check Claude Code CLI availability and version", "READ"),
)


class CommandDenied(ValueError):
    """Raised when an action or target is outside the explicit policy."""


class CommandExecutor:
    """Runs a small catalog of read-only diagnostics without shell interpolation."""

    def __init__(
        self,
        *,
        allowed_roots: list[str | Path] | None = None,
        timeout_seconds: float = 8.0,
        output_limit: int = 12_000,
        runner: Callable[..., Any] = subprocess.run,
        which: Callable[[str], str | None] = shutil.which,
        platform: str | None = None,
    ) -> None:
        if timeout_seconds <= 0 or timeout_seconds > 60:
            raise ValueError("timeout_seconds must be in (0, 60].")
        if output_limit < 512 or output_limit > 100_000:
            raise ValueError("output_limit must be between 512 and 100000.")
        self.timeout_seconds = timeout_seconds
        self.output_limit = output_limit
        self.runner = runner
        self.which = which
        self._custom_which = which is not shutil.which
        self.platform = platform or os.name
        if allowed_roots is None:
            raw = os.getenv("DGM_COMMAND_ALLOWED_ROOTS", r"C:\ProgramasGodMode;C:\DevopGodMode")
            allowed_roots = [part for part in raw.split(";") if part.strip()]
        self.allowed_roots = tuple(self._normalize_path(p) for p in allowed_roots)

    @staticmethod
    def _normalize_path(value: str | Path) -> Path:
        return Path(os.path.abspath(os.path.expandvars(str(value)))).resolve(strict=False)

    def catalog(self) -> dict[str, Any]:
        return {
            "schema": "dgm-mat.command-catalog.v1",
            "mode": "read-only-allowlist",
            "arbitrary_shell": False,
            "administrator_elevation": False,
            "commands": [
                {"id": item.command_id, "description": item.description,
                 "risk": item.risk, "requires_target": item.requires_target}
                for item in CATALOG
            ],
        }

    @staticmethod
    def _is_relative_to(path: Path, root: Path) -> bool:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False

    def _is_excluded_executable(self, path: Path) -> bool:
        roots = (Path.cwd().resolve(strict=False), *self.allowed_roots)
        lexical = path.absolute()
        if any(self._is_relative_to(lexical, root) for root in roots):
            return True
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            return True
        for root in roots:
            try:
                resolved.relative_to(root)
                return True
            except ValueError:
                pass
        return not resolved.is_absolute()

    @staticmethod
    def _executable_identity(path: Path) -> dict[str, Any]:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
        return {"path": str(resolved), "device": int(info.st_dev), "inode": int(info.st_ino),
                "size": int(info.st_size), "mtime_ns": int(info.st_mtime_ns), "ctime_ns": int(info.st_ctime_ns),
                "mode": int(stat.S_IMODE(info.st_mode))}

    def _path_entries(self) -> list[str]:
        raw = os.environ.get("PATH", "")
        separator = ";" if self.platform == "nt" else os.pathsep
        return [entry.strip().strip('"') for entry in raw.split(separator) if entry.strip()]

    def _candidate_names(self, name: str) -> tuple[str, ...]:
        if self.platform != "nt":
            return (name,)
        raw_pathext = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
        extensions = tuple(ext.strip().lower() for ext in raw_pathext.split(";")
                           if re.fullmatch(r"\.[A-Za-z0-9]+", ext.strip()))
        return (name,) if Path(name).suffix else tuple(name + ext for ext in extensions)

    def _resolve_executable(self, names: tuple[str, ...]) -> dict[str, Any] | None:
        # A caller-supplied resolver is a deterministic test seam. Do not mix it
        # with the host PATH, which may contain a real executable on CI runners.
        if self.which is not shutil.which:
            for name in names:
                hinted = self.which(name)
                if not isinstance(hinted, str) or not hinted:
                    continue
                path = Path(hinted)
                if not path.is_absolute():
                    continue
                roots = (Path.cwd().resolve(strict=False), *self.allowed_roots)
                if any(self._is_relative_to(path.absolute(), root) for root in roots):
                    continue
                resolved_hint = path.resolve(strict=False)
                if any(self._is_relative_to(resolved_hint, root) for root in roots):
                    continue
                try:
                    identity = self._executable_identity(path)
                except (OSError, RuntimeError):
                    identity = {"path": str(resolved_hint), "test_double": True}
                return {"path": identity["path"], "candidate_path": str(path.absolute()),
                        "identity": identity, "source": "injected_test_resolver"}
            return None

        for name in names:
            for entry in self._path_entries():
                directory = Path(os.path.expandvars(entry)).expanduser()
                if not directory.is_absolute() or self._is_excluded_executable(directory):
                    continue
                try:
                    directory = directory.resolve(strict=True)
                except (OSError, RuntimeError):
                    continue
                if not directory.is_dir():
                    continue
                for candidate_name in self._candidate_names(name):
                    candidate = directory / candidate_name
                    if self.platform == "nt" and not candidate.exists():
                        try:
                            candidate = next(item for item in directory.iterdir()
                                             if item.name.casefold() == candidate_name.casefold())
                        except (OSError, StopIteration):
                            continue
                    try:
                        resolved = candidate.resolve(strict=True)
                        if not resolved.is_file() or self._is_excluded_executable(resolved):
                            continue
                        if self.platform != "nt" and not os.access(resolved, os.X_OK):
                            continue
                        return {"path": str(resolved), "candidate_path": str(candidate.absolute()),
                                "identity": self._executable_identity(resolved),
                                "source": "absolute_path"}
                    except (OSError, RuntimeError):
                        continue
        return None

    def _resolution_for(self, command_id: str, readiness: dict[str, Any] | None) -> dict[str, Any] | None:
        names = {"system.summary": ("powershell", "pwsh"), "engines.inventory": ("powershell", "pwsh"),
                 "ollama.status": ("ollama",), "claude.status": ("claude",)}.get(command_id)
        if names is None:
            return None
        if readiness is None:
            return self._resolve_executable(names)
        if readiness.get("status") != "READY" or readiness.get("command_id") != command_id:
            return None
        resolution = readiness.get("executable_resolution")
        if not isinstance(resolution, dict) or not isinstance(resolution.get("identity"), dict):
            return None
        path = resolution.get("path")
        if not isinstance(path, str) or not Path(path).is_absolute():
            return None
        if readiness.get("executable_path") != path:
            return None
        if not self._validate_persisted_resolution(names, resolution):
            return None
        return resolution

    def _validate_persisted_resolution(self, names: tuple[str, ...], resolution: dict[str, Any]) -> bool:
        """A persisted readiness is not authority by itself.

        Re-bind it to the same safe source readiness used: an operator PATH
        entry (or the injected test resolver), the expected candidate name,
        and a candidate that still resolves to the recorded executable.
        """
        candidate_raw = resolution.get("candidate_path")
        path_raw = resolution.get("path")
        if not isinstance(candidate_raw, str) or not isinstance(path_raw, str):
            return False
        candidate, path = Path(candidate_raw), Path(path_raw)
        if not candidate.is_absolute() or not path.is_absolute():
            return False
        roots = (Path.cwd().resolve(strict=False), *self.allowed_roots)
        if any(self._is_relative_to(candidate.absolute(), root) for root in roots):
            return False
        if any(self._is_relative_to(path.absolute(), root) for root in roots):
            return False
        candidate_names = {item.casefold() for name in names for item in self._candidate_names(name)}
        if candidate.name.casefold() not in candidate_names:
            return False
        identity = resolution.get("identity")
        if self.which is not shutil.which:
            if resolution.get("source") != "injected_test_resolver":
                return False
            hinted = {self.which(name) for name in names}
            if candidate_raw not in hinted and str(candidate.absolute()) not in {
                    str(Path(item).absolute()) for item in hinted if isinstance(item, str)}:
                return False
            if isinstance(identity, dict) and identity.get("test_double"):
                return str(candidate.resolve(strict=False)) == path_raw
        elif resolution.get("source") != "absolute_path":
            return False
        else:
            safe_dirs = set()
            for entry in self._path_entries():
                directory = Path(os.path.expandvars(entry)).expanduser()
                if not directory.is_absolute() or self._is_excluded_executable(directory):
                    continue
                try:
                    safe_dirs.add(str(directory.resolve(strict=True)))
                except (OSError, RuntimeError):
                    continue
            try:
                if str(candidate.parent.resolve(strict=True)) not in safe_dirs:
                    return False
            except (OSError, RuntimeError):
                return False
        try:
            return str(candidate.resolve(strict=True)) == str(path.resolve(strict=True))
        except (OSError, RuntimeError):
            return False

    def _recheck_executable(self, resolution: dict[str, Any] | None) -> bool:
        if not isinstance(resolution, dict):
            return False
        raw_path, identity = resolution.get("path"), resolution.get("identity")
        if not isinstance(raw_path, str) or not Path(raw_path).is_absolute() or not isinstance(identity, dict):
            return False
        path = Path(raw_path)
        if identity.get("test_double") and self.which is not shutil.which:
            resolved = path.resolve(strict=False)
            return resolved.is_absolute() and str(resolved) == identity.get("path") and not any(
                self._is_relative_to(resolved, root)
                for root in (Path.cwd().resolve(strict=False), *self.allowed_roots)
            )
        if self._is_excluded_executable(path):
            return False
        try:
            return self._executable_identity(path) == identity
        except (OSError, RuntimeError):
            return bool(self.which is not shutil.which and identity.get("test_double")
                        and str(path.resolve(strict=False)) == identity.get("path"))

    def readiness(self, command_id: str) -> dict[str, Any]:
        """Resolve one safe absolute executable and retain its identity for execution."""
        spec = next((item for item in CATALOG if item.command_id == command_id), None)
        if spec is None:
            return {"status": "WAITING_FOR_CAPABILITY", "reason_code": "COMMAND_NOT_REGISTERED",
                    "reason": "The requested diagnostic is not in the approved command catalog."}
        candidates = {"system.summary": ("powershell", "pwsh"), "engines.inventory": ("powershell", "pwsh"),
                      "ollama.status": ("ollama",), "claude.status": ("claude",)}.get(command_id)
        if candidates is None:
            return {"status": "WAITING_FOR_CAPABILITY", "reason_code": "COMMAND_READINESS_UNSUPPORTED",
                    "reason": f"No non-executing readiness probe is defined for {command_id}."}
        try:
            self._safe_cwd()
        except (CommandDenied, OSError, RuntimeError) as exc:
            return {"status": "WAITING_FOR_CAPABILITY", "reason_code": "ALLOWED_ROOT_UNAVAILABLE",
                    "reason": str(exc) or "No configured allowed root exists.", "command_id": command_id}
        resolution = self._resolve_executable(candidates)
        if resolution is None:
            display = " or ".join({"powershell": "PowerShell", "pwsh": "pwsh"}.get(n, n) for n in candidates)
            return {"status": "WAITING_FOR_CAPABILITY", "reason_code": "COMMAND_UNAVAILABLE",
                    "reason": f"Required executable is unavailable from safe absolute PATH entries: {display}.",
                    "command_id": command_id}
        return {"status": "READY", "command_id": command_id, "executable": Path(resolution["path"]).name,
                "executable_path": resolution["path"], "executable_resolution": resolution,
                "allowed_root_available": True}

    def execute(self, command_id: str, *, target_path: str | None = None, readiness: dict[str, Any] | None = None) -> dict[str, Any]:
        started = time.monotonic()
        spec = next((item for item in CATALOG if item.command_id == command_id), None)
        if spec is None:
            raise CommandDenied("Command is not in the approved catalog.")
        if spec.requires_target and not target_path:
            raise CommandDenied("This command requires target_path.")
        if not spec.requires_target and target_path:
            raise CommandDenied("This command does not accept target_path.")
        resolution = self._resolution_for(command_id, readiness)
        powershell_commands = {"system.summary", "engines.inventory", "software.inventory",
                               "environment.path_diagnostics", "services.inventory", "process.top"}
        if readiness is None and command_id in powershell_commands and resolution is None:
            resolution = self._resolve_executable(("powershell", "pwsh"))
        if command_id in {"system.summary", "engines.inventory", "ollama.status", "claude.status"} and resolution is None:
            return self._result(command_id, "unavailable", 127, "", "COMMAND_UNAVAILABLE: safe executable resolution missing", started)
        if command_id == "git.status":
            target = self._validate_target(target_path or "")
            argv = [self._require_executable("git"), "-C", str(target), "status", "--short", "--branch"]
        elif command_id == "system.summary":
            argv = self._powershell_argv(
                "$ErrorActionPreference='Stop'; "
                "[pscustomobject]@{OS=[System.Environment]::OSVersion.VersionString; "
                "PowerShell=$PSVersionTable.PSVersion.ToString(); "
                "Computer=$env:COMPUTERNAME} | ConvertTo-Json -Compress"
            , resolution=resolution)
        elif command_id == "software.inventory":
            # Read uninstall registry metadata only. Never use Win32_Product (which can
            # trigger MSI consistency checks/repairs) or return uninstall commands/paths.
            argv = self._powershell_argv(
                "$ErrorActionPreference='Stop'; "
                "$roots=@("
                "'HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\*',"
                "'HKLM:\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\*',"
                "'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\*'"
                "); "
                "$items=foreach($root in $roots){"
                "Get-ItemProperty -Path $root -ErrorAction SilentlyContinue | "
                "Where-Object { -not [string]::IsNullOrWhiteSpace($_.DisplayName) -and $_.SystemComponent -ne 1 } | "
                "Select-Object @{Name='Name';Expression={$_.DisplayName}},"
                "@{Name='Version';Expression={$_.DisplayVersion}},"
                "@{Name='Publisher';Expression={$_.Publisher}},"
                "@{Name='InstallDate';Expression={$_.InstallDate}}"
                "}; "
                "$items | Sort-Object Name,Version -Unique | Select-Object -First 150 | ConvertTo-Json -Compress"
            , resolution=resolution)
        elif command_id == "environment.path_diagnostics":
            # Read PATH scopes only. Preserve raw entries for operator diagnosis, but
            # never write environment variables or invoke installers/registry setters.
            argv = self._powershell_argv(
                "$ErrorActionPreference='Stop'; "
                "$scopes=@("
                "@{Name='Machine';Value=[Environment]::GetEnvironmentVariable('Path','Machine')},"
                "@{Name='User';Value=[Environment]::GetEnvironmentVariable('Path','User')},"
                "@{Name='Process';Value=$env:PATH}"
                "); "
                "$rows=foreach($scope in $scopes){"
                "$seen=@{}; $index=0; "
                "foreach($entry in ([string]$scope.Value -split ';')){"
                "$raw=$entry.Trim(); $key=$raw.TrimEnd('\\').ToLowerInvariant(); "
                "$duplicate=($key -ne '' -and $seen.ContainsKey($key)); "
                "if($key -ne ''){$seen[$key]=$true}; "
                "$exists=$false; "
                "if($raw -ne ''){try{$exists=Test-Path -LiteralPath ([Environment]::ExpandEnvironmentVariables($raw)) -PathType Container -ErrorAction Stop}catch{$exists=$false}}; "
                "[pscustomobject]@{Scope=$scope.Name;Index=$index;Path=$raw;Exists=$exists;Duplicate=$duplicate}; "
                "$index++"
                "}"
                "}; "
                "$rows | Select-Object -First 120 | ConvertTo-Json -Compress"
            , resolution=resolution)
        elif command_id == "services.inventory":
            # Inventory only public service metadata. Do not expose service account,
            # executable path, registry path, or command-line details.
            argv = self._powershell_argv(
                "$ErrorActionPreference='Stop'; "
                "Get-CimInstance Win32_Service | "
                "Sort-Object Name | "
                "Select-Object -First 200 "
                "@{Name='Name';Expression={$_.Name}},"
                "@{Name='DisplayName';Expression={$_.DisplayName}},"
                "@{Name='State';Expression={$_.State}},"
                "@{Name='StartMode';Expression={$_.StartMode}},"
                "@{Name='ProcessId';Expression={$_.ProcessId}} | "
                "ConvertTo-Json -Compress"
            , resolution=resolution)
        elif command_id == "process.top":
            argv = self._powershell_argv(
                "$ErrorActionPreference='Stop'; "
                "Get-Process | Sort-Object CPU -Descending | Select-Object -First 12 Name,Id,CPU | "
                "ConvertTo-Json -Compress"
            , resolution=resolution)
        elif command_id == "engines.inventory":
            # Never return full command lines: they may contain private arguments.
            argv = self._powershell_argv(
                "$ErrorActionPreference='Stop'; "
                "Get-CimInstance Win32_Process | Where-Object { "
                "$_.Name -match '^(ollama|claude)(\.exe)?$' -or "
                "($_.Name -match '^node(\.exe)?$' -and $_.CommandLine -match 'claude') "
                "} | Select-Object Name,ProcessId | ConvertTo-Json -Compress"
            , resolution=resolution)
        elif command_id == "ollama.status":
            executable = resolution["path"] if resolution else None
            if not executable:
                return self._result(command_id, "unavailable", 127, "", "ollama executable not found", started)
            argv = [executable, "list"]
        elif command_id == "claude.status":
            executable = resolution["path"] if resolution else None
            if not executable:
                return self._result(command_id, "unavailable", 127, "", "Claude Code CLI executable not found", started)
            argv = [executable, "--version"]
        else:
            raise CommandDenied("Command has no execution implementation.")

        try:
            execution_cwd = self._safe_cwd()
            if (command_id in {"system.summary", "engines.inventory", "ollama.status", "claude.status",
                               "software.inventory", "environment.path_diagnostics", "services.inventory", "process.top"}
                    and not self._recheck_executable(resolution)):
                return self._result(command_id, "unavailable", 127, "", "COMMAND_UNAVAILABLE: executable changed or became unsafe after readiness", started)
            completed = self.runner(
                argv,
                cwd=str(execution_cwd),
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
                shell=False,
            )
            status = "passed" if completed.returncode == 0 else "failed"
            return self._result(
                command_id, status, int(completed.returncode),
                str(completed.stdout or ""), str(completed.stderr or ""), started,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return self._result(command_id, "timeout", None, str(stdout), str(stderr), started)
        except OSError as exc:
            return self._result(command_id, "failed", None, "", type(exc).__name__, started)

    def _validate_target(self, raw: str) -> Path:
        # Reject control characters before filesystem checks: some platforms accept
        # a NUL-containing string through normalization but then report it as merely
        # a missing directory, obscuring the actual invalid-input boundary.
        if not isinstance(raw, str) or not raw or any(ord(char) < 32 or ord(char) == 127 for char in raw):
            raise CommandDenied("Target path is invalid.")
        try:
            target = self._normalize_path(raw)
        except (OSError, RuntimeError, ValueError) as exc:
            raise CommandDenied("Target path is invalid.") from exc
        if not target.exists() or not target.is_dir():
            raise CommandDenied("Target must be an existing directory.")
        if not (target / ".git").exists() and not (target / ".git").is_file():
            raise CommandDenied("Target must be a Git working tree.")
        for root in self.allowed_roots:
            try:
                target.relative_to(root)
                return target
            except ValueError:
                continue
        raise CommandDenied("Target is outside the configured allowed roots.")

    def _safe_cwd(self) -> Path:
        for root in self.allowed_roots:
            if root.exists() and root.is_dir():
                return root
        raise CommandDenied("No configured allowed root exists; refusing to use an implicit working directory.")

    def _powershell_argv(self, script: str, *, resolution: dict[str, Any] | None = None) -> list[str]:
        executable = resolution.get("path") if isinstance(resolution, dict) else None
        if not executable:
            raise CommandDenied("PowerShell executable is unavailable from safe absolute PATH entries.")
        return [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script]

    def _require_executable(self, name: str) -> str:
        resolution = self._resolve_executable((name,))
        if not resolution or not self._recheck_executable(resolution):
            raise CommandDenied(f"Required executable is unavailable: {name}.")
        return resolution["path"]

    def _result(
        self, command_id: str, status: str, returncode: int | None,
        stdout: str, stderr: str, started: float,
    ) -> dict[str, Any]:
        return {
            "schema": "dgm-mat.command-result.v1",
            "command_id": command_id,
            "risk": "READ",
            "status": status,
            "returncode": returncode,
            "stdout": stdout[-self.output_limit:],
            "stderr": stderr[-self.output_limit:],
            "duration_ms": round((time.monotonic() - started) * 1000),
            "elevated": False,
        }
