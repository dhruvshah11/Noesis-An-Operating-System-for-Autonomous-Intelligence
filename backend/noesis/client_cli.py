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
import subprocess
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from collections.abc import Callable

MAX_FILE_BYTES = 5 * 1024 * 1024
TERMINAL = {"succeeded", "needs_review", "failed", "cancelled"}
PATCH_NAME = "noesis-changes.patch"


class CodeError(RuntimeError):
    """Something the user can act on; the message is shown as-is."""


def _git(repo: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, input=stdin, check=False)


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
            if path.is_symlink() or not path.is_file():
                continue
            if path.stat().st_size > MAX_FILE_BYTES:
                skipped.append(name)
                continue
            zf.write(path, name)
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
            result = _data(client.get(f"/v1/runs/{run_id}"), "reading the result")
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
    say(f"{stat['files_changed']} file(s) changed, +{stat.get('insertions', 0)} −{stat.get('deletions', 0)}:")
    for f in stat.get("files") or []:
        say(f"  {f['path']} (+{f['added']} −{f['removed']})")
    checked = _git(repo, "apply", "--check", "-", stdin=patch)
    if not apply or checked.returncode != 0 or not confirm("Apply these changes to your working tree?"):
        target = repo / PATCH_NAME
        target.write_text(patch, encoding="utf-8")
        if checked.returncode != 0:
            why = checked.stderr.strip().splitlines()[-1][:160] if checked.stderr.strip() else "git apply --check failed"
            say(f"The patch does not apply cleanly here ({why}).")
        say(f"Saved as {target}. Apply it with: git apply {PATCH_NAME}")
        return 1 if checked.returncode != 0 else 0
    applied = _git(repo, "apply", "-", stdin=patch)
    if applied.returncode != 0:
        raise CodeError(f"git apply failed: {applied.stderr.strip()[:300]}")
    say("Applied to your working tree. Review with: git diff   (new files: git status)")
    return 0 if result["status"] == "succeeded" else 1


def default_server() -> str:
    return os.environ.get("NOESIS_URL", "http://localhost:8000")


__all__ = ["CodeError", "default_server", "pack", "repo_root", "run"]
