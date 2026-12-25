"""Fail-closed pytest runner for a verified transactional isolated copy."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Sequence

MAX_OUTPUT = 32768
MAX_MANIFEST = 262144
SHA = re.compile(r"^[0-9a-f]{64}$")
REDACT = (
    re.compile(r"""(?i)(api[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|secret|client[_-]?secret)\b\s*[:=]\s*(?:'[^'\r\n]*'|"[^"\r\n]*"|[^\r\n,;]+)"""),
    re.compile(r"(?i)(authorization\s*:\s*(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----", re.IGNORECASE),
)
BOOTSTRAP = r'''
import os, sys, socket, resource
expected = int(sys.argv[1])
if {name for _, name in socket.if_nameindex()} != {"lo"}:
    raise SystemExit(121)
try:
    inode = os.stat("/proc/self/ns/net").st_ino
except OSError:
    inode = None
if inode is None:
    # /proc is deliberately masked in the user-namespace fallback backend:
    # prove isolation by interface set plus a refused literal-IP connect
    # (no DNS, no payload) instead of trusting the launcher flags alone.
    probe = socket.socket()
    probe.settimeout(1)
    try:
        probe.connect(("1.1.1.1", 53))
    except OSError:
        pass
    else:
        raise SystemExit(126)
    finally:
        probe.close()
else:
    if inode == expected:
        raise SystemExit(120)
    try:
        routes = open("/proc/net/route", "r", encoding="ascii").read().splitlines()[1:]
    except OSError:
        raise SystemExit(122)
    for line in routes:
        fields = line.split()
        if len(fields) >= 4 and fields[1] == "00000000" and fields[0] != "lo":
            raise SystemExit(123)
if sys.argv[2] == "probe":
    raise SystemExit(0)
cpu, fsize, nproc = (int(x) for x in sys.argv[3:6])
for kind, limits in (
    (resource.RLIMIT_CPU, (cpu, cpu + 1)),
    (resource.RLIMIT_FSIZE, (fsize, fsize)),
    (resource.RLIMIT_NOFILE, (64, 64)),
    (resource.RLIMIT_NPROC, (nproc, nproc)),
    (resource.RLIMIT_CORE, (0, 0)),
):
    try:
        resource.setrlimit(kind, limits)
    except (OSError, ValueError):
        raise SystemExit(125)
exe = sys.argv[6]
os.execve(exe, [exe, *sys.argv[7:]], os.environ)
'''


class IsolatedCopyRunnerError(RuntimeError):
    pass


@dataclass(frozen=True)
class IsolatedTestRunResult:
    status: str
    proposal_sha256: str
    copy_sha256: str
    post_run_copy_sha256: str | None
    test_paths: tuple[str, ...]
    exit_code: int | None
    stdout: str
    stderr: str
    output_truncated: bool
    duration_ms: int
    network_isolation: str
    result_file: str | None
    error_code: str | None = None


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _redact(value: str) -> str:
    for pattern in REDACT:
        value = pattern.sub("[REDACTED]", value)
    return value


