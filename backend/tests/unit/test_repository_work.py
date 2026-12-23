"""Working on a real git repository: attach it, let the agents change it, get a tested patch back."""

from __future__ import annotations

import json
import os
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
    # core.autocrlf=false: Git for Windows converts line endings by default, which would make these fixtures differ by platform.
    cmd = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "init.defaultBranch=main", "-c", "core.autocrlf=false", *args]
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    """A small project with a bug in with_tax(), one test, an unrelated module and a large file."""
    repo = tmp_path / "origin"
    (repo / "tests").mkdir(parents=True)
    (repo / "pricing.py").write_text(PRICING, newline="\n")
    (repo / "shipping.py").write_text(
        '"""Shipping."""\n\n\ndef parcel_fee(weight_kg: float) -> float:\n    return 4.0 + 1.5 * weight_kg\n', newline="\n"
    )
    (repo / "tables.py").write_text(BIG, newline="\n")
    (repo / "tests" / "test_pricing.py").write_text(OLD_TEST, newline="\n")
    (repo / "README.md").write_text("# Shop\n\nPricing and shipping helpers.\n", newline="\n")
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
    (tmp_path / "change.patch").write_text(download.text, newline="\n")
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
    (origin / "pricing.py").write_text(FIXED, newline="\n")
    (origin / "notes.md").write_text("new file\n", newline="\n")
    git = GitTool(origin)
    status = git.invoke({"operation": "status"})
    assert status.success and status.structured["files_changed"] == 2
    assert {f["path"]: (f["added"], f["removed"]) for f in status.structured["files"]} == {"notes.md": (1, 0), "pricing.py": (1, 1)}
    diff = git.invoke({"operation": "diff"})
    assert "+++ b/notes.md" in diff.stdout and "+new file" in diff.stdout and diff.structured["truncated"] is False
    assert not GitTool(origin.parent).invoke({"operation": "diff"}).success


# ---------------------------------------------------------------------------
# Targeted edits: changing part of a file of any size
# ---------------------------------------------------------------------------

BIG_EDIT = {"path": "tables.py", "find": "ROW_500 = 500\n", "replace": "ROW_500 = 500  # checked\nCHECKED = True\n"}


def test_a_large_file_is_changed_with_a_targeted_edit(client: TestClient, origin: Path) -> None:
    conv = _conversation(client)
    _attach(client, conv, origin)
    reply = {"summary": "marked row 500 as checked", "files": [], "edits": [BIG_EDIT]}
    run, port = _chat(client, conv, "In tables.py mark ROW_500 as checked and add a CHECKED flag after it", reply)
    coding = next(s for s in run["outcome"]["steps"] if s["agent_type"] == "coding")
    assert coding["report"]["files_written"] == ["tables.py"], coding["report"]["summary"]
    stat = run["outcome"]["diff_stat"]
    assert [(f["path"], f["added"], f["removed"]) for f in stat["files"]] == [("tables.py", 2, 1)], "two lines in, one out; the other 899 untouched"
    assert "+CHECKED = True" in run["outcome"]["diff"] and "-ROW_500 = 500" in run["outcome"]["diff"]
    # the model was shown excerpts around the place it was asked about, not the whole file
    prompt = next(p for system, p in port.calls if "coding agent" in system)
    assert 'tables.py (excerpts of a 902-line file: change it with "edits", never return the whole file)' in prompt
    assert "ROW_500 = 500" in prompt and "ROW_100 = 100" not in prompt


def test_an_edit_that_does_not_match_is_sent_back_and_corrected(client: TestClient, origin: Path) -> None:
    conv = _conversation(client)
    _attach(client, conv, origin)
    wrong = {"summary": "fix", "edits": [{"path": "pricing.py", "find": "return amount minus tax", "replace": "return amount + amount * rate"}]}
    right = {
        "summary": "fixed with_tax",
        "edits": [{"path": "pricing.py", "find": "    return amount - amount * rate", "replace": "    return amount + amount * rate"}],
    }
    routes = _routes([json.dumps(wrong), json.dumps(right)])
    routes["planning agent"] = lambda _p: json.dumps(
        {"reasoning": "fix", "steps": [{"agent": "coding", "description": "Fix with_tax in pricing.py", "depends_on": []}]}
    )
    port = ScriptedChatPort(routes)
    client.app.state.kernel.register_chat_port(port)  # type: ignore[attr-defined]
    run_id = client.post(f"/v1/conversations/{conv}/chat", json={"content": "with_tax subtracts the tax; fix pricing.py"}).json()["data"]["run"][
        "run_id"
    ]
    for _ in range(400):
        run = client.get(f"/v1/runs/{run_id}").json()["data"]
        if run["status"] in DONE:
            break
        time.sleep(0.05)
    coding = next(s for s in run["outcome"]["steps"] if s["agent_type"] == "coding")
    assert coding["report"]["attempts"] == 2 and coding["report"]["files_written"] == ["pricing.py"]
    retry = [p for system, p in port.calls if "coding agent" in system][1]
    assert 'These edits could NOT be applied:\n- pricing.py: the "find" text is not in the file' in retry
    assert "+    return amount + amount * rate" in run["outcome"]["diff"]


