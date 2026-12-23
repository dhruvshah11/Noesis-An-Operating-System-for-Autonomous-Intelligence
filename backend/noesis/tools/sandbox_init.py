"""Runs inside the sandbox's new namespaces, just before the sandboxed command.

Usage: ``python -I sandbox_init.py <writable-dir> <cpu-seconds> <isolate|limits> -- <command...>``

``limits`` applies resource limits and runs the command.  ``isolate`` first
makes every mount read-only except the writable directory; it is started by
``noesis.tools.sandbox`` through ``unshare``, so it has its own user, mount,
network, PID and IPC namespaces, and it refuses to touch mounts unless it
really is in a mount namespace of its own.  Standard library only, and no
imports from Noesis: it must work with ``-I`` and nothing on the path.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import resource
import sys

MS_RDONLY, MS_NOSUID, MS_NODEV, MS_NOEXEC = 1, 2, 4, 8
MS_REMOUNT, MS_NOATIME, MS_NODIRATIME, MS_BIND = 32, 1024, 2048, 4096
MS_REC, MS_PRIVATE, MS_RELATIME = 16384, 1 << 18, 1 << 21
_KEEP = {"nosuid": MS_NOSUID, "nodev": MS_NODEV, "noexec": MS_NOEXEC, "noatime": MS_NOATIME, "nodiratime": MS_NODIRATIME, "relatime": MS_RELATIME}


def _mount(libc: ctypes.CDLL, source: str | None, target: str, fstype: str | None, flags: int) -> bool:
    enc = lambda v: v.encode() if v is not None else None  # noqa: E731
    return bool(libc.mount(enc(source), enc(target), enc(fstype), ctypes.c_ulong(flags), None) == 0)


def _unescape(path: str) -> str:
    return path.replace("\\040", " ").replace("\\011", "\t").replace("\\012", "\n").replace("\\134", "\\")


def lock_down_filesystem(writable: str) -> bool:
    """Make every mount read-only except ``writable``.  Returns whether the root itself became read-only."""
    libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
    _mount(libc, None, "/", None, MS_REC | MS_PRIVATE)  # changes stay inside this namespace
    _mount(libc, writable, writable, None, MS_BIND | MS_REC)  # the workspace becomes its own mount, left writable
    mounts: list[tuple[str, int]] = []
    with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            parts = line.split()
            if len(parts) < 6:
                continue
            flags = 0
            for opt in parts[5].split(","):
                flags |= _KEEP.get(opt, 0)
            mounts.append((_unescape(parts[4]), flags))
    root_read_only = False
    for point, flags in sorted(mounts, key=lambda m: len(m[0]), reverse=True):
        if point == writable or point.startswith(writable.rstrip("/") + "/"):
            continue
        # A locked mount keeps its flags, so pass them again and only add read-only.
        done = _mount(libc, None, point, None, MS_REMOUNT | MS_BIND | MS_RDONLY | flags)
        if point == "/":
            root_read_only = done
    return root_read_only


def apply_limits(cpu_seconds: int) -> None:
    limits = [
        (resource.RLIMIT_CPU, cpu_seconds),
        (resource.RLIMIT_FSIZE, 256 * 1024 * 1024),  # no file larger than 256 MiB
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_NOFILE, 512),
    ]
    for what, value in limits:
        try:
            _soft, hard = resource.getrlimit(what)
            cap = value if hard == resource.RLIM_INFINITY else min(value, hard)
            resource.setrlimit(what, (cap, cap))
        except (ValueError, OSError):
            pass


def in_own_mount_namespace() -> bool:
    """True only when the parent passed its mount namespace and ours differs from it."""
    parent = os.environ.get("NOESIS_SANDBOX_PARENT_MNT", "")
    try:
        return bool(parent) and os.readlink("/proc/self/ns/mnt") != parent
    except OSError:
        return False


def main(argv: list[str]) -> int:
    if len(argv) < 6 or argv[4] != "--" or argv[3] not in {"isolate", "limits"}:
        print("usage: sandbox_init.py <writable-dir> <cpu-seconds> <isolate|limits> -- <command...>", file=sys.stderr)
        return 64
    writable, cpu_seconds, mode, command = os.path.realpath(argv[1]), int(argv[2]), argv[3], argv[5:]
    if mode == "isolate":
        if not in_own_mount_namespace():
            # Remounting here would make the host's own filesystem read-only.
            print("sandbox_init: not in a separate mount namespace; refusing to change mounts", file=sys.stderr)
            return 70
        read_only = lock_down_filesystem(writable)
        if os.environ.get("NOESIS_SANDBOX_PROBE") == "1":
            print(f"root_read_only={int(read_only)}", flush=True)
    apply_limits(cpu_seconds)
    os.chdir(os.environ.get("NOESIS_SANDBOX_CWD") or writable)
    os.execvp(command[0], command)
    return 127


if __name__ == "__main__":
    sys.exit(main(sys.argv))
