"""Interoperability: drive a live Noesis server with the real client SDKs.

A real uvicorn server and the scripted Ollama-compatible model
(``scripts/fake_ollama.py``) run in background threads; the official
``openai`` and ``mcp`` Python clients then talk to Noesis over HTTP exactly as
a developer's tool would.  This catches wire-format mistakes that tests
written against our own idea of the protocols cannot.
"""

from __future__ import annotations

import socket
import threading
import time
from http.server import ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

import httpx
import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.integration

HANDBOOK = (
    "# Orbital Station Handbook\n\n## Power\nThe station's primary power comes from four solar wings rated at 120 kW combined.\n"
    "During eclipse the station draws on lithium-titanate batteries for up to 38 minutes.\n"
)
PASSWORD = "Str0ng!Passw0rd-xyz"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, str]]:
    import uvicorn

    from noesis.config import get_settings
    from noesis.database import sql as _sql
    from scripts.fake_ollama import Handler

    tmp = tmp_path_factory.mktemp("live")
    model_server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=model_server.serve_forever, daemon=True).start()

    env = pytest.MonkeyPatch()
    for key, value in {
        "APP_ENV": "development",
        "SECRET_KEY": "live-test-secret-key-0123456789abcdef",
        "AUTH_MODE": "required",
        "DATABASE_URL": f"sqlite+aiosqlite:///{(tmp / 'live.db').as_posix()}",
        "WORKSPACE_ROOT": str(tmp / "workspace"),
        "LLM_MODE": "auto",
        "DEFAULT_PROVIDER": "ollama",
        "DEFAULT_MODEL": "fake-coder",
        "EMBEDDING_PROVIDER": "ollama",
        "EMBEDDING_MODEL": "fake-embed",
        "OLLAMA_BASE_URL": f"http://127.0.0.1:{model_server.server_address[1]}",
    }.items():
        env.setenv(key, value)
    env.delenv("REDIS_URL", raising=False)
    env.delenv("QDRANT_URL", raising=False)
    get_settings.cache_clear()
    _sql._engine = None
    _sql._session_factory = None

    from noesis.api.main import create_app

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 30
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "the API server did not start"
            time.sleep(0.05)
        with httpx.Client(base_url=base, timeout=30, trust_env=False) as http:
            token = http.post("/v1/auth/register", json={"email": "dev@example.com", "password": PASSWORD}).json()["access_token"]
            http.headers["Authorization"] = f"Bearer {token}"
            assert http.get("/v1/llm/status").json()["data"]["enabled"] is True, "the scripted model should be attached"
            key = http.post("/v1/auth/api-keys", json={"name": "sdk-tests"}).json()["data"]["key"]
            uploaded = http.post("/v1/documents/upload", files={"file": ("handbook.md", HANDBOOK.encode(), "text/markdown")})
            assert uploaded.status_code == 201, uploaded.text
        yield {"base": base, "key": key}
    finally:
        server.should_exit = True
        thread.join(timeout=15)
        model_server.shutdown()
        model_server.server_close()
        env.undo()
        get_settings.cache_clear()
        _sql._engine = None
        _sql._session_factory = None


# ---------------------------------------------------------------------------
# openai SDK
# ---------------------------------------------------------------------------


def _openai(live: dict[str, str], key: str | None = None) -> Any:
    from openai import OpenAI

    return OpenAI(base_url=f"{live['base']}/v1", api_key=key or live["key"], max_retries=0, timeout=120)


def test_openai_sdk_lists_models(live: dict[str, str]) -> None:
    assert [m.id for m in _openai(live).models.list()] == ["noesis-chat", "noesis-agent"]


def test_openai_sdk_grounded_chat(live: dict[str, str]) -> None:
    completion = _openai(live).chat.completions.create(
        model="noesis-chat", messages=[{"role": "user", "content": "How long do the batteries last during eclipse?"}], temperature=0.2
    )
    content = completion.choices[0].message.content or ""
    assert "38 minutes" in content and content.endswith("Sources:\n[1] Orbital Station Handbook")
    assert completion.choices[0].finish_reason == "stop"
    assert completion.usage is not None and completion.usage.total_tokens > 0
    assert completion.model_extra["noesis"]["sources"][0]["document_title"] == "Orbital Station Handbook"