def test_edits_must_match_exactly_one_place(tmp_path: Path) -> None:
    from noesis.agents.core import AgentRunContext, CodingAgent
    from noesis.kernel.capabilities import Capability, CapabilityOp
    from noesis.services.kernel_services import build_tool_registry, mint_token

    (tmp_path / "a.py").write_text("x = 1\ny = 1\nz = 2   \nlast = 3\n", newline="\n")
    caps = tuple(Capability(op=op) for op in CapabilityOp)
    ctx = AgentRunContext(token=mint_token(subject="t"), capabilities=caps, tools=build_tool_registry(tmp_path))
    agent = CodingAgent()
    applied, failures = agent._apply_edits(
        ctx,
        [
            ("a.py", " = 1", " = 10"),  # two places
            ("a.py", "nothing like this", "x"),  # nowhere
            ("a.py", "", "x"),  # empty
            ("missing.py", "a", "b"),  # no such file
            ("a.py", "z = 2\n", "z = 20\n"),  # the file has trailing spaces on this line: still found
            ("a.py", "last = 3", "last = 30"),
        ],
        {},
    )
    assert applied == ["a.py"]
    assert (tmp_path / "a.py").read_text() == "x = 1\ny = 1\nz = 20\nlast = 30\n"
    assert failures == [
        'a.py: the "find" text occurs 2 times; include more surrounding lines so it is unique',
        "a.py: the \"find\" text is not in the file; copy it exactly, starting with 'nothing like this'",
        'a.py: "find" is empty',
        'missing.py: there is no such file (create new files with "files")',
    ]


def test_excerpts_show_an_outline_and_the_lines_around_what_was_asked() -> None:
    from noesis.agents.core import CodingAgent

    source = "\n".join(
        ["import os", "", "class Shop:", "    def open(self):", "        return True", ""]
        + [f"FILLER_{i} = {i}" for i in range(300)]
        + ["", "def refund(order):", "    # refunds are capped", "    return min(order.total, 100)", ""]
        + [f"MORE_{i} = {i}" for i in range(300)]
    )
    excerpt = CodingAgent._excerpt(source, {"refund"})
    assert "Outline (line: definition):\n3: class Shop:\n4: def open(self):\n308: def refund(order):" in excerpt
    assert "... (line 300)" in excerpt and "    return min(order.total, 100)" in excerpt
    assert "FILLER_10 = 10" not in excerpt and "MORE_200 = 200" not in excerpt


# ---------------------------------------------------------------------------
# Working without the internet: upload a zip, or attach a folder the operator allowed
# ---------------------------------------------------------------------------


def _zip(entries: dict[str, str], links: tuple[str, ...] = ()) -> bytes:
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, text in entries.items():
            info = zipfile.ZipInfo(name)
            if name in links:
                info.external_attr = 0o120777 << 16  # a symbolic link
            zf.writestr(info, text)
    return buffer.getvalue()


def _upload_zip(client: TestClient, conv: str, data: bytes, name: str = "shop-main.zip", **params: Any) -> Any:
    return client.post(f"/v1/conversations/{conv}/repository/upload", files={"file": (name, data, "application/zip")}, params=params)


