"""Transactional patch application to a new, non-Git isolated copy.

The original checkout is read-only. This module never invokes Git, imports
proposal code, executes project code, creates a worktree, or commits/pushes.
It accepts the immutable proposal data object produced by #439 and consumes
a #440 approval only after every source and diff binding has been revalidated.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping

from core.execution_fabric.content_addressed_approval_store import (
    ContentAddressedApprovalStore,
    PatchApprovalError,
)

_MAX_DIFF_BYTES = 65_536
_MAX_FILES = 10
_MAX_FILE_BYTES = 65_536
_MAX_TOTAL_BYTES = 262_144
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$")
_DIFF_PATH = re.compile(r"^diff --git a/([^\s]+) b/([^\s]+)$")
_INDEX = re.compile(r"^index [0-9a-fA-F]+\.\.[0-9a-fA-F]+(?: (\d{6}))?$")
_SECRET = re.compile(
    r"(?i)[\"']?\b(api[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|secret|client[_-]?secret)[\"']?\s*[:=]\s*[\"']?[^\"\s]{6,}"
    r"|\bAuthorization\s*:\s*(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{10,}"
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|github_pat_[A-Za-z0-9_]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|AIza[0-9A-Za-z_-]{20,}|sk-[A-Za-z0-9_-]{20,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
_PROTECTED_PARTS = {
    ".git", ".ssh", "secret", "secrets", "credential", "credentials",
    "token", "tokens", "private", "certificates",
}
_MARKER_NAME = ".dgm-transaction-marker.json"
_PROTECTED_NAMES = {
    ".env", ".env.local", ".env.production", "credentials.json",
    "secrets.json", "id_rsa", "id_ed25519", _MARKER_NAME,
}
_BINARY_SUFFIXES = {
    ".exe", ".dll", ".so", ".dylib", ".bin", ".dat", ".db", ".sqlite",
    ".sqlite3", ".zip", ".7z", ".gz", ".png", ".jpg", ".jpeg", ".gif",
    ".webp", ".ico", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt",
    ".pptx", ".woff", ".woff2", ".ttf", ".otf", ".mp3", ".mp4", ".wav",
    ".pyc", ".pyd", ".class", ".jar", ".pem", ".key", ".p12", ".pfx",
}


class TransactionalPatchError(RuntimeError):
    """A validation, approval, copy, apply or rollback failure."""


class PatchValidationError(TransactionalPatchError):
    """The proposal or source files do not satisfy the strict patch contract."""


class PatchCopyError(TransactionalPatchError):
    """The isolated copy could not be created or verified."""


class SimulatedProcessInterruption(BaseException):
    """Test-only hard-crash seam; leaves APPLYING state for explicit recovery."""


@dataclass(frozen=True)
class PatchApplyResult:
    status: str
    approval_id: str
    approval_consumed: bool
    destination: str | None
    evidence_directory: str | None
    changed_files: tuple[str, ...]
    before_sha256: dict[str, str]
    after_sha256: dict[str, str]
    error_code: str | None = None
    rollback_verified: bool | None = None


@dataclass(frozen=True)
class _Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    old_lines: tuple[str, ...]
    new_lines: tuple[str, ...]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _safe_relative(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 240:
        raise PatchValidationError("invalid_relative_path")
    if "\\" in value or value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise PatchValidationError("absolute_or_platform_path")
    path = PurePosixPath(value)
    if not path.parts or path.as_posix() != value or any(part in {"", ".", ".."} for part in path.parts):
        raise PatchValidationError("path_traversal_or_noncanonical")
    if any(part.casefold() in _PROTECTED_PARTS for part in path.parts):
        raise PatchValidationError("protected_path")
    name = path.name.casefold()
    if name in _PROTECTED_NAMES or name.startswith(".env") or path.suffix.casefold() in _BINARY_SUFFIXES:
        raise PatchValidationError("credential_or_binary_path")
    return path.as_posix()


def _resolve_directory_no_symlinks(value: str | Path, *, strict: bool = True) -> Path:
    raw = Path(value).expanduser()
    if not raw.is_absolute():
        raw = Path.cwd() / raw
    cursor = Path(raw.anchor)
    for part in raw.parts[1:]:
        cursor = cursor / part
        if cursor.is_symlink():
            raise PatchValidationError("symlink_directory_component")
    try:
        resolved = raw.resolve(strict=strict)
    except (OSError, RuntimeError):
        raise PatchValidationError("directory_resolution_failed") from None
    return resolved


def _assert_no_symlink_components(root: Path, relative: str) -> Path:
    candidate = root
    for part in PurePosixPath(relative).parts:
        candidate = candidate / part
        try:
            if candidate.is_symlink():
                raise PatchValidationError("symlink_path")
        except OSError:
            raise PatchValidationError("path_inspection_failed") from None
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        raise PatchValidationError("path_escape_or_missing") from None
    info = resolved.stat()
    if not stat.S_ISREG(info.st_mode):
        raise PatchValidationError("non_regular_file")
    return resolved


def _read_safe_source(root: Path, relative: str) -> bytes:
    path = _assert_no_symlink_components(root, relative)
    try:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_FILE_BYTES + 1)
    except OSError:
        raise PatchValidationError("source_read_failed") from None
    if len(raw) > _MAX_FILE_BYTES:
        raise PatchValidationError("source_file_too_large")
    if b"\x00" in raw or path.suffix.casefold() in _BINARY_SUFFIXES:
        raise PatchValidationError("binary_source")
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise PatchValidationError("non_utf8_source")
    if _SECRET.search(decoded):
        raise PatchValidationError("secret_like_source")
    return raw


def _proposal_dict(proposal: object) -> dict[str, Any]:
    if hasattr(proposal, "to_dict") and callable(getattr(proposal, "to_dict")):
        value = proposal.to_dict()
    elif hasattr(proposal, "__dataclass_fields__"):
        value = asdict(proposal)
    elif isinstance(proposal, Mapping):
        value = dict(proposal)
    else:
        raise PatchValidationError("proposal_shape_invalid")
    if not isinstance(value, dict):
        raise PatchValidationError("proposal_shape_invalid")
    return value


def _validate_hunk_lines(lines: list[str], cursor: int) -> tuple[list[_Hunk], int]:
    hunks: list[_Hunk] = []
    i = cursor
    previous_old_end = -1
    previous_new_end = -1
    cumulative_delta = 0
    while i < len(lines):
        match = _HUNK.fullmatch(lines[i])
        if not match:
            raise PatchValidationError("unexpected_diff_metadata_or_trailing_content")
        old_start = int(match.group(1))
        old_count = int(match.group(2) or 1)
        new_start = int(match.group(3))
        new_count = int(match.group(4) or 1)
        old_index = old_start - 1 if old_count else old_start
        new_index = new_start - 1 if new_count else new_start
        if old_index < 0 or old_index < previous_old_end or new_index < 0 or new_index < previous_new_end:
            raise PatchValidationError("overlapping_or_invalid_hunk_order")
        if new_index != old_index + cumulative_delta:
            raise PatchValidationError("hunk_coordinate_mismatch")
        i += 1
        old_lines: list[str] = []
        new_lines: list[str] = []
        seen_old = seen_new = 0
        while seen_old < old_count or seen_new < new_count:
            if i >= len(lines):
                raise PatchValidationError("truncated_hunk")
            line = lines[i]
            i += 1
            if line == r"\ No newline at end of file":
                raise PatchValidationError("no_newline_marker_not_supported")
            if not line or line[0] not in " +-":
                raise PatchValidationError("malformed_hunk_line")
            payload = line[1:] + "\n"
            if line[0] in " -":
                old_lines.append(payload)
                seen_old += 1
            if line[0] in " +":
                new_lines.append(payload)
                seen_new += 1
            if seen_old > old_count or seen_new > new_count:
                raise PatchValidationError("hunk_count_overflow")
        if old_count != len(old_lines) or new_count != len(new_lines):
            raise PatchValidationError("hunk_count_mismatch")
        hunks.append(_Hunk(old_start, old_count, new_start, new_count, tuple(old_lines), tuple(new_lines)))
        previous_old_end = old_index + old_count
        previous_new_end = new_index + new_count
        cumulative_delta += new_count - old_count
    if not hunks:
        raise PatchValidationError("diff_without_hunks")
    return hunks, i


def _parse_diff(
    diff: object, allowed: set[str]
) -> tuple[dict[str, list[_Hunk]], dict[str, int]]:
    if not isinstance(diff, str) or not diff:
        raise PatchValidationError("diff_missing")
    encoded = diff.encode("utf-8")
    if len(encoded) > _MAX_DIFF_BYTES or b"\x00" in encoded:
        raise PatchValidationError("diff_size_or_binary")
    if _SECRET.search(diff):
        raise PatchValidationError("secret_like_diff")
    lines = diff.splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith("diff --git ")]
    if not starts or starts[0] != 0:
        raise PatchValidationError("diff_header_invalid")
    starts.append(len(lines))
    parsed: dict[str, list[_Hunk]] = {}
    index_modes: dict[str, int] = {}
    for start, end in zip(starts, starts[1:]):
        section = lines[start:end]
        if len(section) < 5:
            raise PatchValidationError("diff_section_truncated")
        match = _DIFF_PATH.fullmatch(section[0])
        if not match:
            raise PatchValidationError("diff_path_header_invalid")
        old_path = _safe_relative(match.group(1))
        new_path = _safe_relative(match.group(2))
        if old_path != new_path or old_path not in allowed or old_path in parsed:
            raise PatchValidationError("diff_path_outside_exact_allowlist")
        i = 1
        if i < len(section) and section[i].startswith("index "):
            index_match = _INDEX.fullmatch(section[i])
            if not index_match:
                raise PatchValidationError("diff_index_invalid")
            if index_match.group(1):
                index_modes[old_path] = int(index_match.group(1), 8)
            i += 1
        if i + 1 >= len(section) or section[i] != f"--- a/{old_path}" or section[i + 1] != f"+++ b/{new_path}":
            raise PatchValidationError("existing_file_modification_only")
        i += 2
        hunks, consumed = _validate_hunk_lines(section, i)
        if consumed != len(section):
            raise PatchValidationError("diff_trailing_data")
        parsed[old_path] = hunks
    if not parsed or not set(parsed).issubset(allowed):
        raise PatchValidationError("diff_must_modify_only_proposal_file_set")
    return parsed, index_modes


def _apply_hunks(original: bytes, hunks: list[_Hunk]) -> bytes:
    try:
        text = original.decode("utf-8")
    except UnicodeDecodeError:
        raise PatchValidationError("source_non_utf8") from None
    if text and not text.endswith("\n"):
        raise PatchValidationError("source_without_final_newline_not_supported")
    source_lines = text.splitlines(keepends=True)
    output: list[str] = []
    cursor = 0
    for hunk in hunks:
        old_index = hunk.old_start - 1 if hunk.old_count else hunk.old_start
        if old_index < cursor or old_index > len(source_lines):
            raise PatchValidationError("hunk_source_position_invalid")
        output.extend(source_lines[cursor:old_index])
        actual = source_lines[old_index:old_index + hunk.old_count]
        if actual != list(hunk.old_lines):
            raise PatchValidationError("hunk_context_does_not_match_source")
        output.extend(hunk.new_lines)
        cursor = old_index + hunk.old_count
    output.extend(source_lines[cursor:])
    result = "".join(output).encode("utf-8")
    if b"\x00" in result or _SECRET.search(result.decode("utf-8")):
        raise PatchValidationError("patched_output_binary_or_secret_like")
    if len(result) > _MAX_FILE_BYTES:
        raise PatchValidationError("patched_file_too_large")
    return result


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        # Open the directory with backup semantics and flush its metadata.
        # If the filesystem/Windows API refuses this, fail closed; do not
        # silently claim a durable transaction.
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel32.CreateFileW
        create_file.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        create_file.restype = wintypes.HANDLE
        flush_buffers = kernel32.FlushFileBuffers
        flush_buffers.argtypes = [wintypes.HANDLE]
        flush_buffers.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        handle = create_file(
            str(path), 0x80000000, 0x00000001 | 0x00000002 | 0x00000004,
            None, 3, 0x02000000, None,
        )
        invalid = ctypes.c_void_p(-1).value
        if handle == invalid:
            raise OSError(ctypes.get_last_error(), "directory handle open failed", str(path))
        try:
            if not flush_buffers(handle):
                raise OSError(ctypes.get_last_error(), "directory metadata flush failed", str(path))
        finally:
            close_handle(handle)
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_new_file(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.exists() or path.is_symlink():
        raise PatchCopyError("target_already_exists_or_symlink")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, mode)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        os.close(descriptor)
    _fsync_directory(path.parent)


def _atomic_replace(path: Path, data: bytes, mode: int = 0o600) -> None:
    if path.is_symlink() or not path.is_file():
        raise PatchCopyError("rollback_or_apply_target_not_regular")
    temporary = path.with_name(path.name + ".dgm-tmp-" + uuid.uuid4().hex)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(temporary, flags, 0o600)
    try:
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(descriptor, mode)
            with os.fdopen(descriptor, "wb", closefd=False) as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            os.close(descriptor)
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    except BaseException:
        try:
            if temporary.exists() and not temporary.is_symlink():
                temporary.unlink()
                _fsync_directory(path.parent)
        except OSError:
            pass
        raise

def _write_manifest(directory: Path, manifest: dict[str, Any]) -> None:
    payload = _canonical(manifest) + b"\n"
    temporary = directory / "manifest.json.tmp"
    final = directory / "manifest.json"
    if temporary.exists() or temporary.is_symlink():
        raise PatchCopyError("manifest_temporary_exists")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(temporary, flags, 0o600)
    try:
        try:
            with os.fdopen(descriptor, "wb", closefd=False) as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            os.close(descriptor)
        os.replace(temporary, final)
        _fsync_directory(directory)
    except BaseException:
        try:
            if temporary.exists() and not temporary.is_symlink():
                temporary.unlink()
                _fsync_directory(directory)
        except OSError:
            pass
        raise

def _write_marker(destination: Path, approval_id: str, proposal_sha: str) -> None:
    """Bind the isolated copy to this transaction.

    Recovery only writes to a directory carrying this marker, so a tampered
    manifest cannot redirect rollback writes to an unrelated directory that
    the applier never created (planting the marker would require write
    access to that directory in the first place).
    """
    payload = _canonical(
        {"approval_id": approval_id, "proposal_sha256": proposal_sha}
    ) + b"\n"
    _write_new_file(destination / _MARKER_NAME, payload, 0o600)


def _marker_matches(destination: Path, manifest: dict[str, Any]) -> bool:
    marker = destination / _MARKER_NAME
    try:
        if marker.is_symlink() or not marker.is_file():
            return False
        raw = marker.read_bytes()
        if len(raw) > 4096:
            return False
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    return (
        isinstance(value, dict)
        and value.get("approval_id") == manifest.get("approval_id")
        and value.get("proposal_sha256") == manifest.get("proposal_sha256")
    )


def _remove_marker(destination: Path) -> None:
    try:
        marker = destination / _MARKER_NAME
        if marker.is_file() and not marker.is_symlink():
            marker.unlink()
            _fsync_directory(destination)
    except OSError:
        pass


def _safe_new_directory(path: Path) -> None:
    if path.exists() or path.is_symlink():
        raise PatchCopyError("copy_or_evidence_already_exists")
    parent = path.parent.resolve(strict=True)
    if path.parent.is_symlink() or not parent.is_dir():
        raise PatchCopyError("copy_parent_invalid")
    path.mkdir(mode=0o700)
    _fsync_directory(parent)


class TransactionalIsolatedPatchApplier:
    """Apply validated existing-file hunks only to a brand-new plain directory."""

    @staticmethod
    def context_sha256(
        *, project_id: str, repository_id: str, source_sha256: Mapping[str, str]
    ) -> str:
        """Canonical context digest expected in the #440 approval record."""
        normalized = {
            _safe_relative(path): _validate_sha(digest)
            for path, digest in source_sha256.items()
        }
        payload = {
            "project_id": project_id,
            "repository_id": repository_id,
            "source_sha256": dict(sorted(normalized.items())),
        }
        return _sha(_canonical(payload))

    def apply(
        self,
        *,
        approval_store: ContentAddressedApprovalStore,
        approval_id: str,
        principal: Mapping[str, object],
        proposal: object,
        project_id: str,
        repository_id: str,
        source_root: str | Path,
        allowed_paths: list[str] | tuple[str, ...] | set[str],
        project_allowlist: Mapping[str, Mapping[str, Any]],
        destination: str | Path,
        evidence_directory: str | Path,
        fault_hook: Callable[[str, str | None], None] | None = None,
    ) -> PatchApplyResult:
        """Validate first, consume once, back up, then apply to isolated copy.

        fault_hook is a deterministic failure-injection seam for tests only.
        Any failure after consumption returns approval_consumed_apply_failed;
        the consumed approval is never made reusable.
        """
        consumed = False
        destination_path: Path | None = None
        evidence_path: Path | None = None
        before: dict[str, str] = {}
        after: dict[str, str] = {}
        changed: tuple[str, ...] = ()
        manifest: dict[str, Any] | None = None

        def inject(stage: str, path: str | None = None) -> None:
            if fault_hook is not None:
                fault_hook(stage, path)

        try:
            data = _proposal_dict(proposal)
            if data.get("status") != "proposed" or data.get("read_only") is not True or data.get("applied") is not False:
                raise PatchValidationError("proposal_not_applicable")
            if data.get("project_id") != project_id or data.get("repository_id") != repository_id:
                raise PatchValidationError("proposal_project_or_repository_mismatch")
            diff = data.get("diff")
            proposal_sha = _sha(diff.encode("utf-8")) if isinstance(diff, str) else ""
            if not _SHA256.fullmatch(proposal_sha) or data.get("proposal_sha256") != proposal_sha:
                raise PatchValidationError("proposal_sha256_mismatch")
            raw_hashes = data.get("source_sha256")
            if not isinstance(raw_hashes, Mapping) or not raw_hashes:
                raise PatchValidationError("proposal_source_hashes_missing")
            expected_hashes = {
                _safe_relative(path): _validate_sha(digest)
                for path, digest in raw_hashes.items()
            }
            if len(expected_hashes) > _MAX_FILES:
                raise PatchValidationError("too_many_proposal_files")
            selected = [_safe_relative(path) for path in allowed_paths]
            supplied_allowlist = set(selected)
            if len(supplied_allowlist) != len(selected) or set(expected_hashes) != supplied_allowlist:
                raise PatchValidationError("proposal_paths_not_exactly_allowlisted")
            if sum(len(path.encode("utf-8")) for path in expected_hashes) > 4096:
                raise PatchValidationError("path_budget_exceeded")
            if not isinstance(project_allowlist, Mapping):
                raise PatchValidationError("host_project_allowlist_required")
            project_config = project_allowlist.get(project_id)
            if not isinstance(project_config, Mapping):
                raise PatchValidationError("project_not_in_host_allowlist")
            if project_config.get("repository_id") != repository_id:
                raise PatchValidationError("repository_id_not_in_host_allowlist")
            configured_root = project_config.get("repo_root")
            configured_files = project_config.get("files")
            if not isinstance(configured_root, (str, Path)) or not isinstance(configured_files, (list, tuple, set)):
                raise PatchValidationError("host_project_allowlist_incomplete")
            source = _resolve_directory_no_symlinks(source_root, strict=True)
            allowed_by_host = {_safe_relative(path) for path in configured_files}
            if not set(expected_hashes).issubset(allowed_by_host):
                raise PatchValidationError("proposal_paths_exceed_host_allowlist")
            configured_source = _resolve_directory_no_symlinks(configured_root, strict=True)
            if configured_source != source or not source.is_dir():
                raise PatchValidationError("source_root_not_host_allowlisted")

            total_bytes = 0
            source_bytes: dict[str, bytes] = {}
            for relative, expected in sorted(expected_hashes.items()):
                raw = _read_safe_source(source, relative)
                total_bytes += len(raw)
                if total_bytes > _MAX_TOTAL_BYTES:
                    raise PatchValidationError("source_context_too_large")
                actual = _sha(raw)
                if actual != expected:
                    raise PatchValidationError("source_base_sha256_mismatch")
                source_bytes[relative] = raw
                before[relative] = actual
            base_sha = _sha(_canonical(dict(sorted(expected_hashes.items()))))
            if data.get("base_sha256") != base_sha:
                raise PatchValidationError("proposal_base_sha256_mismatch")
            context_sha = self.context_sha256(
                project_id=project_id, repository_id=repository_id,
                source_sha256=expected_hashes,
            )
            parsed, index_modes = _parse_diff(diff, set(expected_hashes))
            patched: dict[str, bytes] = {
                path: _apply_hunks(source_bytes[path], hunks)
                for path, hunks in parsed.items()
            }
            changed_paths = set(patched)
            after = {
                path: _sha(patched[path]) if path in patched else before[path]
                for path in source_bytes
            }
            if any(before[path] == after[path] for path in changed_paths):
                raise PatchValidationError("proposal_contains_noop_file_change")

            destination_path = Path(destination).expanduser()
            evidence_path = Path(evidence_directory).expanduser()
            destination_parent = _resolve_directory_no_symlinks(destination_path.parent, strict=True)
            evidence_parent = _resolve_directory_no_symlinks(evidence_path.parent, strict=True)
            destination_path = destination_parent / destination_path.name
            evidence_path = evidence_parent / evidence_path.name
            for candidate in (destination_path, evidence_path):
                if candidate.is_symlink() or candidate.exists():
                    raise PatchCopyError("copy_or_evidence_already_exists")
            try:
                destination_resolved = destination_path
                evidence_resolved = evidence_path
                if destination_resolved == evidence_resolved:
                    raise PatchCopyError("copy_and_evidence_paths_collide")
                destination_resolved.relative_to(source)
                raise PatchCopyError("destination_inside_original_checkout")
            except ValueError:
                pass
            try:
                evidence_resolved.relative_to(source)
                raise PatchCopyError("evidence_inside_original_checkout")
            except ValueError:
                pass
            try:
                destination_resolved.relative_to(evidence_resolved)
                raise PatchCopyError("destination_nested_in_evidence")
            except ValueError:
                pass
            try:
                evidence_resolved.relative_to(destination_resolved)
                raise PatchCopyError("evidence_nested_in_destination")
            except ValueError:
                pass

            modes = {
                path: stat.S_IMODE(_assert_no_symlink_components(source, path).stat().st_mode)
                for path in expected_hashes
            }
            if any(mode & 0o7000 for mode in modes.values()):
                raise PatchValidationError("special_permission_bits_denied")
            # Git records only the executable bit in the index mode; a diff
            # whose index mode disagrees with the source executable bit is a
            # mode change, which this applier never performs.
            for path, index_mode in index_modes.items():
                if bool(index_mode & 0o111) != bool(modes[path] & 0o111):
                    raise PatchValidationError("diff_mode_change_denied")

            # Re-read immediately before consuming; stale base must consume nothing.
            for relative, expected in expected_hashes.items():
                if _sha(_read_safe_source(source, relative)) != expected:
                    raise PatchValidationError("source_changed_before_approval_consumption")

            consumed_approval = approval_store.consume(
                approval_id,
                principal=principal,
                proposal_sha256=proposal_sha,
                base_sha256=base_sha,
                context_sha256=context_sha,
                project_id=project_id,
                repository_identity=repository_id,
            )
            if consumed_approval.status != "CONSUMED":
                raise PatchApprovalError("approval_not_consumed")
            consumed = True

            _safe_new_directory(evidence_path)
            manifest = {
                "schema_version": 1,
                "status": "APPROVAL_CONSUMED",
                "approval_id": approval_id,
                "approval_consumed": True,
                "proposal_sha256": proposal_sha,
                "base_sha256": base_sha,
                "context_sha256": context_sha,
                "project_id": project_id,
                "repository_id": repository_id,
                "destination": str(destination_path),
                "source_root": str(source),
                "files": {
                    path: {
                        "backup": "backup/" + path,
                        "before_sha256": before[path],
                        "after_sha256": after[path],
                        "mode": modes[path],
                        "backup_complete": False,
                        "applied": False,
                    }
                    for path in sorted(expected_hashes)
                },
                "rollback": {"attempted": False, "verified": None},
                "error_code": None,
            }
            _write_manifest(evidence_path, manifest)
            inject("after_approval_consumed", None)

            backup_root = evidence_path / "backup"
            backup_root.mkdir(mode=0o700)
            _fsync_directory(evidence_path)
            manifest["status"] = "BACKING_UP"
            _write_manifest(evidence_path, manifest)

            # Full backup is durable before the first copy/apply write.
            for relative in sorted(source_bytes):
                backup_path = backup_root.joinpath(*PurePosixPath(relative).parts)
                backup_path.parent.mkdir(parents=True, exist_ok=True)
                _write_new_file(backup_path, source_bytes[relative], 0o600)
                manifest["files"][relative]["backup_complete"] = True
                _write_manifest(evidence_path, manifest)
                inject("after_backup_file", relative)
            for relative, expected in expected_hashes.items():
                if _sha(_read_safe_source(source, relative)) != expected:
                    raise PatchValidationError("source_changed_after_backup")

            _write_new_file(evidence_path / "proposal.diff", diff.encode("utf-8"), 0o600)
            _safe_new_directory(destination_path)
            _write_marker(destination_path, approval_id, proposal_sha)
            destination_stat = destination_path.stat()
            manifest["destination_identity"] = {
                "device": int(destination_stat.st_dev),
                "inode": int(destination_stat.st_ino),
            }
            manifest["status"] = "COPYING"
            _write_manifest(evidence_path, manifest)
            for relative in sorted(source_bytes):
                copy_path = destination_path.joinpath(*PurePosixPath(relative).parts)
                copy_path.parent.mkdir(parents=True, exist_ok=True)
                _write_new_file(copy_path, source_bytes[relative], modes[relative])
                inject("after_copy_file", relative)
            for relative in source_bytes:
                copied = destination_path.joinpath(*PurePosixPath(relative).parts)
                if _sha(copied.read_bytes()) != before[relative]:
                    raise PatchCopyError("initial_copy_hash_mismatch")

            # The write-ahead APPLYING manifest is durable before any patch write.
            manifest["status"] = "APPLYING"
            _write_manifest(evidence_path, manifest)
            inject("before_first_patch_write", None)
            for relative in sorted(patched):
                target = destination_path.joinpath(*PurePosixPath(relative).parts)
                if target.is_symlink() or not target.is_file():
                    raise PatchCopyError("apply_target_not_regular")
                if _sha(target.read_bytes()) != before[relative]:
                    raise PatchCopyError("copy_changed_before_patch")
                _atomic_replace(target, patched[relative], modes[relative])
                changed = tuple(sorted(set(changed) | {relative}))
                manifest["files"][relative]["applied"] = True
                _write_manifest(evidence_path, manifest)
                inject("after_patch_file", relative)

            for relative in sorted(patched):
                target = destination_path.joinpath(*PurePosixPath(relative).parts)
                if target.is_symlink() or _sha(target.read_bytes()) != after[relative]:
                    raise PatchCopyError("final_copy_hash_mismatch")
            for relative, expected in expected_hashes.items():
                if _sha(_read_safe_source(source, relative)) != expected:
                    raise PatchCopyError("original_checkout_changed_during_apply")

            manifest["status"] = "APPLIED"
            manifest["final_sha256"] = after
            manifest["changed_files"] = sorted(changed_paths)
            _write_manifest(evidence_path, manifest)
            _remove_marker(destination_path)
            changed = tuple(sorted(changed_paths))
            return PatchApplyResult(
                "applied_to_isolated_copy", approval_id, True,
                str(destination_path), str(evidence_path), changed,
                before, after, None, None,
            )
        except BaseException as exc:
            code = _error_code(exc)
            simulated_interruption = isinstance(exc, SimulatedProcessInterruption)
            rollback_verified: bool | None = None
            if not simulated_interruption and consumed and evidence_path is not None and evidence_path.exists() and destination_path is not None and destination_path.exists():
                try:
                    manifest_path = evidence_path / "manifest.json"
                    if manifest_path.exists():
                        loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
                        if loaded.get("status") in {"APPLYING", "COPYING", "BACKING_UP", "ROLLBACK_FAILED"}:
                            if loaded.get("status") == "APPLYING":
                                rollback_verified = self._rollback(
                                    destination_path, evidence_path, loaded
                                )
                                loaded["status"] = "ROLLED_BACK" if rollback_verified else "ROLLBACK_FAILED"
                                loaded["rollback"] = {"attempted": True, "verified": rollback_verified}
                            else:
                                loaded["status"] = "FAILED_BEFORE_APPLY"
                            loaded["error_code"] = code
                            _write_manifest(evidence_path, loaded)
                except BaseException:
                    rollback_verified = False
            if not simulated_interruption and consumed and evidence_path is not None and evidence_path.exists():
                try:
                    manifest_path = evidence_path / "manifest.json"
                    if manifest_path.exists():
                        loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
                        loaded["error_code"] = code
                        if rollback_verified is True:
                            loaded["status"] = "ROLLED_BACK"
                        elif rollback_verified is False:
                            loaded["status"] = "ROLLBACK_FAILED"
                        elif loaded.get("status") not in {"FAILED_BEFORE_APPLY", "ROLLED_BACK"}:
                            loaded["status"] = "FAILED_BEFORE_APPLY"
                        _write_manifest(evidence_path, loaded)
                except BaseException:
                    pass
            if rollback_verified is True and destination_path is not None:
                _remove_marker(destination_path)
            return PatchApplyResult(
                ("approval_consumed_interrupted_recovery_required" if simulated_interruption else "approval_consumed_apply_failed") if consumed else "rejected_before_consumption",
                approval_id, consumed,
                str(destination_path) if destination_path else None,
                str(evidence_path) if evidence_path else None,
                changed, before, after, code, rollback_verified,
            )

    @staticmethod
    def _rollback(destination: Path, evidence: Path, manifest: dict[str, Any]) -> bool:
        files = manifest.get("files")
        if not isinstance(files, dict) or not files or destination.is_symlink() or not destination.is_dir():
            return False
        identity = manifest.get("destination_identity")
        current_stat = destination.stat()
        if not isinstance(identity, dict) or identity.get("device") != current_stat.st_dev or identity.get("inode") != current_stat.st_ino:
            return False
        if not _marker_matches(destination, manifest):
            return False
        verified = True
        for relative, item in files.items():
            try:
                safe = _safe_relative(relative)
                backup_rel = item.get("backup")
                if backup_rel != "backup/" + safe:
                    return False
                backup = evidence.joinpath(*PurePosixPath(backup_rel).parts)
                target = destination.joinpath(*PurePosixPath(safe).parts)
                if backup.is_symlink() or not backup.is_file() or target.is_symlink() or not target.is_file():
                    return False
                raw = backup.read_bytes()
                if _sha(raw) != item.get("before_sha256"):
                    return False
                current_raw = target.read_bytes()
                if _sha(current_raw) not in {item.get("before_sha256"), item.get("after_sha256")}:
                    return False
                if stat.S_IMODE(target.stat().st_mode) != int(item.get("mode", 0o600)):
                    return False
                for temporary in target.parent.glob(target.name + ".dgm-tmp-*"):
                    if temporary.is_symlink() or not temporary.is_file():
                        return False
                    temporary.unlink()
                _fsync_directory(target.parent)
                _atomic_replace(target, raw, int(item.get("mode", 0o600)))
                if _sha(target.read_bytes()) != item.get("before_sha256"):
                    verified = False
            except BaseException:
                verified = False
        return verified

    @staticmethod
    def recover_interrupted(evidence_directory: str | Path) -> PatchApplyResult:
        """Recover an APPLYING transaction after process interruption.

        Recovery is explicit and only restores the isolated copy from the
        durable pre-write backup. It never opens or writes the original root.
        """
        evidence = Path(evidence_directory).expanduser()
        if evidence.is_symlink() or not evidence.is_dir():
            raise PatchCopyError("evidence_directory_invalid")
        try:
            evidence = _resolve_directory_no_symlinks(evidence, strict=True)
        except PatchValidationError:
            raise PatchCopyError("evidence_directory_symlink_or_invalid") from None
        manifest_path = evidence / "manifest.json"
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise PatchCopyError("manifest_missing_or_symlink")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise PatchCopyError("manifest_corrupt") from None
        if not isinstance(manifest, dict):
            raise PatchCopyError("manifest_shape_invalid")
        status = manifest.get("status")
        if status not in {
            "APPROVAL_CONSUMED", "BACKING_UP", "COPYING",
            "APPLYING", "ROLLBACK_FAILED",
        }:
            raise PatchCopyError("transaction_not_recoverable")
        files = manifest.get("files")
        if (
            not isinstance(manifest.get("destination"), str)
            or not isinstance(manifest.get("source_root"), str)
            or not isinstance(manifest.get("approval_id"), str)
            or not isinstance(files, dict)
            or not files
            or any(
                not isinstance(item, dict)
                or not isinstance(item.get("before_sha256"), str)
                or not isinstance(item.get("after_sha256"), str)
                or not isinstance(item.get("backup"), str)
                for item in files.values()
            )
        ):
            raise PatchCopyError("manifest_shape_invalid")
        destination = Path(manifest["destination"])
        source = Path(manifest["source_root"])
        if source.is_symlink() or destination.is_symlink():
            raise PatchCopyError("recovery_path_symlink")
        # Before APPLYING no patch write has happened and the destination
        # copy may not exist yet; recovery then only closes the journal.
        destination_exists = destination.is_dir()
        if status in {"APPLYING", "ROLLBACK_FAILED"} and not destination_exists:
            raise PatchCopyError("recovery_destination_missing")
        try:
            source = _resolve_directory_no_symlinks(source, strict=True)
            if destination_exists:
                destination = _resolve_directory_no_symlinks(destination, strict=True)
        except PatchValidationError:
            raise PatchCopyError("recovery_path_resolution_failed") from None
        try:
            destination.relative_to(source)
            raise PatchCopyError("destination_inside_original_checkout")
        except ValueError:
            pass
        try:
            evidence.relative_to(source)
            raise PatchCopyError("evidence_inside_original_checkout")
        except ValueError:
            pass
        try:
            destination.relative_to(evidence)
            raise PatchCopyError("destination_nested_in_evidence")
        except ValueError:
            pass
        try:
            evidence.relative_to(destination)
            raise PatchCopyError("evidence_nested_in_destination")
        except ValueError:
            pass
        if status in {"APPLYING", "ROLLBACK_FAILED"}:
            verified = TransactionalIsolatedPatchApplier._rollback(destination, evidence, manifest)
            manifest["status"] = "ROLLED_BACK" if verified else "ROLLBACK_FAILED"
        else:
            # No patch write is permitted before the durable APPLYING state.
            verified = None
            manifest["status"] = "FAILED_BEFORE_APPLY"
        manifest["rollback"] = {
            "attempted": status in {"APPLYING", "ROLLBACK_FAILED"},
            "verified": verified,
        }
        stale_manifest_tmp = evidence / "manifest.json.tmp"
        if stale_manifest_tmp.exists():
            if stale_manifest_tmp.is_symlink() or not stale_manifest_tmp.is_file():
                raise PatchCopyError("stale_manifest_temp_not_regular")
            stale_manifest_tmp.unlink()
            _fsync_directory(evidence)
        _write_manifest(evidence, manifest)
        if verified is True:
            _remove_marker(destination)
        return PatchApplyResult(
            "recovered_rollback" if verified else "rollback_unverified",
            manifest["approval_id"], True, str(destination), str(evidence),
            tuple(sorted(manifest.get("files", {}).keys())),
            {path: item["before_sha256"] for path, item in manifest["files"].items()},
            {}, None if verified is True else ("rollback_hash_mismatch" if verified is False else "interrupted_before_apply"), verified,
        )


def _validate_sha(value: object) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise PatchValidationError("source_sha256_invalid")
    return value


def _error_code(exc: BaseException) -> str:
    if isinstance(exc, PatchApprovalError):
        return "approval_" + type(exc).__name__.casefold()
    if isinstance(exc, TransactionalPatchError):
        return type(exc).__name__.casefold()
    if isinstance(exc, (KeyboardInterrupt, InterruptedError)):
        return "interrupted"
    if isinstance(exc, OSError):
        return "filesystem_error"
    return "unexpected_" + type(exc).__name__.casefold()