def _safe_test_path(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 180 or "\\" in value or value.startswith("/"):
        raise IsolatedCopyRunnerError("test_path_invalid")
    path = PurePosixPath(value)
    if path.as_posix() != value or any(p in {"", ".", ".."} for p in path.parts):
        raise IsolatedCopyRunnerError("test_path_escape")
    if len(path.parts) < 2 or path.parts[0] != "tests" or path.suffix.casefold() != ".py":
        raise IsolatedCopyRunnerError("test_path_not_allowlisted")
    return value


def _resolve_no_symlink_components(value: str | Path) -> Path:
    raw = Path(value).expanduser()
    if not raw.is_absolute():
        raw = Path.cwd() / raw
    cursor = Path(raw.anchor)
    for part in raw.parts[1:]:
        cursor = cursor / part
        if cursor.is_symlink():
            raise IsolatedCopyRunnerError("path_component_symlink")
    try:
        return raw.resolve(strict=True)
    except (OSError, RuntimeError):
        raise IsolatedCopyRunnerError("path_resolution_failed") from None


def _regular_file(root: Path, relative: str) -> Path:
    candidate = root
    for part in PurePosixPath(relative).parts:
        candidate = candidate / part
        if candidate.is_symlink():
            raise IsolatedCopyRunnerError("copy_contains_symlink")
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        raise IsolatedCopyRunnerError("copy_path_escape_or_missing") from None
    info = resolved.stat()
    if not stat.S_ISREG(info.st_mode):
        raise IsolatedCopyRunnerError("copy_path_not_regular")
    if info.st_nlink != 1:
        raise IsolatedCopyRunnerError("copy_file_hardlink_denied")
    return resolved


class IsolatedCopyTestRunner:
    """Only runs a closed pytest argv inside verified Linux namespaces."""

    def __init__(self, *, timeout_seconds: int = 120, output_limit: int = MAX_OUTPUT) -> None:
        self.timeout_seconds = max(5, min(int(timeout_seconds), 300))
        self.output_limit = max(2048, min(int(output_limit), MAX_OUTPUT))

    def _load_copy(
        self,
        evidence_directory: str | Path,
        test_paths: Sequence[str],
        expected_proposal_sha256: str,
        expected_file_sha256: dict[str, str],
        expected_source_root: str | Path,
        expected_destination: str | Path,
    ):
        evidence_raw = Path(evidence_directory).expanduser()
        if evidence_raw.is_symlink() or not evidence_raw.is_dir():
            raise IsolatedCopyRunnerError("evidence_directory_invalid")
        evidence = _resolve_no_symlink_components(evidence_raw)
        manifest_path = evidence / "manifest.json"
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise IsolatedCopyRunnerError("applied_manifest_missing")
        raw = manifest_path.read_bytes()
        if len(raw) > MAX_MANIFEST:
            raise IsolatedCopyRunnerError("manifest_too_large")
        manifest = json.loads(raw.decode("utf-8"))
        if not isinstance(manifest, dict) or manifest.get("schema_version") != 1 or manifest.get("status") != "APPLIED":
            raise IsolatedCopyRunnerError("copy_not_successfully_applied")
        proposal_sha = manifest.get("proposal_sha256")
        hashes = manifest.get("final_sha256")
        source_value, copy_value = manifest.get("source_root"), manifest.get("destination")
        if (
            not isinstance(proposal_sha, str) or not SHA.fullmatch(proposal_sha)
            or not isinstance(expected_proposal_sha256, str)
            or not SHA.fullmatch(expected_proposal_sha256)
            or proposal_sha != expected_proposal_sha256
        ):
            raise IsolatedCopyRunnerError("proposal_digest_mismatch")
        if not isinstance(hashes, dict) or not hashes or not isinstance(source_value, str) or not isinstance(copy_value, str):
            raise IsolatedCopyRunnerError("applied_manifest_incomplete")
        source_raw, copy_raw = Path(source_value), Path(copy_value)
        source = _resolve_no_symlink_components(source_raw)
        copy = _resolve_no_symlink_components(copy_raw)
        trusted_source = _resolve_no_symlink_components(expected_source_root)
        trusted_copy = _resolve_no_symlink_components(expected_destination)
        if source != trusted_source or copy != trusted_copy:
            raise IsolatedCopyRunnerError("manifest_path_not_bound_to_apply_result")
        if not source.is_dir() or not copy.is_dir() or source == copy:
            raise IsolatedCopyRunnerError("copy_or_original_invalid")
        identity = manifest.get("destination_identity")
        copy_stat = copy.stat()
        if (
            not isinstance(identity, dict)
            or identity.get("device") != copy_stat.st_dev
            or identity.get("inode") != copy_stat.st_ino
        ):
            raise IsolatedCopyRunnerError("copy_directory_identity_mismatch")
        if manifest.get("approval_consumed") is not True or not isinstance(manifest.get("approval_id"), str) or not manifest.get("approval_id"):
            raise IsolatedCopyRunnerError("applied_approval_proof_missing")
        try:
            evidence.relative_to(source)
            raise IsolatedCopyRunnerError("evidence_inside_original_checkout")
        except ValueError:
            pass
        try:
            source.relative_to(evidence)
            raise IsolatedCopyRunnerError("original_checkout_inside_evidence")
        except ValueError:
            pass
        try:
            copy.relative_to(source)
            raise IsolatedCopyRunnerError("copy_inside_original_checkout")
        except ValueError:
            pass
        try:
            source.relative_to(copy)
            raise IsolatedCopyRunnerError("original_checkout_inside_copy")
        except ValueError:
            pass
        try:
            copy.relative_to(evidence)
            raise IsolatedCopyRunnerError("copy_inside_evidence")
        except ValueError:
            pass
        try:
            evidence.relative_to(copy)
            raise IsolatedCopyRunnerError("evidence_inside_copy")
        except ValueError:
            pass
        normalized: dict[str, str] = {}
        for relative, digest in hashes.items():
            if not isinstance(relative, str) or not isinstance(digest, str) or not SHA.fullmatch(digest):
                raise IsolatedCopyRunnerError("manifest_file_hash_invalid")
            relative_path = PurePosixPath(relative)
            if (
                not relative or "\\" in relative or relative.startswith("/")
                or relative_path.as_posix() != relative
                or any(part in {"", ".", ".."} for part in relative_path.parts)
            ):
                raise IsolatedCopyRunnerError("manifest_file_path_invalid")
            normalized[relative] = digest
        file_records = manifest.get("files")
        if not isinstance(file_records, dict) or set(file_records) != set(normalized):
            raise IsolatedCopyRunnerError("applied_file_records_mismatch")
        backup_root = evidence / "backup"
        if backup_root.is_symlink() or not backup_root.is_dir():
            raise IsolatedCopyRunnerError("complete_backup_missing")
        backup_paths: set[str] = set()
        for directory, dirnames, filenames in os.walk(backup_root, followlinks=False):
            base = Path(directory)
            if any((base / name).is_symlink() for name in dirnames + filenames):
                raise IsolatedCopyRunnerError("backup_contains_symlink")
            backup_paths.update((base / name).relative_to(backup_root).as_posix() for name in filenames)
        if backup_paths != set(normalized):
            raise IsolatedCopyRunnerError("backup_file_set_mismatch")
        for relative, expected_after in normalized.items():
            record = file_records.get(relative)
            if not isinstance(record, dict) or record.get("backup_complete") is not True:
                raise IsolatedCopyRunnerError("backup_incomplete")
            before_sha = record.get("before_sha256")
            if (
                not isinstance(before_sha, str) or not SHA.fullmatch(before_sha)
                or record.get("after_sha256") != expected_after
                or record.get("backup") != "backup/" + relative
            ):
                raise IsolatedCopyRunnerError("applied_file_record_invalid")
            backup_file = _regular_file(evidence, "backup/" + relative)
            source_file = _regular_file(source, relative)
            if _sha(backup_file.read_bytes()) != before_sha:
                raise IsolatedCopyRunnerError("backup_sha256_mismatch")
            if _sha(source_file.read_bytes()) != before_sha:
                raise IsolatedCopyRunnerError("original_checkout_changed")
        actual: set[str] = set()
        for directory, dirnames, filenames in os.walk(copy, followlinks=False):
            base = Path(directory)
            if any((base / name).is_symlink() for name in dirnames + filenames):
                raise IsolatedCopyRunnerError("copy_contains_symlink")
            actual.update((base / name).relative_to(copy).as_posix() for name in filenames)
        if actual != set(normalized):
            raise IsolatedCopyRunnerError("copy_file_set_mismatch")
        for relative, expected in normalized.items():
            if _sha(_regular_file(copy, relative).read_bytes()) != expected:
                raise IsolatedCopyRunnerError("copy_sha256_mismatch")
        if not isinstance(expected_file_sha256, dict) or not expected_file_sha256:
            raise IsolatedCopyRunnerError("trusted_apply_hashes_missing")
        trusted_hashes = dict(expected_file_sha256)
        if trusted_hashes != normalized:
            raise IsolatedCopyRunnerError("manifest_not_bound_to_apply_result")
        selected = tuple(sorted({_safe_test_path(p) for p in test_paths}))
        if not selected or len(selected) > 12 or len(selected) != len(test_paths):
            raise IsolatedCopyRunnerError("test_path_set_invalid")
        if any(p not in normalized for p in selected):
            raise IsolatedCopyRunnerError("test_path_not_in_applied_copy_manifest")
        copy_sha = _sha(_canonical(dict(sorted(normalized.items()))))
        return evidence, copy, source, proposal_sha, normalized, selected, copy_sha

    @staticmethod
    def _is_relative_to(path: Path, parent: Path) -> bool:
        try:
            path.relative_to(parent)
            return True
        except ValueError:
            return False

    @staticmethod
    def _trusted_bwrap() -> str | None:
        candidate = shutil.which("bwrap")
        if not candidate:
            return None
        try:
            path = Path(candidate).resolve(strict=True)
            info = path.stat()
        except (OSError, RuntimeError):
            return None
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_mode & 0o022
            or not os.access(path, os.X_OK)
        ):
            return None
        return str(path)

    def _create_mountpoint(self, evidence: Path, copy: Path, source: Path) -> Path:
        base = Path("/var/tmp")
        if base.is_symlink() or not base.is_dir() or not os.access(base, os.W_OK):
            raise IsolatedCopyRunnerError("network_isolation_unavailable")
        try:
            mountpoint = Path(tempfile.mkdtemp(prefix="dgm-isolated-copy-", dir=str(base)))
            mountpoint = _resolve_no_symlink_components(mountpoint)
        except (OSError, IsolatedCopyRunnerError):
            raise IsolatedCopyRunnerError("network_isolation_unavailable") from None
        protected = (
            Path("/home"), Path("/root"), Path("/run"), Path("/etc/ssh"),
            Path("/etc/ssl/private"), Path("/var/lib"), Path("/mnt"),
            Path("/media"), Path("/srv"), Path("/tmp"), Path.home(),
        )
        if any(self._is_relative_to(mountpoint, root) for root in protected) or any(
            self._is_relative_to(mountpoint, root) or self._is_relative_to(root, mountpoint)
            for root in (evidence, copy, source)
        ):
            try:
                mountpoint.rmdir()
            except OSError:
                pass
            raise IsolatedCopyRunnerError("network_isolation_unavailable")
        return mountpoint

    def _sandbox_prefix(
        self,
        bwrap: str,
        copy: Path,
        source: Path,
        mountpoint: Path,
        parent_inode: int,
        evidence: Path | None = None,
        user_namespace_fallback: bool = False,
    ) -> list[str]:
        command = [
            bwrap, "--die-with-parent", "--new-session", "--unshare-net", "--unshare-pid",
        ]
        if user_namespace_fallback:
            # Some hosts (containers without CAP_NET_ADMIN in the initial
            # namespace) cannot configure loopback for a plain net namespace;
            # a user namespace makes the same net/pid/mount isolation usable.
            command.extend(["--unshare-user", "--uid", "0", "--gid", "0"])
        command.extend(["--ro-bind", "/", "/"])
        protected_paths = (
            Path("/tmp"), Path("/home"), Path("/root"), Path("/run"),
            Path("/var/tmp"), Path("/var/log"), Path("/var/cache"),
            Path("/var/lib"), Path("/mnt"), Path("/media"), Path("/srv"),
            Path("/sys"), Path("/etc/ssh"), Path("/etc/ssl/private"),
            Path.home(),
        )
        mounted_roots: list[Path] = []
        for protected in dict.fromkeys(protected_paths):
            if any(self._is_relative_to(protected, parent) for parent in mounted_roots):
                continue
            if protected.exists() and protected.is_dir():
                command.extend(["--tmpfs", str(protected)])
                mounted_roots.append(protected)
        for secret_file in (Path("/etc/shadow"), Path("/etc/gshadow")):
            if secret_file.exists():
                command.extend(["--ro-bind", "/dev/null", str(secret_file)])
        # Bind the applied copy at the mountpoint only after masking, so a
        # copy/evidence/original below a masked root stays reachable solely
        # through this bind, never through its host path.
        command.extend(["--bind", str(copy), str(mountpoint)])
        # The interpreter may live in a venv below a masked root (e.g. HOME);
        # re-bind only that prefix read-only so pytest remains importable
        # without unmasking the rest of the home directory.
        for prefix in dict.fromkeys((Path(sys.prefix), Path(sys.base_prefix))):
            if prefix != Path("/") and any(
                self._is_relative_to(prefix, root) for root in mounted_roots
            ) and prefix.is_dir():
                command.extend(["--ro-bind", str(prefix), str(prefix)])
        for hidden in (source, evidence):
            if hidden is not None and not any(
                self._is_relative_to(hidden, root) for root in mounted_roots
            ) and hidden != mountpoint and not self._is_relative_to(mountpoint, hidden):
                command.extend(["--tmpfs", str(hidden)])
        command.extend(["--chdir", str(mountpoint), "--dir", "/tmp/dgm-test-home"])
        if user_namespace_fallback:
            # Mounting a fresh /proc is denied on hosts whose /proc carries
            # masked overmounts; mask it entirely instead of exposing the
            # host process table, and let BOOTSTRAP verify without /proc.
            command.extend(["--tmpfs", "/proc"])
        else:
            command.extend(["--proc", "/proc"])
        command.extend([
            "--dev", "/dev", "--clearenv",
            "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
            "--setenv", "HOME", "/tmp/dgm-test-home",
            "--setenv", "TMPDIR", "/tmp", "--setenv", "TEMP", "/tmp", "--setenv", "TMP", "/tmp",
            "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            "--setenv", "PYTHONNOUSERSITE", "1",
            "--setenv", "PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1",
            "--setenv", "PYTEST_ADDOPTS", "", "--",
            sys.executable, "-I", "-c", BOOTSTRAP, str(parent_inode),
        ])
        return command

    def _probe_network(self, prefix: list[str]) -> bool:
        try:
            result = subprocess.run(
                [*prefix, "probe"], shell=False, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12,
                check=False, start_new_session=True, env={"PATH": "/usr/local/bin:/usr/bin:/bin"},
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    def _capture(self, command: list[str], copy: Path):
        process = subprocess.Popen(
            command, shell=False, cwd=copy, env={"PATH": "/usr/local/bin:/usr/bin:/bin"},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True, close_fds=True,
        )
        out, err = bytearray(), bytearray()
        limit = self.output_limit // 2

        def drain(stream, buffer):
            while True:
                chunk = stream.read1(8192)
                if not chunk:
                    break
                remaining = limit - len(buffer)
                if remaining > 0:
                    buffer.extend(chunk[:remaining])

        readers = [
            threading.Thread(target=drain, args=(process.stdout, out), daemon=True),
            threading.Thread(target=drain, args=(process.stderr, err), daemon=True),
        ]
        for reader in readers:
            reader.start()
        started, timed_out = time.monotonic(), False
        try:
            process.wait(timeout=self.timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for reader in readers:
            reader.join(timeout=3)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()
        duration = int((time.monotonic() - started) * 1000)
        stdout, stderr = _redact(out.decode("utf-8", "replace")), _redact(err.decode("utf-8", "replace"))
        truncated = len(out) >= limit or len(err) >= limit
        if len(stdout) > limit or len(stderr) > limit:
            truncated = True
            stdout, stderr = stdout[:limit], stderr[:limit]
        if timed_out:
            stderr = (stderr + "\n[pytest timeout; process group terminated]")[-limit:]
        return (124 if timed_out else int(process.returncode or 0), stdout, stderr, truncated, duration)

    @staticmethod
    def _persist(
        evidence: Path, result: IsolatedTestRunResult,
        filename: str = "test-run-result.json",
    ) -> str:
        if (
            not isinstance(filename, str) or Path(filename).name != filename
            or not filename.startswith("test-run-result") or not filename.endswith(".json")
        ):
            raise IsolatedCopyRunnerError("test_result_filename_invalid")
        target = evidence / filename
        if target.exists() or target.is_symlink():
            raise IsolatedCopyRunnerError("test_result_already_exists")
        payload = _canonical(asdict(result)) + b"\n"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(target, flags, 0o600)
        try:
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            os.close(fd)
        if os.name == "posix":
            fd = os.open(evidence, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        return str(target)

    @staticmethod
    def _post_run_sha(copy: Path, hashes: dict[str, str]) -> str | None:
        try:
            actual: set[str] = set()
            for directory, dirnames, filenames in os.walk(copy, followlinks=False):
                base = Path(directory)
                if any((base / name).is_symlink() for name in dirnames + filenames):
                    return None
                actual.update((base / name).relative_to(copy).as_posix() for name in filenames)
            if actual != set(hashes):
                return None
            current = {p: _sha(_regular_file(copy, p).read_bytes()) for p in hashes}
        except (OSError, IsolatedCopyRunnerError):
            return None
        return _sha(_canonical(dict(sorted(current.items()))))

    def run(
        self,
        evidence_directory: str | Path,
        test_paths: Sequence[str],
        *,
        expected_proposal_sha256: str,
        expected_file_sha256: dict[str, str],
        expected_source_root: str | Path,
        expected_destination: str | Path,
        result_filename: str = "test-run-result.json",
    ) -> IsolatedTestRunResult:
        """Run only against hashes supplied from the in-memory apply result."""
        if (
            not isinstance(result_filename, str) or Path(result_filename).name != result_filename
            or not result_filename.startswith("test-run-result") or not result_filename.endswith(".json")
        ):
            raise IsolatedCopyRunnerError("test_result_filename_invalid")
        started = time.monotonic()
        evidence = None
        mountpoint = None
        proposal_sha = copy_sha = ""
        selected: tuple[str, ...] = ()
        try:
            evidence, copy, source, proposal_sha, hashes, selected, copy_sha = self._load_copy(
                evidence_directory, test_paths, expected_proposal_sha256, expected_file_sha256,
                expected_source_root, expected_destination,
            )
            target_result = evidence / result_filename
            if target_result.exists() or target_result.is_symlink():
                raise IsolatedCopyRunnerError("test_result_already_exists")
            if sys.platform != "linux":
                raise IsolatedCopyRunnerError("network_isolation_unavailable")
            bwrap = self._trusted_bwrap()
            if not bwrap:
                raise IsolatedCopyRunnerError("network_isolation_unavailable")
            parent_inode = os.stat("/proc/self/ns/net").st_ino
            mountpoint = self._create_mountpoint(evidence, copy, source)
            prefix = self._sandbox_prefix(
                bwrap, copy, source, mountpoint, parent_inode, evidence
            )
            isolation_label = "linux_bwrap_net_pid_mount_namespaces_verified"
            if not self._probe_network(prefix):
                prefix = self._sandbox_prefix(
                    bwrap, copy, source, mountpoint, parent_inode, evidence,
                    user_namespace_fallback=True,
                )
                if not self._probe_network(prefix):
                    raise IsolatedCopyRunnerError("network_isolation_unavailable")
                isolation_label = (
                    "linux_bwrap_user_net_pid_mount_namespaces_verified"
                )
            pytest_args = ["-m", "pytest", "-q", "-c", "/dev/null", "-p", "no:cacheprovider", "--disable-warnings", *selected]
            command = [*prefix, "exec", str(self.timeout_seconds + 2), str(16 * 1024 * 1024), "32", sys.executable, *pytest_args]
            code, stdout, stderr, truncated, duration = self._capture(command, copy)
            status = "timed_out" if code == 124 else ("runner_error" if code == 125 else ("passed" if code == 0 else "failed"))
            error_code = "resource_limits_unavailable" if code == 125 else None
            result = IsolatedTestRunResult(
                status, proposal_sha, copy_sha, self._post_run_sha(copy, hashes),
                selected, code, _redact(stdout), _redact(stderr), truncated,
                duration, isolation_label, None, error_code,
            )
        except IsolatedCopyRunnerError as exc:
            code = str(exc)
            status = "network_isolation_unavailable" if code == "network_isolation_unavailable" else "refused"
            result = IsolatedTestRunResult(
                status, proposal_sha, copy_sha, None, selected, None, "", "", False,
                int((time.monotonic() - started) * 1000), "not_proven", None, code,
            )
        except (OSError, TypeError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
            result = IsolatedTestRunResult(
                "runner_error", proposal_sha, copy_sha, None, selected, None, "", "", False,
                int((time.monotonic() - started) * 1000), "not_proven", None, "runner_validation_or_io_error",
            )
        except Exception:
            result = IsolatedTestRunResult(
                "runner_error", proposal_sha, copy_sha, None, selected, None, "", "", False,
                int((time.monotonic() - started) * 1000), "not_proven", None, "runner_unexpected_error",
            )
        if mountpoint is not None:
            try:
                mountpoint.rmdir()
            except OSError:
                if result.error_code is None:
                    result = IsolatedTestRunResult(
                        result.status, result.proposal_sha256, result.copy_sha256,
                        result.post_run_copy_sha256, result.test_paths, result.exit_code,
                        result.stdout, result.stderr, result.output_truncated,
                        result.duration_ms, result.network_isolation, None,
                        "mountpoint_cleanup_failed",
                    )
        if evidence is not None:
            try:
                path = str(evidence / result_filename)
                result = IsolatedTestRunResult(
                    result.status, result.proposal_sha256, result.copy_sha256,
                    result.post_run_copy_sha256, result.test_paths, result.exit_code,
                    result.stdout, result.stderr, result.output_truncated,
                    result.duration_ms, result.network_isolation, path, result.error_code,
                )
                self._persist(evidence, result, result_filename)
            except (OSError, IsolatedCopyRunnerError):
                result = IsolatedTestRunResult(
                    result.status, result.proposal_sha256, result.copy_sha256,
                    result.post_run_copy_sha256, result.test_paths, result.exit_code,
                    result.stdout, result.stderr, result.output_truncated,
                    result.duration_ms, result.network_isolation, None,
                    result.error_code or "result_persistence_failed",
                )
        return result
