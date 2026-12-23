"""Attaching a git repository to a conversation's workspace.

The clone is made by the API process (it needs the network); everything that
later *reads* the repository with git goes through :class:`GitTool`, which
runs git in the sandbox, because a repository's content is not trusted.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import zipfile
import zlib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

from noesis.config import Settings, get_settings
from noesis.logging import get_logger
from noesis.tools import GitTool, git_env, is_git_dir

log = get_logger(__name__)

CLONE_TIMEOUT_S = 180
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")


class RepoError(ValueError):
    """The repository cannot be attached; the message is safe to show to the user."""


def allowed_hosts(settings: Settings) -> list[str]:
    return [h.strip().lower() for h in settings.repo_clone_hosts.split(",") if h.strip()]


def remove_tree(path: Path, *, quiet: bool = False) -> None:
    """Delete a directory tree that may hold a git repository.

    Git marks its object files read-only, and Windows refuses to delete a
    read-only file, so a plain ``rmtree`` fails there on every repository.
    """

    def writable_then_retry(func: Any, target: str, exc: BaseException) -> None:
        if isinstance(exc, FileNotFoundError):
            return
        os.chmod(target, stat.S_IREAD | stat.S_IWRITE)
        func(target)

    try:
        shutil.rmtree(path, onexc=writable_then_retry)
    except FileNotFoundError:
        pass
    except OSError as exc:
        if not quiet:
            raise
        log.warning("repos.remove_failed", path=path.name, error=str(exc)[:160])


def local_roots(settings: Settings) -> list[str]:
    return [r.strip() for r in settings.repo_local_roots.split(",") if r.strip()]


def _inside_local_roots(path: Path, settings: Settings) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    for root in local_roots(settings):
        base = Path(root).expanduser().resolve()
        if resolved == base or base in resolved.parents:
            return True
    return False


def validate_source(url: str, settings: Settings | None = None) -> tuple[str, bool]:
    """Check a clone source.  Returns ``(source, is_local)`` or raises :class:`RepoError`."""
    settings = settings or get_settings()
    url = url.strip()
    if not url or url.startswith("-") or any(ch in url for ch in "\n\r\t ") or len(url) > 500:
        raise RepoError("that is not a repository address")
    parts = urlsplit(url)
    drive_path = re.match(r"^[A-Za-z]:[\\/]", url) is not None  # "C:\\projects\\shop" is a path, not a URL with scheme "c"
    if drive_path or parts.scheme in {"", "file"}:
        path = Path(url2pathname(parts.path) if parts.scheme == "file" and not drive_path else url).expanduser()
        if not settings.repo_allow_local and not _inside_local_roots(path, settings):
            roots = ", ".join(local_roots(settings))
            hint = f"a folder under {roots}" if roots else "none are configured here (REPO_LOCAL_ROOTS)"
            raise RepoError(f"only https:// addresses and local folders the operator allowed are accepted; allowed local folders: {hint}")
        if not (path / ".git").exists() and not (path / "HEAD").exists():
            raise RepoError("there is no git repository at that path")
        return str(path.resolve()), True
    if parts.scheme != "https":
        raise RepoError("only https:// repository addresses are accepted")
    if parts.username or parts.password:
        raise RepoError("leave credentials out of the address; only public repositories can be cloned")
    host = (parts.hostname or "").lower()
    hosts = allowed_hosts(settings)
    if "*" not in hosts and host not in hosts:
        raise RepoError(f"cloning from {host or 'that host'} is not allowed here; allowed: {', '.join(hosts) or 'none'} (REPO_CLONE_HOSTS)")
    return url, False


def _size_mb(root: Path) -> float:
    total = 0
    for base, _dirs, names in os.walk(root):
        for name in names:
            try:
                total += (Path(base) / name).stat().st_size
            except OSError:
                continue
    return total / (1024 * 1024)


def clone(url: str, dest: Path, *, ref: str | None = None, settings: Settings | None = None) -> None:
    """Shallow-clone ``url`` into the empty directory ``dest`` (blocking; run it in a thread)."""
    settings = settings or get_settings()
    source, is_local = validate_source(url, settings)
    if ref is not None and not _REF.match(ref):
        raise RepoError("that is not a branch or tag name")
    if shutil.which("git") is None:
        raise RepoError("git is not installed on this server")
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        f"protocol.file.allow={'always' if is_local else 'never'}",
        "clone",
        "--depth",
        "1",
        "--no-tags",
        "--single-branch",
    ]
    if ref:
        cmd += ["--branch", ref]
    cmd += ["--", Path(source).as_uri() if is_local else source, str(dest)]
    env = git_env()
    for key in ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "SSL_CERT_FILE", "GIT_SSL_CAINFO"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=CLONE_TIMEOUT_S, check=False, env=env)
    except subprocess.TimeoutExpired:
        remove_tree(dest, quiet=True)
        raise RepoError(f"the clone took longer than {CLONE_TIMEOUT_S} seconds") from None
    if proc.returncode != 0:
        remove_tree(dest, quiet=True)
        reason = (proc.stderr.strip().splitlines() or ["git clone failed"])[-1][:300]
        raise RepoError(f"could not clone the repository: {reason}")
    size = _size_mb(dest)
    if size > settings.repo_max_mb:
        remove_tree(dest, quiet=True)
        raise RepoError(f"the repository is {size:.0f} MB; the limit is {settings.repo_max_mb} MB (REPO_MAX_MB)")
    _exclude_artefacts(dest)
    log.info("repos.cloned", dest=dest.name, size_mb=round(size, 1))


MAX_ARCHIVE_FILES = 20_000


def import_archive(archive: Path, dest: Path, *, label: str, settings: Settings | None = None) -> None:
    """Turn an uploaded zip of a project into a repository in the empty directory ``dest`` (blocking).

    For working without the internet.  The archive is unpacked defensively
    (no absolute paths, no ``..``, no links, size and file-count limits), any
    ``.git`` it carries is left out, and a fresh repository with one commit is
    created so later changes can be shown as a patch.
    """
    settings = settings or get_settings()
    limit = settings.repo_max_mb * 1024 * 1024
    try:
        zf = zipfile.ZipFile(archive)
    except (zipfile.BadZipFile, OSError):
        raise RepoError("that file is not a zip archive") from None
    kept = 0
    try:
        with zf:
            members = [m for m in zf.infolist() if not m.is_dir() and not m.filename.replace("\\", "/").endswith("/")]
            if len(members) > MAX_ARCHIVE_FILES:
                raise RepoError(f"the archive has {len(members)} files; the limit is {MAX_ARCHIVE_FILES}")
            if sum(m.file_size for m in members) > limit:
                raise RepoError(f"the archive unpacks to more than {settings.repo_max_mb} MB (REPO_MAX_MB)")
            if any(m.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for m in members):
                # Python does not bound the output of one bzip2/LZMA read, so a small archive could exhaust memory.
                raise RepoError("the archive uses a compression method that is not accepted; create it as a normal (deflate) zip")
            names = [m.filename.replace("\\", "/") for m in members]
            tops = {n.split("/", 1)[0] for n in names}
            # "project-main/..." as produced by download buttons: drop the single top folder.
            strip = f"{next(iter(tops))}/" if len(tops) == 1 and all("/" in n for n in names) else ""
            dest.mkdir(parents=True, exist_ok=True)
            root = dest.resolve()
            written = 0
            for member, name in zip(members, names, strict=True):
                rel = name[len(strip) :] if strip else name
                parts = [p for p in rel.split("/") if p]
                if not parts or any(is_git_dir(p) for p in parts):
                    continue
                mode = member.external_attr >> 16
                if rel.startswith("/") or ".." in parts or (stat.S_IFMT(mode) != 0 and not stat.S_ISREG(mode)):
                    raise RepoError(f"the archive contains an entry that is not allowed: {name[:120]}")
                target = (root / Path(*parts)).resolve()
                if root not in target.parents:
                    raise RepoError(f"the archive contains an entry that is not allowed: {name[:120]}")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src, target.open("wb") as out:
                    # Count what is really written: the sizes an archive declares are only a claim.
                    while chunk := src.read(1024 * 1024):
                        written += len(chunk)
                        if written > limit:
                            raise RepoError(f"the archive unpacks to more than {settings.repo_max_mb} MB (REPO_MAX_MB)")
                        out.write(chunk)
                if mode & 0o111:
                    target.chmod(0o755)  # scripts stay runnable
                kept += 1
    except RepoError:
        remove_tree(dest, quiet=True)
        raise
    except (OSError, RuntimeError, NotImplementedError, EOFError, zipfile.BadZipFile, zlib.error) as exc:
        # Encrypted or damaged entries, or names that clash (a file "a" and a file "a/b").
        remove_tree(dest, quiet=True)
        raise RepoError(f"the archive could not be unpacked ({type(exc).__name__}); is it encrypted or damaged?") from None
    if kept == 0:
        remove_tree(dest, quiet=True)
        raise RepoError("the archive has no files")
    git = GitTool(dest)
    steps = (
        ("init", "--quiet", "--initial-branch=main"),
        ("config", "noesis.source", f"uploaded: {label[:120]}"),
        ("add", "--all"),
        ("-c", "user.name=Noesis", "-c", "user.email=noesis@localhost", "commit", "--quiet", "--message", f"Imported {label[:120]}"),
    )
    for args in steps:
        code, _out, err = git._git(*args)
        if code != 0:
            remove_tree(dest, quiet=True)
            raise RepoError(f"could not prepare the project: {(err.strip().splitlines() or ['git failed'])[-1][:200]}")
    _exclude_artefacts(dest)
    log.info("repos.imported", dest=dest.name, files=kept)


# Left behind by test runs; never part of a change, whatever the project's own .gitignore says.
_ARTEFACTS = ("__pycache__/", "*.py[cod]", ".pytest_cache/", ".coverage", ".coverage.*", "htmlcov/", ".noesis-tmp/", "noesis-changes.patch")


def _exclude_artefacts(workspace: Path) -> None:
    info = workspace / ".git" / "info"
    try:
        info.mkdir(parents=True, exist_ok=True)
        with (info / "exclude").open("a", encoding="utf-8") as fh:
            fh.write("\n# added by Noesis\n" + "\n".join(_ARTEFACTS) + "\n")
    except OSError as exc:  # pragma: no cover - the diff then just lists those files
        log.warning("repos.exclude_failed", error=str(exc)[:120])


def describe(workspace: Path) -> dict[str, Any]:
    """What is attached to a workspace and what has changed in it (blocking: runs git in the sandbox)."""
    if not (workspace / ".git").exists():
        return {"attached": False}
    git = GitTool(workspace)
    _c1, head, _e1 = git._git("rev-parse", "HEAD")
    _c2, branch, _e2 = git._git("rev-parse", "--abbrev-ref", "HEAD")
    _c3, origin, _e3 = git._git("config", "--get", "remote.origin.url")
    if not origin.strip():
        _c4, origin, _e4 = git._git("config", "--get", "noesis.source")
    status = git.invoke({"operation": "status"})
    stat = status.structured if status.success else {"files_changed": 0, "insertions": 0, "deletions": 0, "files": []}
    shown = origin.strip()
    if shown.startswith("file://"):
        shown = url2pathname(urlsplit(shown).path)
    return {"attached": True, "url": shown, "branch": branch.strip(), "head": head.strip(), **stat}


MAX_PATCH_CHARS = 20_000_000


def patch(workspace: Path) -> str:
    """The changes against HEAD as a complete patch (blocking).  Never a truncated one: that would not apply."""
    result = GitTool(workspace, max_patch_chars=MAX_PATCH_CHARS).invoke({"operation": "diff"})
    if not result.success:
        raise RepoError(result.stderr or "could not read the changes")
    if (result.structured or {}).get("truncated"):
        raise RepoError("the changes are too large to download as one patch")
    return result.stdout


__all__ = ["RepoError", "allowed_hosts", "clone", "describe", "import_archive", "local_roots", "patch", "remove_tree", "validate_source"]
