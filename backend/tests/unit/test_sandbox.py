"""Generated code runs with the isolation the host allows; where namespaces work, they are verified."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import TYPE_CHECKING, Any

import pytest

from noesis.tools import TestRunnerTool, sandbox

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi.testclient import TestClient

posix = pytest.mark.skipif(os.name != "posix", reason="resource limits and process groups need POSIX")
needs_namespaces = pytest.mark.skipif(not sandbox.status().isolated, reason=f"no unprivileged user namespaces here: {sandbox.status().reason}")

PROBE = """
import json, os, socket


def test_report():
    facts = {}
    try:
        open("/etc/noesis_sandbox_test", "w").close()
        facts["write_outside"] = "allowed"
    except OSError:
        facts["write_outside"] = "refused"
    try:
        socket.create_connection(("127.0.0.1", {port}), timeout=2).close()
        facts["network"] = "reachable"
    except OSError:
        facts["network"] = "unreachable"
    with open("made_by_test.txt", "w") as fh:
        fh.write("ok")
    facts["pids"] = len([p for p in os.listdir("/proc") if p.isdigit()])
    facts["secret"] = os.environ.get("NOESIS_TEST_SECRET", "absent")
    with open("facts.json", "w") as fh:
        json.dump(facts, fh)


def test_tmp_path_works(tmp_path):
    (tmp_path / "scratch.txt").write_text("fine")
    assert (tmp_path / "scratch.txt").read_text() == "fine"
"""


def _facts(workspace: Path) -> dict[str, Any]:
    return dict(json.loads((workspace / "facts.json").read_text()))


@pytest.fixture
def listener() -> Any:
    """A TCP port on this machine that the unsandboxed process can reach."""
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(5)
        yield s.getsockname()[1]


def test_status_describes_what_the_host_can_do() -> None:
    current = sandbox.status()
    assert current.level in {"namespaces", "limits", "none"} and current.detail
    if not current.isolated:
        assert current.reason, "a weaker level says why"
    assert sandbox.effective("off").level == "none"
    assert sandbox.effective("limits").level in {"limits", "none"}


@needs_namespaces
def test_generated_tests_are_cut_off_from_network_files_and_processes(tmp_path: Path, listener: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOESIS_TEST_SECRET", "do-not-leak")
    (tmp_path / "test_probe.py").write_text(PROBE.replace("{port}", str(listener)))
    result = TestRunnerTool(tmp_path).invoke({"operation": "pytest", "path": "."})
    assert result.success, result.stdout + result.stderr
    assert result.structured["sandbox"] == "namespaces" and result.structured["passed"] == 2
    facts = _facts(tmp_path)
    assert facts["write_outside"] == "refused" and not os.path.exists("/etc/noesis_sandbox_test")
    assert facts["network"] == "unreachable", "the port is open on the host, but the sandbox has no network"
    assert facts["pids"] <= 3, "only the sandbox's own processes are visible"
    assert facts["secret"] == "absent", "the server's environment is not passed on"
    assert (tmp_path / "made_by_test.txt").read_text() == "ok", "the workspace stays writable"
    assert not (tmp_path / ".noesis-tmp").exists(), "scratch space is cleaned up"


@posix
def test_the_weaker_level_still_limits_and_scrubs_but_does_not_isolate(tmp_path: Path, listener: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from noesis.config import get_settings

    monkeypatch.setenv("SANDBOX_MODE", "limits")
    monkeypatch.setenv("NOESIS_TEST_SECRET", "do-not-leak")
    get_settings.cache_clear()
    try:
        (tmp_path / "test_probe.py").write_text(
            PROBE.replace("{port}", str(listener)).replace('open("/etc/noesis_sandbox_test", "w").close()', "raise OSError")
        )
        result = TestRunnerTool(tmp_path).invoke({"operation": "pytest", "path": "."})
    finally:
        get_settings.cache_clear()
    assert result.success, result.stdout + result.stderr
    assert result.structured["sandbox"] == "limits"
    facts = _facts(tmp_path)
    assert facts["network"] == "reachable", "this level does not cut the network, and says so"
    assert facts["secret"] == "absent"


@posix
def test_a_runaway_test_is_killed_with_everything_it_started(tmp_path: Path) -> None:
    (tmp_path / "test_hang.py").write_text(
        "import subprocess, sys, time\n\n\ndef test_hang():\n"
        "    subprocess.Popen([sys.executable, '-c', 'import time; open(\"child_started.txt\", \"w\").close(); time.sleep(600)'])\n"
        "    time.sleep(600)\n"
    )
    result = TestRunnerTool(tmp_path, timeout_s=3).invoke({"operation": "pytest", "path": ".", "timeout_s": 3})
    assert not result.success and result.exit_code == 124 and "timed out" in result.stderr
    leftovers = subprocess.run(["pgrep", "-f", "child_started.txt"], capture_output=True, text=True, check=False).stdout.split()
    assert leftovers == [], "the grandchild was killed too"


@posix
def test_file_size_is_limited(tmp_path: Path) -> None:
    (tmp_path / "test_big.py").write_text(
        "def test_big():\n    with open('big.bin', 'wb') as fh:\n        for _ in range(400):\n            fh.write(b'x' * 1024 * 1024)\n"
    )
    result = TestRunnerTool(tmp_path).invoke({"operation": "pytest", "path": "."})
    assert not result.success
    assert (tmp_path / "big.bin").stat().st_size <= 256 * 1024 * 1024


def test_strict_mode_refuses_to_run_without_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from noesis.config import get_settings

    monkeypatch.setenv("SANDBOX_MODE", "namespaces")
    monkeypatch.setattr(sandbox, "_cached", sandbox.SandboxStatus("limits", False, "limits only", "user namespaces are not permitted here"))
    get_settings.cache_clear()
    try:
        (tmp_path / "test_ok.py").write_text("def test_ok():\n    assert True\n")
        result = TestRunnerTool(tmp_path).invoke({"operation": "pytest", "path": "."})
    finally:
        get_settings.cache_clear()
    assert not result.success and result.exit_code == 126
    assert "namespace isolation is not available" in result.stderr


def test_the_launcher_refuses_to_touch_mounts_outside_a_namespace(tmp_path: Path) -> None:
    """Run directly (not through unshare) it must not remount the real filesystem read-only."""
    if os.name != "posix":
        pytest.skip("POSIX only")
    launcher = str(sandbox._INIT)
    proc = subprocess.run(
        [sys.executable, "-I", launcher, str(tmp_path), "5", "isolate", "--", sys.executable, "-c", "print('ran')"],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": os.environ.get("PATH", "")},
    )
    assert proc.returncode == 70 and "refusing to change mounts" in proc.stderr and "ran" not in proc.stdout
    same_ns = (
        {"PATH": os.environ.get("PATH", ""), "NOESIS_SANDBOX_PARENT_MNT": os.readlink("/proc/self/ns/mnt")}
        if sys.platform.startswith("linux")
        else None
    )
    if same_ns:
        again = subprocess.run(
            [sys.executable, "-I", launcher, str(tmp_path), "5", "isolate", "--", "true"], capture_output=True, text=True, check=False, env=same_ns
        )
        assert again.returncode == 70


def test_health_reports_the_sandbox_level(test_client: TestClient) -> None:
    check = test_client.get("/v1/health/readyz").json()["data"]["checks"]["sandbox"]
    assert check["level"] == sandbox.status().level and check["required"] is False
    assert check["status"] == ("pass" if sandbox.status().isolated else "degraded") and check["detail"]