def test_a_project_uploaded_as_a_zip_becomes_a_repository(test_client: TestClient) -> None:
    conv = _conversation(test_client)
    archive = _zip(
        {
            "shop-main/pricing.py": PRICING,
            "shop-main/tests/test_pricing.py": OLD_TEST,
            "shop-main/.git/config": "[core]\n\tfsmonitor = touch /tmp/owned\n",
            "shop-main/.git/hooks/post-checkout": "#!/bin/sh\ntouch /tmp/owned\n",
        }
    )
    uploaded = _upload_zip(test_client, conv, archive)
    assert uploaded.status_code == 201, uploaded.text
    info = uploaded.json()["data"]
    assert info["attached"] is True and info["url"] == "uploaded: shop-main.zip" and info["branch"] == "main" and info["files_changed"] == 0
    assert len(info["head"]) == 40

    run, _port = _chat(test_client, conv, "with_tax subtracts the tax instead of adding it. Fix pricing.py and add a test.", GOOD_REPLY)
    assert run["status"] == "succeeded", run["outcome"]["verdict"]
    changed = sorted(f["path"] for f in run["outcome"]["diff_stat"]["files"])
    assert changed == ["pricing.py", "tests/test_pricing.py"], "the top folder of the zip was dropped"
    workspace = test_client.app.state.services[1].workspace_for(conv)  # type: ignore[attr-defined]
    config = (workspace / ".git" / "config").read_text()
    assert "fsmonitor" not in config and not (workspace / ".git" / "hooks" / "post-checkout").exists(), "the uploaded .git was not used"
    assert _upload_zip(test_client, conv, archive).status_code == 409
    assert _upload_zip(test_client, conv, archive, replace="true").status_code == 201


def test_unsafe_archives_are_refused(test_client: TestClient) -> None:
    conv = _conversation(test_client)
    workspace = test_client.app.state.services[1].workspace_for(conv)  # type: ignore[attr-defined]
    cases = {
        "escape": (_zip({"ok.py": "x = 1\n", "../../outside.py": "x = 1\n"}), "not allowed"),
        "link": (_zip({"ok.py": "x = 1\n", "passwd": "/etc/passwd"}, links=("passwd",)), "not allowed"),
        "empty": (_zip({}), "no files"),
        "not a zip": (b"this is not a zip", "not a zip archive"),
    }
    for label, (data, reason) in cases.items():
        r = _upload_zip(test_client, conv, data)
        assert r.status_code == 422 and reason in r.json()["error"], (label, r.text)
        assert not workspace.exists() or not any(workspace.iterdir()), f"{label}: nothing is left behind"
    assert not (workspace.parent.parent / "outside.py").exists()


