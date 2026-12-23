"""Running generated code with as much isolation as the host allows.

Three levels, best first:

``namespaces``
    Linux, when unprivileged user namespaces are allowed.  The command runs
    through ``unshare`` in its own user, mount, network, PID, IPC and UTS
    namespaces: it has **no network**, sees **only its own processes**, and
    the filesystem is **read-only except the workspace**.  Resource limits
    apply as well.
``limits``
    Other POSIX hosts, and Linux where user namespaces are blocked (the
    default inside Docker).  Resource limits (CPU time, file size, open
    files, no core dumps), its own process group so a timeout kills
    everything it started, and a scrubbed environment.  The code can still
    reach the network and any file the service user can.
``none``
    Windows: a scrubbed environment and a timeout only.

``SANDBOX_MODE`` selects the behaviour: ``auto`` (default) uses the best
level available, ``namespaces`` refuses to run generated code without
namespace isolation, ``limits`` and ``off`` force the weaker levels.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from noesis.logging import get_logger

log = get_logger(__name__)

_INIT = Path(__file__).with_name("sandbox_init.py")
_UNSHARE_FLAGS = ("--user", "--map-root-user", "--net", "--pid", "--fork", "--ipc", "--uts", "--mount", "--mount-proc", "--kill-child")
_DESCRIPTIONS = {
    "namespaces": "no network, own process tree, read-only filesystem outside the workspace, resource limits",
    "namespaces-rw": "no network, own process tree, resource limits (the filesystem could not be made read-only)",
    "limits": "resource limits and a scrubbed environment only: generated code can reach the network and the service user's files",
    "none": "a scrubbed environment and a timeout only",
}


class SandboxUnavailable(RuntimeError):
    """``SANDBOX_MODE=namespaces`` was asked for and this host cannot provide it."""


@dataclass(frozen=True, slots=True)
class SandboxStatus:
    level: str  # namespaces | limits | none
    read_only_fs: bool
    detail: str
    reason: str = ""  # why a better level is not available

    @property
    def isolated(self) -> bool:
        return self.level == "namespaces"


_lock = threading.Lock()
_cached: SandboxStatus | None = None


def _parent_mount_namespace() -> str:
    try:
        return os.readlink("/proc/self/ns/mnt")
    except OSError:
        return ""


def _isolate_command(workspace: Path, cpu_seconds: int, command: list[str]) -> list[str]:
    unshare = shutil.which("unshare") or "unshare"
    return [unshare, *_UNSHARE_FLAGS, "--", sys.executable, "-I", str(_INIT), str(workspace), str(cpu_seconds), "isolate", "--", *command]


def _probe() -> SandboxStatus:
    if os.name != "posix":
        return SandboxStatus("none", False, _DESCRIPTIONS["none"], "not a POSIX system")
    if not sys.platform.startswith("linux") or shutil.which("unshare") is None:
        return SandboxStatus("limits", False, _DESCRIPTIONS["limits"], "Linux namespaces are not available on this system")
    with tempfile.TemporaryDirectory(prefix="noesis-sandbox-probe-") as tmp:
        env = {"PATH": os.environ.get("PATH", ""), "NOESIS_SANDBOX_PROBE": "1", "NOESIS_SANDBOX_PARENT_MNT": _parent_mount_namespace()}
        cmd = _isolate_command(Path(tmp).resolve(), 5, [sys.executable, "-I", "-c", "print('sandbox-ok')"])
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False, env=env, cwd=tmp)
        except (OSError, subprocess.SubprocessError) as exc:
            return SandboxStatus("limits", False, _DESCRIPTIONS["limits"], f"unshare could not run: {exc}"[:200])
    if proc.returncode != 0 or "sandbox-ok" not in proc.stdout:
        why = (proc.stderr.strip().splitlines() or ["unshare failed"])[-1][:200]
        return SandboxStatus("limits", False, _DESCRIPTIONS["limits"], f"user namespaces are not permitted here ({why})")
    read_only = "root_read_only=1" in proc.stdout
    return SandboxStatus("namespaces", read_only, _DESCRIPTIONS["namespaces" if read_only else "namespaces-rw"])


def status(*, refresh: bool = False) -> SandboxStatus:
    """What this host can do (probed once)."""
    global _cached
    with _lock:
        if _cached is None or refresh:
            _cached = _probe()
            log.info("sandbox.probed", level=_cached.level, read_only_fs=_cached.read_only_fs, reason=_cached.reason)
        return _cached


def effective(mode: str = "auto") -> SandboxStatus:
    """The level that will be used under ``mode``; raises when ``namespaces`` is required but missing."""
    best = status()
    mode = (mode or "auto").lower()
    if mode == "namespaces":
        if not best.isolated:
            raise SandboxUnavailable(f"SANDBOX_MODE=namespaces, but namespace isolation is not available: {best.reason}")
        return best
    if mode == "off" or (mode == "limits" and best.level == "none"):
        return SandboxStatus("none", False, _DESCRIPTIONS["none"], "switched off by SANDBOX_MODE" if mode == "off" else best.reason)
    if mode == "limits" and best.level != "limits":
        return SandboxStatus("limits", False, _DESCRIPTIONS["limits"], "limited by SANDBOX_MODE")
    return best


def run(
    command: list[str], *, workspace: Path, env: dict[str, str], timeout: float, mode: str = "auto"
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run ``command`` in ``workspace`` at the level ``mode`` allows.

    Returns the finished process and the level used.  Raises
    ``subprocess.TimeoutExpired`` after ``timeout`` seconds (everything the
    command started is killed) and ``SandboxUnavailable`` when isolation was
    required but is missing.
    """
    level = effective(mode).level
    workspace = workspace.resolve()
    cpu_seconds = int(timeout) + 5
    if level == "none":
        raw = subprocess.run(command, cwd=workspace, env=env, capture_output=True, timeout=timeout, check=False)
        return subprocess.CompletedProcess(command, raw.returncode, _text(raw.stdout), _text(raw.stderr)), level
    scratch = workspace / ".noesis-tmp"  # /tmp is read-only inside the sandbox
    scratch.mkdir(exist_ok=True)
    child_env = {**env, "TMPDIR": str(scratch), "TMP": str(scratch), "TEMP": str(scratch), "NOESIS_SANDBOX_CWD": str(workspace)}
    if level == "namespaces":
        child_env["NOESIS_SANDBOX_PARENT_MNT"] = _parent_mount_namespace()
        argv = _isolate_command(workspace, cpu_seconds, command)
    else:
        argv = [sys.executable, "-I", str(_INIT), str(workspace), str(cpu_seconds), "limits", "--", *command]
    popen = subprocess.Popen(argv, cwd=workspace, env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        out, err = popen.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(popen.pid, signal.SIGKILL)  # the whole group: unshare, the launcher and anything the code started
        out, err = popen.communicate()
        raise subprocess.TimeoutExpired(argv, timeout, output=_text(out), stderr=_text(err)) from None
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return subprocess.CompletedProcess(argv, popen.returncode, _text(out), _text(err)), level


def _text(raw: bytes | None) -> str:
    """Output as text with its line endings untouched (a patch for a CRLF file must keep the carriage returns)."""
    return (raw or b"").decode("utf-8", errors="replace")


__all__ = ["SandboxStatus", "SandboxUnavailable", "effective", "run", "status"]
