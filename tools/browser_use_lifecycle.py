"""Explicit lifecycle ownership for isolated Browser Use harness sessions.

Only a task that owns an isolated private browser receives a lease. Shared/default
and explicit persistent sessions never enter this registry. Failed releases retain
ownership in memory and leave a small on-disk receipt so a worker loss cannot look
like a confirmed shutdown.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import socket
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

_IPC_TIMEOUT_S = 2.0
_SHUTDOWN_EXIT_TIMEOUT_S = 6.0
_MAX_SHUTDOWN_ATTEMPTS = 3
_SHUTDOWN_RETRY_DELAY_S = 0.1
_RECEIPT_NAME = "hermes-task-release.json"


@dataclass
class _TaskSessionLease:
    task_id: str
    session: str
    runtime_dir: Path
    active_calls: int = 0
    release_requested: bool = False
    finishing: bool = False
    shutdown_attempts: int = 0
    last_shutdown_error: Optional[str] = None
    # PIDs of daemons this lease asked to shut down; ownership is kept until each is verified gone.
    observed_pids: set = field(default_factory=set)


_lock = threading.RLock()
_leases: dict[tuple[str, str], _TaskSessionLease] = {}
_session_owners: dict[str, str] = {}


_SUN_PATH_MAX = 103  # macOS sun_path is 104 bytes with the NUL; Linux allows 107


def _endpoint_name_bytes(session: str) -> int:
    """Longest ``bu-<BU_NAME>.sock`` the harness can bind for this session: the hybrid sidecar
    prefixes the session with ``_local_``, and a daemon name is at most 64 characters."""
    return len("bu-.sock") + min(64, len(os.fsencode("_local_" + session)))


def _fits_socket_limit(directory: Path, session: str) -> bool:
    # The harness resolves the runtime dir before binding, so measure the real path.
    return len(os.fsencode(os.path.realpath(str(directory)))) + 1 + _endpoint_name_bytes(session) <= _SUN_PATH_MAX


def _runtime_dir(task_id: str, session: str) -> Path:
    digest = hashlib.sha256(f"{task_id}\0{session}".encode()).hexdigest()
    home_path = Path(get_hermes_home()) / "cache" / "browser-use" / "task-runtime" / digest[:24]
    # AF_UNIX has a short pathname limit and the harness binds ``<runtime dir>/bu-<BU_NAME>.sock``,
    # so a profile home is usually too deep. Fall back to a short per-user directory.
    # Windows: the harness serves over loopback TCP, so there is no socket path budget.
    if os.name == "nt" or _fits_socket_limit(home_path, session):
        return home_path
    base = Path("/tmp") if os.path.isdir("/tmp") else Path(tempfile.gettempdir())
    candidate = base / f"hbu-{os.getuid()}" / digest[:16]
    if not _fits_socket_limit(candidate, session):
        candidate = base / f"hbu-{os.getuid()}" / digest[:8]
    return candidate  # if even this is too long, the harness names the limit in its own error


def _is_private_dir(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    import stat as _stat
    return _stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def _endpoints(lease: _TaskSessionLease) -> list[tuple[Path, Path]]:
    """``(pid record, socket)`` of every harness daemon in the task's private runtime dir.

    The vendor harness names them ``bu-<BU_NAME>.*`` (older harnesses used bare ``bu.*`` in an
    isolated runtime dir). A task that used both the plain and the hybrid-sidecar route owns two
    daemons. A runtime dir that cannot be listed is NOT treated as empty: the error propagates,
    so ownership is retained."""
    stems = set()
    try:
        entries = list(lease.runtime_dir.iterdir())
    except FileNotFoundError:
        return []  # the runtime dir was never created: no daemon was started
    for entry in entries:
        name = entry.name
        if name.endswith((".pid", ".sock")) and (name.startswith("bu-") or name in ("bu.pid", "bu.sock")):
            stems.add(name.rsplit(".", 1)[0])
    return [(lease.runtime_dir / f"{stem}.pid", lease.runtime_dir / f"{stem}.sock") for stem in sorted(stems)]


def _read_pid(pid_path: Path) -> int:
    """PID from the harness record: JSON ``{"pid": ..., "started": ...}`` or a bare integer."""
    raw = pid_path.read_text(encoding="utf-8").strip()
    try:
        value = json.loads(raw)
    except ValueError:
        value = raw.split()[0] if raw.split() else ""
    if isinstance(value, dict):
        value = value.get("pid")
    try:
        pid = int(value)
    except (TypeError, ValueError):
        raise RuntimeError("Browser Use harness pid record is invalid") from None
    if pid <= 0:
        raise RuntimeError("Browser Use harness pid record is invalid")
    return pid


def _receipt_path(lease: _TaskSessionLease) -> Path:
    return lease.runtime_dir / _RECEIPT_NAME


def _write_release_receipt(lease: _TaskSessionLease, state: str, error: Optional[str] = None) -> None:
    """Persist release evidence without changing any vendor IPC artifact."""
    try:
        endpoints = _endpoints(lease)
    except OSError:
        endpoints = []
    payload = {
        "state": state,
        "task_id": lease.task_id,
        "session": lease.session,
        "attempts": lease.shutdown_attempts,
        "error": error,
        "recorded_at": time.time(),
        "pid_path": str(endpoints[0][0]) if endpoints else None,
        "socket_path": str(endpoints[0][1]) if endpoints else None,
        "endpoints": [[str(pid), str(sock)] for pid, sock in endpoints],
    }
    try:
        lease.runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        destination = _receipt_path(lease)
        temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
    except OSError as exc:
        logger.warning("Could not persist Browser Use task release receipt for %s: %s", lease.session, exc)


def _clear_release_receipt(lease: _TaskSessionLease) -> None:
    try:
        _receipt_path(lease).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not clear Browser Use task release receipt for %s: %s", lease.session, exc)


def acquire_task_session(task_id: Optional[str], session: str) -> tuple[Optional[_TaskSessionLease], Optional[str]]:
    """Acquire one in-process task lease, refusing concurrent cross-task reuse."""
    if not task_id:
        return None, "task-scoped Browser Use sessions require a task_id"
    if not session:
        return None, "task-scoped Browser Use sessions require a non-empty session name"

    key = (str(task_id), session)
    with _lock:
        owner = _session_owners.get(session)
        if owner is not None and owner != key[0]:
            return None, f"Browser Use session {session!r} is active in another task; use a distinct session name"
        lease = _leases.get(key)
        if lease is None:
            runtime_dir = _runtime_dir(*key)
            try:
                if runtime_dir.parent.name.startswith("hbu-"):
                    parent = runtime_dir.parent
                    parent.mkdir(mode=0o700, exist_ok=True)
                    info = os.lstat(parent)
                    if info.st_uid == os.getuid() and not parent.is_symlink() and info.st_mode & 0o077:
                        os.chmod(parent, 0o700)  # our own directory left open by an older build
                runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                if runtime_dir.is_symlink() or not runtime_dir.is_dir():
                    return None, "task Browser Use runtime directory is not a safe directory"
                if runtime_dir.parent.name.startswith("hbu-") and not (
                        _is_private_dir(runtime_dir.parent) and _is_private_dir(runtime_dir)):
                    return None, "task Browser Use runtime directory is not private to this user"
            except OSError as exc:
                return None, f"could not prepare task Browser Use runtime: {exc}"
            lease = _TaskSessionLease(task_id=key[0], session=session, runtime_dir=runtime_dir)
            _leases[key] = lease
            _session_owners[session] = key[0]
        if lease.release_requested:
            return None, f"Browser Use task session {session!r} is closing"
        lease.active_calls += 1
        return lease, None


def release_call(lease: Optional[_TaskSessionLease]) -> None:
    """Mark one CLI invocation complete and finish a requested release after the last call."""
    if lease is None:
        return
    with _lock:
        lease.active_calls = max(0, lease.active_calls - 1)
    _finish_lease(lease)


def release_task_sessions(task_id: Optional[str]) -> None:
    """Request release of every task-owned lease for ``task_id``.

    Active CLI calls are never interrupted. Failed shutdown retains the lease and
    owner mapping; a bounded subsequent finalizer invocation can retry it. Persistent
    and shared/default sessions have no lease and are deliberately invisible here.
    """
    if not task_id:
        return
    with _lock:
        leases = [lease for lease in _leases.values() if lease.task_id == str(task_id)]
        for lease in leases:
            lease.release_requested = True
    for lease in leases:
        _finish_lease(lease)


def _ipc(socket_path: Path, request: dict, timeout_s: float = _IPC_TIMEOUT_S) -> dict:
    if socket_path.is_symlink() or not socket_path.exists():
        raise RuntimeError(f"Browser Use harness socket unavailable: {socket_path}")
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout_s)
    try:
        client.connect(str(socket_path))
        client.sendall((json.dumps(request) + "\n").encode("utf-8"))
        received = b""
        while not received.endswith(b"\n"):
            chunk = client.recv(65536)
            if not chunk:
                break
            received += chunk
    finally:
        client.close()
    response = json.loads(received or b"{}")
    if not isinstance(response, dict):
        raise RuntimeError("Browser Use harness returned a non-object IPC response")
    return response


def _pid_is_alive(pid: int) -> bool:
    """Check liveness without signaling; reap only an already-exited test child."""
    # A test-owned child can be a zombie between its vendor cleanup and its
    # parent reaping it. Reap only if it is our child; production daemons are
    # detached and ``waitpid`` raises ChildProcessError, then signal 0 remains
    # the non-mutating liveness check.
    try:
        reaped, _status = os.waitpid(pid, os.WNOHANG)
        if reaped == pid:
            return False
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_for_daemon_exit(lease: _TaskSessionLease, expected_pid: int, pid_path: Path, socket_path: Path) -> None:
    """Require the vendor daemon to remove its endpoint, pid record, and process."""
    deadline = time.monotonic() + _SHUTDOWN_EXIT_TIMEOUT_S
    while time.monotonic() < deadline:
        if not socket_path.exists() and not pid_path.exists() and not _pid_is_alive(expected_pid):
            return
        time.sleep(0.05)
    live = []
    if socket_path.exists():
        live.append("socket")
    if pid_path.exists():
        live.append("pid record")
    if _pid_is_alive(expected_pid):
        live.append(f"process {expected_pid}")
    raise RuntimeError("Browser Use harness acknowledged shutdown but did not exit (" + ", ".join(live or ["unknown state"]) + ")")


def _shutdown(lease: _TaskSessionLease) -> None:
    """Use only vendor IPC. Never signal a process, scan runtimes, or remove vendor files."""
    failures = []
    # Try every daemon: one that keeps failing must not stop its siblings from being shut down.
    for pid_path, socket_path in _endpoints(lease):
        try:
            _shutdown_daemon(lease, pid_path, socket_path)
        except Exception as exc:
            failures.append(f"{pid_path.stem}: {exc}")
    # A daemon may remove its endpoint files and still be running. Its PID was recorded before the
    # shutdown request, so the lease is not released until that process is verified gone.
    lease.observed_pids = {pid for pid in lease.observed_pids if _pid_is_alive(pid)}
    if lease.observed_pids:
        failures.append("process still running: " + ", ".join(str(pid) for pid in sorted(lease.observed_pids)))
    if failures:
        raise RuntimeError("; ".join(failures))


def _shutdown_daemon(lease: _TaskSessionLease, pid_path: Path, socket_path: Path) -> None:
    # A socket is evidence that something may still own the isolated runtime.
    # Never drop a lease merely because the PID record vanished or was replaced
    # by a symlink: that would make an unverified daemon look released.
    if pid_path.is_symlink():
        if socket_path.exists():
            raise RuntimeError("Browser Use harness runtime is ambiguous: socket exists but pid record is a symlink")
        return
    if not pid_path.exists():
        if socket_path.exists():
            raise RuntimeError("Browser Use harness runtime is ambiguous: socket exists but pid record is missing")
        return  # This daemon already exited.
    expected_pid = _read_pid(pid_path)
    pong = _ipc(socket_path, {"meta": "ping"})
    if pong.get("pong") is not True or pong.get("pid") != expected_pid:
        raise RuntimeError("Browser Use harness did not prove PID identity")
    lease.observed_pids.add(expected_pid)
    response = _ipc(socket_path, {"meta": "shutdown"}, timeout_s=5.0)
    if response.get("ok") is not True:
        raise RuntimeError(f"Browser Use harness rejected shutdown: {response.get('error') or response}")
    _wait_for_daemon_exit(lease, expected_pid, pid_path, socket_path)


def _finish_lease(lease: _TaskSessionLease) -> None:
    """Release via vendor IPC, retrying a bounded number of failed attempts.

    ``run_conversation`` releases only once, when a turn completed, failed,
    was cancelled, or timed out. Retrying here, rather than waiting for an
    unrelated second finalizer call, gives a failed release a real opportunity
    to recover while retaining ownership throughout.
    """
    while True:
        with _lock:
            key = (lease.task_id, lease.session)
            if (_leases.get(key) is not lease or not lease.release_requested or lease.active_calls
                    or lease.finishing):
                return
            if lease.shutdown_attempts >= _MAX_SHUTDOWN_ATTEMPTS:
                _write_release_receipt(lease, "failed", lease.last_shutdown_error or "retry budget exhausted")
                return
            lease.finishing = True
            lease.shutdown_attempts += 1
            _write_release_receipt(lease, "releasing")
        try:
            _shutdown(lease)
        except Exception as exc:
            error = str(exc)
            with _lock:
                lease.finishing = False
                lease.last_shutdown_error = error
                retries_remain = lease.shutdown_attempts < _MAX_SHUTDOWN_ATTEMPTS
            _write_release_receipt(lease, "failed", error)
            logger.warning("Task-owned Browser Use session %s shutdown attempt %s/%s was not confirmed: %s",
                           lease.session, lease.shutdown_attempts, _MAX_SHUTDOWN_ATTEMPTS, error)
            if not retries_remain:
                return
            time.sleep(_SHUTDOWN_RETRY_DELAY_S)
            continue

        with _lock:
            if _leases.get(key) is lease:
                _leases.pop(key, None)
                if _session_owners.get(lease.session) == lease.task_id:
                    _session_owners.pop(lease.session, None)
            lease.finishing = False
        _clear_release_receipt(lease)
        return


def reset_task_session_leases_for_tests() -> None:
    """Test-only reset. Production teardown must call ``release_task_sessions``."""
    with _lock:
        _leases.clear()
        _session_owners.clear()