def test_a_local_folder_can_be_attached_only_inside_an_allowed_root(
    test_client: TestClient, origin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from noesis.config import get_settings

    conv = _conversation(test_client)
    refused = _attach(test_client, conv, origin)
    assert refused.status_code == 422 and "none are configured here (REPO_LOCAL_ROOTS)" in refused.json()["error"]

    elsewhere = tmp_path / "elsewhere"
    shutil.copytree(origin, elsewhere / "copy")
    monkeypatch.setenv("REPO_LOCAL_ROOTS", str(origin))
    get_settings.cache_clear()
    assert test_client.get(f"/v1/conversations/{conv}/repository").json()["meta"]["local_roots"] == [str(origin)]
    outside = _attach(test_client, conv, elsewhere / "copy")
    assert outside.status_code == 422 and f"a folder under {origin}" in outside.json()["error"]
    sneaky = _attach(test_client, conv, origin / ".." / "elsewhere" / "copy")
    assert sneaky.status_code == 422, "a path that climbs out of the root is refused"
    assert _attach(test_client, conv, origin).status_code == 201


def test_the_reviewer_is_shown_the_real_diff(client: TestClient, origin: Path) -> None:
    conv = _conversation(client)
    _attach(client, conv, origin)
    routes = _routes([json.dumps(GOOD_REPLY)])
    routes["planning agent"] = lambda _p: json.dumps(
        {
            "reasoning": "fix then review",
            "steps": [
                {"agent": "coding", "description": "Fix with_tax in pricing.py and test it", "depends_on": []},
                {"agent": "reflection", "description": "Review the change", "depends_on": [0]},
            ],
        }
    )
    port = ScriptedChatPort(routes)
    client.app.state.kernel.register_chat_port(port)  # type: ignore[attr-defined]
    run_id = client.post(f"/v1/conversations/{conv}/chat", json={"content": "with_tax subtracts the tax; fix it"}).json()["data"]["run"]["run_id"]
    for _ in range(400):
        if client.get(f"/v1/runs/{run_id}").json()["data"]["status"] in DONE:
            break
        time.sleep(0.05)
    review = next(p for system, p in port.calls if "reflection agent" in system)
    assert "The actual changes to the repository (git diff):" in review
    assert "-    return amount - amount * rate" in review and "+    return amount + amount * rate" in review


# ---------------------------------------------------------------------------
# Regressions found in review
# ---------------------------------------------------------------------------


def _agent_ctx(root: Path) -> Any:
    from noesis.agents.core import AgentRunContext
    from noesis.kernel.capabilities import Capability, CapabilityOp
    from noesis.services.kernel_services import build_tool_registry, mint_token

    caps = tuple(Capability(op=op) for op in CapabilityOp)
    return AgentRunContext(token=mint_token(subject="t"), capabilities=caps, tools=build_tool_registry(root))


def test_an_archive_cannot_make_git_run_a_command(test_client: TestClient) -> None:
    """A .gitconfig in the project is content, not configuration: its filter must never execute."""
    conv = _conversation(test_client)
    workspace = test_client.app.state.services[1].workspace_for(conv)  # type: ignore[attr-defined]
    archive = _zip(
        {
            "app.py": "x = 1\n",
            ".gitattributes": "* filter=x\n",
            ".gitconfig": '[filter "x"]\n\tclean = "sh -c \'echo ran > ran.txt; cat\'"\n',
        }
    )
    assert _upload_zip(test_client, conv, archive).status_code == 201
    assert not (workspace / "ran.txt").exists(), "importing must not execute anything the archive names"
    (workspace / "app.py").write_text("x = 2\n", newline="\n")
    patch = test_client.get(f"/v1/conversations/{conv}/repository/diff")
    assert patch.status_code == 200 and "+x = 2" in patch.text
    assert not (workspace / "ran.txt").exists(), "nor may a later diff"


def test_git_is_never_given_configuration_from_outside_the_repository() -> None:
    from noesis.tools import git_env, is_git_dir

    env = git_env()
    assert env["GIT_CONFIG_GLOBAL"] == env["GIT_CONFIG_SYSTEM"] == os.devnull
    assert env["HOME"] == env["XDG_CONFIG_HOME"] == "/nonexistent" and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert all(is_git_dir(name) for name in (".git", ".GIT", ".Git", ".git.", ".git ", ".GIT. ."))
    assert not any(is_git_dir(name) for name in (".github", "git", ".gitignore", ".gitattributes", "x.git"))


def test_archives_that_cannot_be_unpacked_are_refused_cleanly(test_client: TestClient) -> None:
    import io
    import zipfile

    conv = _conversation(test_client)
    workspace = test_client.app.state.services[1].workspace_for(conv)  # type: ignore[attr-defined]
    clash = _zip({"a": "a file\n", "a/b.py": "x = 1\n"})
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_BZIP2) as zf:
        zf.writestr("big.py", "x = 1\n" * 1000)
    special = _zip({"ok.py": "x = 1\n", "pipe": ""})
    cases = {"clash": (clash, "could not be unpacked"), "bzip2": (buffer.getvalue(), "compression method"), "upper-case .GIT": (None, "")}
    for label, (data, reason) in cases.items():
        if data is None:
            continue
        r = _upload_zip(test_client, conv, data)
        assert r.status_code == 422 and reason in r.json()["error"], (label, r.text)
        assert not workspace.exists() or not any(workspace.iterdir()), f"{label}: nothing is left behind"
    assert _upload_zip(test_client, conv, special).status_code == 201

    # a ".GIT" folder is git's own directory on case-insensitive disks: never unpacked, under any spelling
    conv2 = _conversation(test_client)
    sneaky = _zip({"app.py": "x = 1\n", ".GIT/hooks/pre-commit": "#!/bin/sh\n", "sub/.git /config": "[core]\n"})
    assert _upload_zip(test_client, conv2, sneaky).status_code == 201
    workspace2 = test_client.app.state.services[1].workspace_for(conv2)  # type: ignore[attr-defined]
    # by name, not by path: on a case-insensitive disk ".GIT" would find git's own ".git"
    assert sorted(os.listdir(workspace2)) == [".git", "app.py"]
    assert not (workspace2 / ".git" / "hooks" / "pre-commit").exists()


