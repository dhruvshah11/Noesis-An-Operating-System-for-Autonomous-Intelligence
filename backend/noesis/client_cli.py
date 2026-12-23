"""``noesis code``: hand a task to a running Noesis from inside a git repository.

The project is sent to the Noesis server as a zip (tracked files plus
untracked files that are not ignored), the agents work on it there, and the
result comes back as a patch that is checked and applied to the working tree.
Nothing leaves the machine the server runs on, and nothing is committed: you
review the change with ``git diff``.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import time
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from collections.abc import Callable

MAX_FILE_BYTES = 5 * 1024 * 1024
TERMINAL = {"succeeded", "needs_review", "failed", "cancelled"}
PATCH_NAME = "noesis-changes.patch"
ARCHIVE_ROOT = "project"
MIN_GOAL_CHARS = 5
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def printable(text: str) -> str:
    """Text from the server or the model with terminal control characters removed.

    Escape sequences in a run's output could otherwise repaint the screen or,
    in some terminals, write to the clipboard.
    """
    return _CONTROL.sub("", text)


class CodeError(RuntimeError):
    """Something the user can act on; the message is shown as-is."""


def _git(repo: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    # Bytes in and out: text mode would turn "\n" into "\r\n" on Windows and corrupt a patch on its way to git.
    data = stdin.encode("utf-8") if stdin is not None else None
    raw = subprocess.run(["git", *args], cwd=repo, capture_output=True, input=data, check=False)
    return subprocess.CompletedProcess(raw.args, raw.returncode, raw.stdout.decode("utf-8", "replace"), raw.stderr.decode("utf-8", "replace"))


def repo_root(start: Path) -> Path:
    found = _git(start, "rev-parse", "--show-toplevel")
    if found.returncode != 0:
        raise CodeError(f"{start.resolve()} is not inside a git repository (run this from your project, or pass --repo)")
    return Path(found.stdout.strip())


def pack(repo: Path) -> tuple[bytes, int, list[str]]:
    """Zip of the project as it is on disk.  Returns (archive, files packed, files skipped as too large)."""
    listed = _git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if listed.returncode != 0:
        raise CodeError(f"could not list the project's files: {listed.stderr.strip()[:200]}")
    buffer = io.BytesIO()
    packed, skipped = 0, []
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in sorted({n for n in listed.stdout.split("\0") if n}):
            path = repo / name
            if name == PATCH_NAME or path.is_symlink() or not path.is_file():
                continue  # a patch saved by an earlier run is not part of the project
            if path.stat().st_size > MAX_FILE_BYTES:
                skipped.append(name)
                continue
            # One fixed top folder, which the server drops again.  Without it a project whose
            # files all sit in one directory would lose that directory, and the patch would not apply.
            zf.write(path, f"{ARCHIVE_ROOT}/{name}")
            packed += 1
    if packed == 0:
        raise CodeError("the repository has no files to send")
    return buffer.getvalue(), packed, skipped


def _data(response: httpx.Response, what: str) -> Any:
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code == 401:
        raise CodeError("the server refused the API key (set NOESIS_API_KEY to a key with full access from Settings → API keys)")
    if response.status_code >= 400:
        raise CodeError(f"{what} failed (HTTP {response.status_code}): {str(body.get('error') or response.text)[:300]}")
    return body.get("data")


def _follow(client: httpx.Client, run_id: str, say: Callable[[str], None]) -> None:
    """Print each agent's stage as the run goes."""
    with client.stream("GET", f"/v1/runs/{run_id}/events", timeout=None) as stream:
        for line in stream.iter_lines():
            if not line.startswith("data: "):
                continue
            try:
                event = json.loads(line[6:])
            except ValueError:
                continue
            kind, stage = event.get("type"), event.get("stage") or {}
            if kind == "agent_started":
                say(f"  ▸ {stage.get('agent')}: {stage.get('title')}")
            elif kind == "agent_finished" and stage.get("summary"):
                mark = {"done": "✓", "failed": "✗", "skipped": "–"}.get(str(stage.get("status")), "·")
                say(f"    {mark} {str(stage['summary'])[:200]}")
            elif kind == "approval_required":
                say(f"  ! waiting for your approval in the dashboard: {(event.get('approval') or {}).get('summary')}")
            elif kind == "status" and event.get("status") in TERMINAL:
                return


def inspect_patch(repo: Path, patch: str) -> tuple[list[str], list[str]]:
    """What a patch would do, worked out here rather than taken from the server's word.

    Returns the lines to show (one per file) and the reasons not to apply it
    automatically.  ``git apply`` itself already refuses paths outside the
    repository and inside ``.git``.
    """
    lines: list[str] = []
    reasons: list[str] = []
    stat = _git(repo, "apply", "--numstat", "-", stdin=patch)
    paths: list[str] = []
    for row in stat.stdout.splitlines():
        parts = row.split("\t", 2)
        if len(parts) == 3:
            added, removed, path = parts
            paths.append(path)
            lines.append(f"  {printable(path)} (+{added} −{removed})" if added != "-" else f"  {printable(path)} (binary)")
    if re.search(r"^(?:new file mode|new mode|old mode|deleted file mode) 120000$", patch, re.MULTILINE):
        reasons.append("it creates or changes a symbolic link")
    if re.search(r"^(?:new file mode|new mode) 1007[0-9]{2}$", patch, re.MULTILINE):
        lines.append("  (the patch marks at least one file as executable)")
    if paths:
        ignored = _git(repo, "check-ignore", "--stdin", stdin="\n".join(paths) + "\n")
        hidden = [p for p in ignored.stdout.splitlines() if p.strip()]
        if hidden:
            reasons.append(f"it writes files git ignores here, which `git status` would not show: {', '.join(printable(p) for p in hidden[:5])}")
    return lines, reasons


