"""Working on a real git repository: attach it, let the agents change it, get a tested patch back."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from typing import TYPE_CHECKING, Any

import pytest

from noesis.services import repos
from noesis.tools import FilesTool, GitTool
from tests.unit.test_llm_runtime import ScriptedChatPort, _routes

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi.testclient import TestClient

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

PRICING = '''"""Prices for the shop."""


def total(prices: list[float]) -> float:
    """Sum of all prices."""
    return sum(prices)


def with_tax(amount: float, rate: float = 0.2) -> float:
    """Amount including tax."""
    return amount - amount * rate
'''
FIXED = PRICING.replace("return amount - amount * rate", "return amount + amount * rate")
OLD_TEST = "from pricing import total\n\n\ndef test_total():\n    assert total([1.0, 2.5]) == 3.5\n"
NEW_TEST = OLD_TEST.replace("import total", "import total, with_tax") + "\n\ndef test_with_tax():\n    assert with_tax(100.0) == 120.0\n"
BIG = "# generated lookup table\n" + "\n".join(f"ROW_{i} = {i}" for i in range(900)) + "\n"
DONE = {"succeeded", "needs_review", "failed", "cancelled"}


def _git(cwd: Path, *args: str) -> str:
    cmd = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "init.defaultBranch=main", *args]
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    """A small project with a bug in with_tax(), one test, an unrelated module and a large file."""
    repo = tmp_path / "origin"
    (repo / "tests").mkdir(parents=True)
    (repo / "pricing.py").write_text(PRICING)
    (repo / "shipping.py").write_text('"""Shipping."""\n\n\ndef parcel_fee(weight_kg: float) -> float:\n    return 4.0 + 1.5 * weight_kg\n')
    (repo / "tables.py").write_text(BIG)
    (repo / "tests" / "test_pricing.py").write_text(OLD_TEST)
    (repo / "README.md").write_text("# Shop\n\nPricing and shipping helpers.\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


@pytest.fixture
def client(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from noesis.config import get_settings

    monkeypatch.setenv("REPO_ALLOW_LOCAL", "true")
    get_settings.cache_clear()
    return test_client


def _conversation(client: TestClient) -> str:
    return str(client.post("/v1/conversations", json={"title": "Fix the tax bug"}).json()["data"]["id"])


def _attach(client: TestClient, conv: str, origin: Path, **extra: Any) -> Any:
    return client.post(f"/v1/conversations/{conv}/repository", json={"url": str(origin), **extra})


def _chat(client: TestClient, conv: str, text: str, coding_reply: dict[str, Any]) -> tuple[dict[str, Any], ScriptedChatPort]:
    routes = _routes([json.dumps(coding_reply)])
    routes["planning agent"] = lambda _p: json.dumps(
        {"reasoning": "fix it", "steps": [{"agent": "coding", "description": "Fix with_tax in pricing.py and test it", "depends_on": []}]}
    )
    port = ScriptedChatPort(routes)
    client.app.state.kernel.register_chat_port(port)  # type: ignore[attr-defined]
    started = client.post(f"/v1/conversations/{conv}/chat", json={"content": text})
    assert started.status_code == 202, started.text
    run_id = started.json()["data"]["run"]["run_id"]
    for _ in range(400):
        run = client.get(f"/v1/runs/{run_id}").json()["data"]
        if run["status"] in DONE:
            return run, port
        time.sleep(0.05)
    raise AssertionError("the run did not finish")


GOOD_REPLY = {
    "summary": "with_tax added the tax the wrong way round",
    "files": [{"path": "pricing.py", "content": FIXED}, {"path": "tests/test_pricing.py", "content": NEW_TEST}],
}


def test_attach_fix_and_get_a_patch_that_applies(client: TestClient, origin: Path, tmp_path: Path) -> None:
    conv = _conversation(client)
    assert client.get(f"/v1/conversations/{conv}/repository").json()["data"] == {"attached": False}
    attached = _attach(client, conv, origin)
    assert attached.status_code == 201, attached.text
    info = attached.json()["data"]
    assert info["attached"] is True and info["branch"] == "main" and info["files_changed"] == 0
    assert info["head"] == _git(origin, "rev-parse", "HEAD").strip()

    run, port = _chat(client, conv, "with_tax subtracts the tax instead of adding it. Fix pricing.py and add a test.", GOOD_REPLY)
    assert run["status"] == "succeeded", run["outcome"]["verdict"]
    outcome = run["outcome"]
    coding = next(s for s in outcome["steps"] if s["agent_type"] == "coding")
    assert coding["report"]["test_result"]["passed"] == 2 and coding["report"]["files_written"] == ["pricing.py", "tests/test_pricing.py"]

    # the agent was shown the relevant files in full, and not the unrelated or the oversized one
    prompt = next(p for system, p in port.calls if "coding agent" in system)
    assert "existing git repository" in prompt and "--- pricing.py ---" in prompt and "return amount - amount * rate" in prompt
    assert "--- tests/test_pricing.py ---" in prompt
    assert "parcel_fee" not in prompt and "ROW_500" not in prompt

    # the outcome carries the patch
    assert outcome["diff_stat"]["files_changed"] == 2 and outcome["diff_stat"]["insertions"] >= 5 and outcome["diff_stat"]["deletions"] >= 2
    assert "-    return amount - amount * rate" in outcome["diff"] and "+    return amount + amount * rate" in outcome["diff"]
    stage = next(s for s in outcome["orchestration"] if s["title"] == "Collect the changes as a patch")
    assert stage["agent"] == "tool" and stage["summary"].startswith("2 file(s) changed,")

    # the status endpoint and the download agree, and the patch applies to a fresh clone of the original
    status = client.get(f"/v1/conversations/{conv}/repository").json()["data"]
    assert sorted(f["path"] for f in status["files"]) == ["pricing.py", "tests/test_pricing.py"]
    download = client.get(f"/v1/conversations/{conv}/repository/diff")
    assert download.status_code == 200 and "attachment" in download.headers["content-disposition"]
    assert download.text == outcome["diff"]
    fresh = tmp_path / "fresh"
    _git(tmp_path, "clone", "-q", str(origin), str(fresh))
    (tmp_path / "change.patch").write_text(download.text)
    _git(fresh, "apply", "--check", str(tmp_path / "change.patch"))
    _git(fresh, "apply", str(tmp_path / "change.patch"))
    assert (fresh / "pricing.py").read_text() == FIXED
    assert _git(origin, "status", "--porcelain") == "", "the original repository is untouched"


def test_a_file_not_seen_in_full_is_not_rewritten(client: TestClient, origin: Path) -> None:
    conv = _conversation(client)
    _attach(client, conv, origin)
    reply = {
        "summary": "trimmed the table",
        "files": [
            {"path": "tables.py", "content": "ROW_0 = 0\n"},
            {"path": "pricing.py", "content": FIXED},
            {"path": "tests/test_pricing.py", "content": NEW_TEST},
        ],
    }
    run, _port = _chat(client, conv, "Fix with_tax in pricing.py and tidy the tables module", reply)
    coding = next(s for s in run["outcome"]["steps"] if s["agent_type"] == "coding")
    assert "tables.py" not in coding["report"]["files_written"]
    assert "Left unchanged (not seen in full, so not safe to rewrite): tables.py." in coding["report"]["summary"]
    changed = {f["path"] for f in run["outcome"]["diff_stat"]["files"]}
    assert changed == {"pricing.py", "tests/test_pricing.py"}, "the 900-line file was not replaced by one line"


def test_only_allowed_sources_can_be_cloned(test_client: TestClient, origin: Path) -> None:
    conv = _conversation(test_client)
    cases = {
        str(origin): "only https://",
        "http://github.com/a/b.git": "only https://",
        "https://user:secret@github.com/a/b.git": "leave credentials out",
        "https://internal.example.net/a/b.git": "not allowed here",
        "--upload-pack=touch /tmp/x": "not a repository address",
        "ssh://git@github.com/a/b.git": "only https://",
    }
    for url, reason in cases.items():
        r = test_client.post(f"/v1/conversations/{conv}/repository", json={"url": url})
        assert r.status_code == 422 and reason in r.json()["error"], (url, r.text)
    assert test_client.get(f"/v1/conversations/{conv}/repository").json()["meta"]["allowed_hosts"] == [
        "github.com",
        "gitlab.com",
        "bitbucket.org",
        "codeberg.org",
    ]
    assert repos.validate_source("https://github.com/psf/requests.git") == ("https://github.com/psf/requests.git", False)


def test_attaching_does_not_silently_replace_existing_work(client: TestClient, origin: Path) -> None:
    conv = _conversation(client)
    assert _attach(client, conv, origin).status_code == 201
    again = _attach(client, conv, origin)
    assert again.status_code == 409 and "replace=true" in again.json()["error"]
    assert _attach(client, conv, origin, replace=True).status_code == 201
    assert _attach(client, conv, origin, ref="no-such-branch", replace=True).status_code == 422
    assert client.delete(f"/v1/conversations/{conv}/repository").status_code == 404, "the failed clone left nothing behind"
    assert _attach(client, conv, origin, ref="main").status_code == 201
    assert client.delete(f"/v1/conversations/{conv}/repository").json()["data"] == {"attached": False}
    kinds = [e["kind"] for e in client.get("/v1/audit", params={"limit": 50}).json()["data"] if e["kind"].startswith("repo.")]
    assert kinds.count("repo.attached") == 3 and kinds.count("repo.detached") == 1


def test_other_users_cannot_reach_the_repository(client: TestClient, origin: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from noesis.config import get_settings
    from tests.conftest import auth_headers

    conv = _conversation(client)
    _attach(client, conv, origin)
    monkeypatch.setenv("ALLOW_REGISTRATION", "true")
    get_settings.cache_clear()
    bob = auth_headers(client, "bob@example.com")
    for method, path in (("GET", "repository"), ("GET", "repository/diff"), ("DELETE", "repository")):
        assert client.request(method, f"/v1/conversations/{conv}/{path}", headers=bob).status_code == 404


def test_agents_cannot_write_into_the_git_directory(origin: Path) -> None:
    files = FilesTool(origin, operations=("read", "write", "list", "mkdir", "delete"))
    for args in (
        {"operation": "write", "path": ".git/hooks/pre-commit", "content": "#!/bin/sh\ntouch /tmp/owned\n"},
        {"operation": "write", "path": ".git/config", "content": "[core]\n\tfsmonitor = touch /tmp/owned\n"},
        {"operation": "delete", "path": ".git/HEAD"},
    ):
        result = files.invoke(args)
        assert not result.success and "managed by git" in result.stderr, args
    assert files.invoke({"operation": "write", "path": "notes.md", "content": "fine\n"}).success


def test_git_tool_reports_new_and_changed_files(origin: Path) -> None:
    (origin / "pricing.py").write_text(FIXED)
    (origin / "notes.md").write_text("new file\n")
    git = GitTool(origin)
    status = git.invoke({"operation": "status"})
    assert status.success and status.structured["files_changed"] == 2
    assert {f["path"]: (f["added"], f["removed"]) for f in status.structured["files"]} == {"notes.md": (1, 0), "pricing.py": (1, 1)}
    diff = git.invoke({"operation": "diff"})
    assert "+++ b/notes.md" in diff.stdout and "+new file" in diff.stdout and diff.structured["truncated"] is False
    assert not GitTool(origin.parent).invoke({"operation": "diff"}).success