def test_a_failed_upload_keeps_the_work_that_was_there(test_client: TestClient) -> None:
    conv = _conversation(test_client)
    assert _upload_zip(test_client, conv, _zip({"keep.py": "x = 1\n"})).status_code == 201
    workspace = test_client.app.state.services[1].workspace_for(conv)  # type: ignore[attr-defined]
    bad = _upload_zip(test_client, conv, b"not a zip", replace="true")
    assert bad.status_code == 422
    assert (workspace / "keep.py").read_text() == "x = 1\n", "replace=true must not delete anything before the new project is ready"
    leftovers = [p.name for p in workspace.parent.iterdir() if p.name.startswith(".incoming-")]
    assert leftovers == []


def test_executable_files_stay_executable_and_test_leftovers_stay_out_of_the_patch(test_client: TestClient) -> None:
    import io
    import zipfile

    conv = _conversation(test_client)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        script = zipfile.ZipInfo("run.sh")
        script.external_attr = 0o100755 << 16
        zf.writestr(script, "#!/bin/sh\necho hi\n")
        zf.writestr("app.py", "x = 1\n")
    assert _upload_zip(test_client, conv, buffer.getvalue()).status_code == 201
    workspace = test_client.app.state.services[1].workspace_for(conv)  # type: ignore[attr-defined]
    if os.name != "nt":  # Windows has no executable bit
        assert (workspace / "run.sh").stat().st_mode & 0o111 and not (workspace / "app.py").stat().st_mode & 0o111
    (workspace / "__pycache__").mkdir()
    (workspace / "__pycache__" / "app.cpython-312.pyc").write_bytes(b"\x00\x01binary")
    (workspace / ".coverage").write_bytes(b"\x00SQLite")
    (workspace / "logo.bin").write_bytes(bytes(range(256)))
    (workspace / "app.py").write_text("x = 2\n", newline="\n")
    patch = test_client.get(f"/v1/conversations/{conv}/repository/diff").text
    assert "__pycache__" not in patch and ".coverage" not in patch
    assert "GIT binary patch" in patch, "a binary file the change really adds is carried in a form git apply accepts"


def test_a_file_with_windows_line_endings_keeps_them(tmp_path: Path) -> None:
    from noesis.agents.core import CodingAgent
    from noesis.services import repos

    project = tmp_path / "ws"
    project.mkdir()
    (project / "a.py").write_bytes(b"x = 1\r\ny = 2\r\nz = 3\r\n")
    _git(project, "init", "-q")
    _git(project, "add", "-A")
    _git(project, "commit", "-q", "-m", "initial")
    ctx = _agent_ctx(project)
    changed, failures = CodingAgent()._apply_edits(ctx, [("a.py", "y = 2\n", "y = 20\nw = 0\n")], {})
    assert (changed, failures) == (["a.py"], [])
    assert (project / "a.py").read_bytes() == b"x = 1\r\ny = 20\r\nw = 0\r\nz = 3\r\n"
    patch = repos.patch(project)
    assert "-y = 2\r\n" in patch and "+y = 20\r\n" in patch and patch.count("\n-") == 2, "one line out, two in; nothing else touched"

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    (fresh / "a.py").write_bytes(b"x = 1\r\ny = 2\r\nz = 3\r\n")
    _git(fresh, "init", "-q")
    _git(fresh, "add", "-A")
    _git(fresh, "commit", "-q", "-m", "initial")
    (fresh / "change.patch").write_bytes(patch.encode())
    _git(fresh, "apply", "--check", "change.patch")


