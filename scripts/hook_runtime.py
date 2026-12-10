#!/usr/bin/env python3
"""
ApexEngine v4.0 Shared Runtime Foundation (hook_runtime.py)
Provides:
- Hybrid in-process + OS advisory file locking (Windows msvcrt + POSIX fcntl)
- Atomic UTF-8 LF writes with Windows WinError 5/32 exponential backoff
- Safe non-project / scratch / Desktop workspace filtering
- Freshness-bound Workspace Dirty Digest & .context/.gate_stamp.json verifier
- Per-conversationId runtime state store for Antigravity hooks
Zero external dependencies: Python 3.8+ standard library only.
"""

import os
import time
import json
import hashlib
import tempfile
import threading
import contextlib
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

_THREAD_LOCKS: Dict[str, threading.RLock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()

PROJECT_MARKERS = (
    ".context",
    ".git",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "pom.xml",
    "build.gradle",
    "Makefile",
    "tsconfig.json",
    "CMakeLists.txt",
)


def _get_thread_lock(canonical_key: str) -> threading.RLock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(canonical_key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[canonical_key] = lock
        return lock


def _try_os_lock(fd: int, unlock: bool = False) -> bool:
    """Attempts non-blocking advisory byte-range lock/unlock on file descriptor."""
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            mode = msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK
            msvcrt.locking(fd, mode, 1)
        else:
            import fcntl

            op = fcntl.LOCK_UN if unlock else (fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, op)
        return True
    except OSError:
        return False


@contextlib.contextmanager
def file_lock(lock_path: str, timeout: float = 5.0) -> Iterator[None]:
    """Cross-thread and cross-process advisory file lock context manager."""
    abs_lock = os.path.abspath(lock_path)
    canon = os.path.normcase(abs_lock)
    t_lock = _get_thread_lock(canon)
    os.makedirs(os.path.dirname(abs_lock), exist_ok=True)

    with t_lock:
        fd = os.open(abs_lock, os.O_CREAT | os.O_RDWR)
        acquired = False
        try:
            deadline = time.monotonic() + timeout
            while not _try_os_lock(fd, unlock=False):
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for lock: {abs_lock}")
                time.sleep(0.015)
            acquired = True
            yield
        finally:
            if acquired:
                _try_os_lock(fd, unlock=True)
            os.close(fd)


def atomic_write_text(dest_path: str, content: str) -> None:
    """Writes UTF-8 LF-normalized text atomically with Windows replace retry."""
    abs_dest = os.path.abspath(dest_path)
    dest_dir = os.path.dirname(abs_dest)
    os.makedirs(dest_dir, exist_ok=True)
    lf_bytes = content.replace("\r\n", "\n").encode("utf-8")

    fd, tmp_path = tempfile.mkstemp(prefix=".apex_tmp_", dir=dest_dir)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(lf_bytes)
            f.flush()
            os.fsync(f.fileno())
        _replace_with_retry(tmp_path, abs_dest)
    except BaseException:
        if os.path.exists(tmp_path):
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
        raise


def _replace_with_retry(src_path: str, dst_path: str, attempts: int = 5) -> None:
    """Retries os.replace with exponential backoff on Windows sharing violations."""
    delay = 0.02
    for idx in range(attempts):
        try:
            os.replace(src_path, dst_path)
            return
        except PermissionError:
            if idx == attempts - 1:
                raise
            time.sleep(delay)
            delay *= 2


def run_hidden(cmd: List[str], cwd: Optional[str] = None, timeout: int = 5) -> subprocess.CompletedProcess:
    """Runs a subprocess without flashing Windows console windows."""
    kwargs: Dict[str, Any] = {
        "cwd": cwd,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return subprocess.run(cmd, **kwargs)


def _norm_path(path_str: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path_str)))


def _is_inside_dir(child: str, parent: str) -> bool:
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:
        return False


def _is_non_project_location(norm_cand: str, payload: Dict[str, Any]) -> bool:
    """Checks non-project directories (Home, Desktop, Temp, .gemini, artifacts, plugin root)."""
    home = _norm_path(str(Path.home()))
    skip_exact = {
        home,
        _norm_path(os.path.join(home, "Desktop")),
        _norm_path(os.path.join(home, "Downloads")),
        _norm_path(os.path.join(home, "Documents")),
        _norm_path(tempfile.gettempdir()),
    }
    if norm_cand in skip_exact or norm_cand == _norm_path(os.path.splitdrive(norm_cand)[0] + os.sep):
        return True

    gemini_dir = _norm_path(os.path.join(home, ".gemini"))
    if _is_inside_dir(norm_cand, gemini_dir):
        return True

    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir and _is_inside_dir(norm_cand, _norm_path(art_dir)):
        return True

    plugin_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _is_inside_dir(norm_cand, _norm_path(plugin_root)) and norm_cand != _norm_path(plugin_root):
        return True
    return False


def resolve_project_root(payload: Dict[str, Any], plugin_root: Optional[str] = None) -> Optional[str]:
    """Resolves canonical workspace root, or None if non-project / Q&A / excluded."""
    if not isinstance(payload, dict):
        return None
    ws = payload.get("workspacePaths") or payload.get("workspace_paths") or []
    candidate = ws[0] if isinstance(ws, list) and ws else payload.get("cwd")
    if not isinstance(candidate, str) or not candidate.strip() or not os.path.isdir(candidate):
        return None

    abs_cand = os.path.realpath(os.path.abspath(candidate))
    norm_cand = os.path.normcase(abs_cand)
    if _is_non_project_location(norm_cand, payload):
        return None
    if plugin_root and _is_inside_dir(norm_cand, _norm_path(plugin_root)):
        return None
    if os.path.isfile(os.path.join(abs_cand, ".context", ".apexignore")):
        return None

    has_marker = any(os.path.exists(os.path.join(abs_cand, m)) for m in PROJECT_MARKERS)
    return abs_cand if has_marker else None


def compute_dirty_digest(project_root: str, tracked_files: Optional[List[str]] = None) -> str:
    """Computes SHA-256 fingerprint over git status and tracked code file metadata."""
    hasher = hashlib.sha256()
    if os.path.isdir(os.path.join(project_root, ".git")):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc = run_hidden(["git", "status", "--porcelain", "-uall"], cwd=project_root, timeout=4)
            if proc.returncode == 0:
                lines = [ln for ln in proc.stdout.splitlines() if ".context/" not in ln and ".context\\" not in ln]
                hasher.update("\n".join(sorted(lines)).encode("utf-8"))

    for rel in sorted(set(tracked_files or [])):
        clean_rel = rel.replace("\\", "/")
        if clean_rel.startswith(".context/"):
            continue
        full = os.path.join(project_root, clean_rel)
        if os.path.isfile(full):
            st = os.stat(full)
            hasher.update(f"{clean_rel}:{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8"))
        else:
            hasher.update(f"{clean_rel}:MISSING\n".encode("utf-8"))
    return hasher.hexdigest()