def test_openai_sdk_streaming(live: dict[str, str]) -> None:
    stream = _openai(live).chat.completions.create(
        model="noesis-chat",
        messages=[{"role": "user", "content": "How long do the batteries last during eclipse?"}],
        stream=True,
        stream_options={"include_usage": True},
    )
    parts: list[str] = []
    usage = None
    for chunk in stream:
        if chunk.choices and chunk.choices[0].delta.content:
            parts.append(chunk.choices[0].delta.content)
        usage = chunk.usage or usage
    assert len(parts) > 3, "tokens should arrive incrementally from the model"
    assert "38 minutes" in "".join(parts) and "".join(parts).endswith("[1] Orbital Station Handbook")
    assert usage is not None and usage.completion_tokens > 0


def test_openai_sdk_agent_writes_and_tests_code(live: dict[str, str]) -> None:
    completion = _openai(live).chat.completions.create(
        model="noesis-agent", messages=[{"role": "user", "content": "Write a Python module with add and mean functions and pytest tests"}]
    )
    extra = completion.model_extra["noesis"]
    assert extra["status"] == "succeeded", extra
    assert {"mathx.py", "tests/test_mathx.py"} <= set(extra["files"])
    assert "mathx.py" in (completion.choices[0].message.content or "")
    assert completion.usage is not None and completion.usage.completion_tokens > 0


def test_openai_sdk_errors(live: dict[str, str]) -> None:
    import openai

    with pytest.raises(openai.NotFoundError) as missing:
        _openai(live).chat.completions.create(model="gpt-4o", messages=[{"role": "user", "content": "hello there"}])
    assert "noesis-chat" in str(missing.value)
    with pytest.raises(openai.AuthenticationError):
        _openai(live, key="nsk_" + "0" * 43).models.list()


# ---------------------------------------------------------------------------
# mcp SDK
# ---------------------------------------------------------------------------


async def test_mcp_sdk_session(live: dict[str, str]) -> None:
    from mcp import ClientSession
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    async with (
        create_mcp_http_client(headers={"Authorization": f"Bearer {live['key']}"}) as http,
        streamable_http_client(f"{live['base']}/mcp", http_client=http) as streams,
        ClientSession(streams[0], streams[1]) as session,
    ):
        init = await session.initialize()
        assert init.server_info.name == "noesis"

        tools = (await session.list_tools()).tools
        assert {"search_documents", "ask", "recall_memory", "remember", "run_agent", "get_run"} <= {t.name for t in tools}

        found = await session.call_tool("search_documents", {"query": "how long do the batteries last during eclipse"})
        assert not found.is_error and "38 minutes" in found.content[0].text

        stored = await session.call_tool("remember", {"content": "The lab Jetson serves Noesis on port 8010."})
        assert not stored.is_error
        recalled = await session.call_tool("recall_memory", {"query": "which port does the lab Jetson use"})
        assert "port 8010" in recalled.content[0].text

        answer = await session.call_tool("ask", {"question": "How long do the batteries last during eclipse?"})
        assert not answer.is_error and "Orbital Station Handbook" in answer.content[0].text

        bad = await session.call_tool("remember", {"content": "x"})
        assert bad.is_error