def _wait_until_finished(client: httpx.Client, run_id: str, wait_s: float = 30.0) -> dict[str, Any]:
    """The run's final record.  The event stream can end early (server restart), so the status is checked, not assumed."""
    deadline = time.monotonic() + wait_s
    while True:
        result: dict[str, Any] = _data(client.get(f"/v1/runs/{run_id}"), "reading the result")
        if result.get("status") in TERMINAL:
            return result
        if time.monotonic() >= deadline:
            raise CodeError(f"the run has not finished (status: {result.get('status')}); it continues on the server as run {run_id}")
        time.sleep(1.0)


def run(
    goal: str,
    *,
    server: str,
    key: str | None,
    start: Path,
    apply: bool = True,
    say: Callable[[str], None] = print,
    confirm: Callable[[str], bool] = lambda _question: True,
) -> int:
    """Carry out ``goal`` on the repository containing ``start``.  Returns a process exit code."""
    if len(goal.strip()) < MIN_GOAL_CHARS:
        raise CodeError('say what to do in a few words, for example: noesis code "fix the failing date parser and add a test"')
    unfiltered = say

    def filtered(line: str) -> None:  # everything printed below may contain text from the server or the model
        unfiltered(printable(line))

    say = filtered

    repo = repo_root(start)
    archive, packed, skipped = pack(repo)
    say(f"Sending {packed} file(s) from {repo.name} to {server} ({len(archive) / 1024:.0f} KB)")
    for name in skipped:
        say(f"  (left out, larger than {MAX_FILE_BYTES // 1024 // 1024} MB: {name})")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        with httpx.Client(base_url=server.rstrip("/"), headers=headers, timeout=120, trust_env=False) as client:
            conversation = _data(client.post("/v1/conversations", json={"title": goal[:80]}), "starting a conversation")["id"]
            files = {"file": (f"{repo.name}.zip", archive, "application/zip")}
            _data(client.post(f"/v1/conversations/{conversation}/repository/upload", files=files), "uploading the project")
            started = _data(client.post(f"/v1/conversations/{conversation}/chat", json={"content": goal}), "starting the run")
            run_id = started["run"]["run_id"]
            say("Agents at work:")
            _follow(client, run_id, say)
            result = _wait_until_finished(client, run_id)
            outcome = result.get("outcome") or {}
            say("")
            say(str(outcome.get("final_answer") or result.get("error") or "(no answer)").strip())
            say("")
            say(f"Run {result['status']}; verdict: {(outcome.get('verdict') or {}).get('decision') or 'none'}")
            stat = outcome.get("diff_stat") or {}
            if not stat.get("files_changed"):
                say("No changes to the project.")
                return 0 if result["status"] == "succeeded" else 1
            response = client.get(f"/v1/conversations/{conversation}/repository/diff")
            if response.status_code >= 400:
                raise CodeError(f"could not download the patch (HTTP {response.status_code})")
            patch = response.text
    except httpx.HTTPError as exc:
        raise CodeError(f"could not reach Noesis at {server}: {exc}") from None
    checked = _git(repo, "apply", "--check", "-", stdin=patch)
    shown, reasons = inspect_patch(repo, patch)
    say(f"{len(shown) or stat['files_changed']} file(s) changed:")
    for line in shown:
        say(line)
    if checked.returncode != 0:
        why = checked.stderr.strip().splitlines()[-1][:160] if checked.stderr.strip() else "git apply --check failed"
        reasons.insert(0, f"it does not apply cleanly here ({why})")
    if reasons or not apply or not confirm("Apply these changes to your working tree?"):
        target = repo / PATCH_NAME
        target.write_bytes(patch.encode("utf-8"))  # bytes: line endings in a patch must not be translated
        for reason in reasons:
            say(f"Not applied: {reason}.")
        say(f"Saved as {target}. Look it over, then apply it with: git apply {PATCH_NAME}")
        return 1 if reasons else 0
    applied = _git(repo, "apply", "-", stdin=patch)
    if applied.returncode != 0:
        raise CodeError(f"git apply failed: {applied.stderr.strip()[:300]}")
    say("Applied to your working tree. Review with: git diff   (new files: git status)")
    return 0 if result["status"] == "succeeded" else 1


def default_server() -> str:
    return os.environ.get("NOESIS_URL", "http://localhost:8000")


__all__ = ["CodeError", "default_server", "inspect_patch", "pack", "printable", "repo_root", "run"]