def _stamp_checksum(data: Dict[str, Any]) -> str:
    body = {k: v for k, v in data.items() if k != "checksum"}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()


def write_gate_stamp(project_root: str, digest: str, cmd: str = "gate") -> str:
    """Writes signed .context/.gate_stamp.json recording latest verified dirty digest."""
    ctx_dir = os.path.join(project_root, ".context")
    os.makedirs(ctx_dir, exist_ok=True)
    stamp_path = os.path.join(ctx_dir, ".gate_stamp.json")
    payload = {
        "verified_digest": digest,
        "command": cmd[:160],
        "timestamp": int(time.time()),
    }
    payload["checksum"] = _stamp_checksum(payload)
    with file_lock(os.path.join(ctx_dir, ".apex.lock")):
        atomic_write_text(stamp_path, json.dumps(payload, indent=2) + "\n")
    return stamp_path


def is_gate_stamp_fresh(project_root: str, current_digest: str) -> bool:
    """Returns True iff .gate_stamp.json exists, checksum verifies, and digest matches."""
    stamp_path = os.path.join(project_root, ".context", ".gate_stamp.json")
    if not os.path.isfile(stamp_path):
        return False
    try:
        data = json.loads(Path(stamp_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if data.get("checksum") != _stamp_checksum(data):
        return False
    return data.get("verified_digest") == current_digest


def conv_state_path(payload: Dict[str, Any]) -> str:
    """Returns out-of-repo file path storing runtime state scoped to conversationId."""
    conv_id = str(payload.get("conversationId") or payload.get("conversation_id") or "default")
    key = hashlib.sha256(conv_id.encode("utf-8")).hexdigest()[:16]
    base = os.environ.get("PLUGIN_DATA")
    if not base:
        art = payload.get("artifactDirectoryPath")
        base = os.path.join(art, "scratch") if isinstance(art, str) and art else tempfile.gettempdir()
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, f"apex_conv_{key}.json")


def _default_conv_state() -> Dict[str, Any]:
    return {
        "edited_code_files": [],
        "edited_test_files": [],
        "verified_digest": None,
        "verified_cmd": None,
        "last_injected_state_sha": None,
        "last_injected_steps": -100,
        "last_seen_steps": 0,
        "pending_alerts": [],
        "stop_continue_count": 0,
    }


def load_conv_state(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Loads per-conversation runtime state safely with defaults."""
    path = conv_state_path(payload)
    if not os.path.isfile(path):
        return _default_conv_state()
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            merged = _default_conv_state()
            merged.update(raw)
            return merged
    except (OSError, json.JSONDecodeError):
        return _default_conv_state()
    return _default_conv_state()


def save_conv_state(payload: Dict[str, Any], state: Dict[str, Any]) -> None:
    """Persists per-conversation runtime state atomically under lock."""
    path = conv_state_path(payload)
    lock = path + ".lock"
    with file_lock(lock):
        atomic_write_text(path, json.dumps(state, indent=2) + "\n")