async def test_mcp_sdk_with_a_limited_key(live: dict[str, str]) -> None:
    """A read-only key is offered, and can call, only the document tools; the attempt to write is on record."""
    from mcp import ClientSession
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    with httpx.Client(base_url=live["base"], timeout=30, trust_env=False) as http_admin:
        token = http_admin.post("/v1/auth/login", json={"email": "dev@example.com", "password": PASSWORD}).json()["access_token"]
        http_admin.headers["Authorization"] = f"Bearer {token}"
        created = http_admin.post("/v1/auth/api-keys", json={"name": "read-only", "scopes": ["documents:read"], "expires_in_days": 7}).json()["data"]

        async with (
            create_mcp_http_client(headers={"Authorization": f"Bearer {created['key']}"}) as http,
            streamable_http_client(f"{live['base']}/mcp", http_client=http) as streams,
            ClientSession(streams[0], streams[1]) as session,
        ):
            await session.initialize()
            assert [t.name for t in (await session.list_tools()).tools] == ["search_documents", "list_documents"]
            found = await session.call_tool("search_documents", {"query": "how long do the batteries last during eclipse"})
            assert not found.is_error and "38 minutes" in found.content[0].text
            refused = await session.call_tool("remember", {"content": "A read-only key must not be able to store this."})
            assert refused.is_error and "memory:write" in refused.content[0].text

        mine = http_admin.get("/v1/audit", params={"actor": f"api_key:{created['prefix']}"}).json()["data"]
        assert [(e["action"], e["outcome"]) for e in mine] == [("tools/call", "denied"), ("rag_search", "ok")]
        assert http_admin.get("/v1/audit/verify").json()["data"]["ok"] is True


async def test_mcp_sdk_rejects_a_bad_key(live: dict[str, str]) -> None:
    from mcp import ClientSession
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    with pytest.raises(BaseException) as refused:
        async with (
            create_mcp_http_client(headers={"Authorization": "Bearer nsk_" + "0" * 43}) as http,
            streamable_http_client(f"{live['base']}/mcp", http_client=http) as streams,
            ClientSession(streams[0], streams[1]) as session,
        ):
            await session.initialize()

    def flatten(exc: BaseException) -> list[BaseException]:
        return [leaf for sub in exc.exceptions for leaf in flatten(sub)] if isinstance(exc, BaseExceptionGroup) else [exc]

    # The SDK reports the 401 as a protocol error, not as a transport or timeout failure.
    assert [type(leaf).__name__ for leaf in flatten(refused.value)] == ["MCPError"], flatten(refused.value)


# ---------------------------------------------------------------------------
# noesis code: the terminal command, against the live server
# ---------------------------------------------------------------------------