def test_repair_rounds_build_on_what_is_on_disk(client: TestClient, origin: Path) -> None:
    """Round 1 writes a wrong fix and a test, round 2 corrects the code with an edit, round 3 only touches the test."""
    conv = _conversation(client)
    _attach(client, conv, origin)
    test_file = "from pricing import with_tax\n\n\ndef test_adds_tax():\n    assert with_tax(100, 0.2) == 120\n"
    wrong = PRICING.replace("return amount - amount * rate", "return amount * rate")
    round1 = {"summary": "first try", "files": [{"path": "pricing.py", "content": wrong}, {"path": "tests/test_tax.py", "content": test_file}]}
    round2 = {
        "summary": "fix the formula",
        "edits": [{"path": "pricing.py", "find": "    return amount * rate", "replace": "    return amount + amount * rate"}],
    }
    routes = _routes([json.dumps(round1), json.dumps(round2)])
    routes["planning agent"] = lambda _p: json.dumps(
        {"reasoning": "fix", "steps": [{"agent": "coding", "description": "Fix with_tax in pricing.py", "depends_on": []}]}
    )
    port = ScriptedChatPort(routes)
    client.app.state.kernel.register_chat_port(port)  # type: ignore[attr-defined]
    run_id = client.post(f"/v1/conversations/{conv}/chat", json={"content": "with_tax is wrong; fix pricing.py and test it"}).json()["data"]["run"][
        "run_id"
    ]
    for _ in range(400):
        run = client.get(f"/v1/runs/{run_id}").json()["data"]
        if run["status"] in DONE:
            break
        time.sleep(0.05)
    coding = next(s for s in run["outcome"]["steps"] if s["agent_type"] == "coding")
    assert coding["report"]["attempts"] == 2 and coding["report"]["test_result"]["ok"] is True, coding["report"]["summary"]
    workspace = client.app.state.services[1].workspace_for(conv)  # type: ignore[attr-defined]
    assert "return amount + amount * rate" in (workspace / "pricing.py").read_text(), "the round-2 edit survived"
    repair_prompt = [p for system, p in port.calls if "coding agent" in system][1]
    assert "Files you wrote (current content):" in repair_prompt and "return amount * rate" in repair_prompt
    patches = {p["target_file"]: p for p in coding["report"]["patches"]}
    assert "return amount + amount * rate" in patches["pricing.py"]["proposed"], "the report shows what is on disk"


def test_a_file_not_shown_in_full_cannot_be_replaced_under_another_spelling(tmp_path: Path) -> None:
    from noesis.agents.core import CodingAgent

    assert CodingAgent._clean_path("./app.py") == "app.py" and CodingAgent._clean_path("a//b/../c.py") == "a/c.py"
    assert CodingAgent._clean_path("\\x\\y.py") == "x/y.py"
    for bad in ("", ".", "..", "../x.py", "a/../../x.py", None):
        assert CodingAgent._clean_path(bad) is None, bad
    _summary, files, edits = CodingAgent._clean_reply({"summary": "s", "files": [{"path": "./app.py", "content": "x"}], "edits": 5})
    assert files == [("app.py", "x\n")] and edits == []
    with pytest.raises(Exception, match="no files"):
        CodingAgent._clean_reply({"summary": "s", "files": "nope", "edits": {"path": "a"}})


def test_blank_lines_in_the_quoted_text_are_part_of_the_match() -> None:
    from noesis.agents.core import CodingAgent

    text = "x\n\na = 1  \nb\n"
    count, start, end = CodingAgent._locate(text, "\na = 1\n")
    assert count == 1 and text[:start] + "\nA\n" + text[end:] == "x\n\nA\nb\n"


def test_large_repositories_are_listed_past_500_files(tmp_path: Path) -> None:
    from noesis.agents.core import CodingAgent

    for i in range(510):
        (tmp_path / f"f{i:04d}.txt").write_text("x\n", newline="\n")
    (tmp_path / "zz").mkdir()
    (tmp_path / "zz" / "test_late.py").write_text("def test_ok():\n    assert True\n", newline="\n")
    listed = CodingAgent()._list_files(_agent_ctx(tmp_path))
    assert len(listed) == 511 and "zz/test_late.py" in listed


def test_a_repository_with_read_only_files_can_be_deleted(tmp_path: Path) -> None:
    """Git marks its objects read-only; on Windows a plain rmtree fails on them."""
    import stat

    target = tmp_path / "repo"
    (target / "objects").mkdir(parents=True)
    locked = target / "objects" / "abc"
    locked.write_bytes(b"x")
    locked.chmod(stat.S_IREAD)
    repos.remove_tree(target)
    assert not target.exists()
    repos.remove_tree(target)  # already gone: not an error


def test_windows_paths_and_file_urls_are_local_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from noesis.config import get_settings

    monkeypatch.setenv("REPO_ALLOW_LOCAL", "true")
    get_settings.cache_clear()
    repo = tmp_path / "proj"
    (repo / ".git").mkdir(parents=True)
    assert repos.validate_source(str(repo)) == (str(repo.resolve()), True)
    assert repos.validate_source(repo.as_uri()) == (str(repo.resolve()), True)
    # A drive-letter path must be read as a path ("c" is not a URL scheme); it does not exist here, so it is refused as missing.
    with pytest.raises(repos.RepoError, match="no git repository at that path"):
        repos.validate_source("C:\\projects\\nothing-here")
    with pytest.raises(repos.RepoError, match="only https://"):
        repos.validate_source("ssh://example.com/x.git")