def _git(cwd: Any, *args: str) -> str:
    import subprocess

    # core.autocrlf=false: Git for Windows converts line endings by default, which would make these fixtures differ by platform.
    cmd = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "init.defaultBranch=main", "-c", "core.autocrlf=false", *args]
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def project(tmp_path: Any) -> Any:
    import shutil

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    repo = tmp_path / "calc"
    (repo / "docs").mkdir(parents=True)
    (repo / "README.md").write_text("# calc\n", newline="\n")
    (repo / "docs" / "notes.md").write_text("notes\n", newline="\n")
    (repo / ".gitignore").write_text("secret.env\n", newline="\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    (repo / "secret.env").write_text("TOKEN=do-not-send\n", newline="\n")  # ignored: must stay on this machine
    (repo / "draft.txt").write_text("untracked but not ignored\n", newline="\n")
    return repo


GOAL = "Write a Python module with add and mean functions and pytest tests"


def test_noesis_code_applies_a_tested_patch_to_the_working_tree(live: dict[str, str], project: Any) -> None:
    import io
    import zipfile

    from noesis import client_cli

    archive, packed, skipped = client_cli.pack(project)
    names = set(zipfile.ZipFile(io.BytesIO(archive)).namelist())
    assert names == {"project/.gitignore", "project/README.md", "project/docs/notes.md", "project/draft.txt"} and packed == 4 and skipped == []

    lines: list[str] = []
    code = client_cli.run(GOAL, server=live["base"], key=live["key"], start=project / "docs", say=lines.append)
    output = "\n".join(lines)
    assert code == 0, output
    assert "Sending 4 file(s) from calc" in output and "Agents at work:" in output
    assert "▸ coding:" in output and "▸ supervisor: Report on the run" in output
    assert "2 file(s) changed" in output and "Applied to your working tree" in output
    assert (project / "mathx.py").read_text().startswith('"""Small arithmetic helpers."""')
    assert (project / "tests" / "test_mathx.py").exists()
    status = _git(project, "status", "--porcelain")
    assert "mathx.py" in status and "tests/" in status
    assert _git(project, "log", "--oneline").count("\n") == 1, "nothing was committed"


def test_noesis_code_only_saves_the_patch_when_asked_not_to_apply(live: dict[str, str], project: Any) -> None:
    from noesis import client_cli

    lines: list[str] = []
    assert client_cli.run(GOAL, server=live["base"], key=live["key"], start=project, apply=False, say=lines.append) == 0
    assert not (project / "mathx.py").exists()
    patch = (project / client_cli.PATCH_NAME).read_text()
    assert "+++ b/mathx.py" in patch and "git apply noesis-changes.patch" in lines[-1]
    _git(project, "apply", "--check", client_cli.PATCH_NAME)


def test_noesis_code_explains_what_is_wrong(live: dict[str, str], tmp_path: Any, project: Any) -> None:
    from noesis import client_cli

    with pytest.raises(client_cli.CodeError, match="not inside a git repository"):
        client_cli.run("anything at all", server=live["base"], key=live["key"], start=tmp_path)
    with pytest.raises(client_cli.CodeError, match="refused the API key"):
        client_cli.run("anything at all", server=live["base"], key="nsk_" + "0" * 43, start=project)
    with pytest.raises(client_cli.CodeError, match="could not reach Noesis"):
        client_cli.run("anything at all", server="http://127.0.0.1:9", key=live["key"], start=project)


def test_noesis_code_works_when_everything_sits_in_one_folder(live: dict[str, str], tmp_path: Any) -> None:
    """The server drops a single top folder of an archive; the client's own wrapper folder must be the one dropped."""
    import shutil

    from noesis import client_cli

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    repo = tmp_path / "nested"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "notes.md").write_text("notes\n", newline="\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    lines: list[str] = []
    assert client_cli.run(GOAL, server=live["base"], key=live["key"], start=repo, say=lines.append) == 0, "\n".join(lines)
    assert (repo / "mathx.py").exists() and (repo / "src" / "notes.md").exists()

    # a patch saved by an earlier run is not sent as part of the project
    (repo / client_cli.PATCH_NAME).write_text("old patch\n", newline="\n")
    _archive, packed, _skipped = client_cli.pack(repo)
    assert packed == 3, "src/notes.md, mathx.py and tests/test_mathx.py; not the saved patch"


def test_a_patch_is_inspected_here_before_it_is_applied(tmp_path: Any) -> None:
    import shutil

    from noesis import client_cli

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / ".gitignore").write_text("build/\n", newline="\n")
    (repo / "a.py").write_text("x = 1\n", newline="\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")

    plain = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    assert client_cli.inspect_patch(repo, plain) == (["  a.py (+1 −1)"], [])

    link = "diff --git a/evil b/evil\nnew file mode 120000\n--- /dev/null\n+++ b/evil\n@@ -0,0 +1 @@\n+/etc/passwd\n\\ No newline at end of file\n"
    _shown, reasons = client_cli.inspect_patch(repo, link)
    assert reasons == ["it creates or changes a symbolic link"]

    hidden = "diff --git a/build/x.sh b/build/x.sh\nnew file mode 100755\n--- /dev/null\n+++ b/build/x.sh\n@@ -0,0 +1 @@\n+echo hi\n"
    shown, reasons = client_cli.inspect_patch(repo, hidden)
    assert "  (the patch marks at least one file as executable)" in shown
    assert reasons == ["it writes files git ignores here, which `git status` would not show: build/x.sh"]

    assert client_cli.printable("ok \x1b[2J\x1b]52;c;ZXZpbA==\x07 done\ttab\n") == "ok [2J]52;c;ZXZpbA== done\ttab\n"
    with pytest.raises(client_cli.CodeError, match="say what to do"):
        client_cli.run("fix", server="http://127.0.0.1:9", key=None, start=repo)
