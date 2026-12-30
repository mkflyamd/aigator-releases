"""SkillRepository: the local git history of one shared skill. This is the only module that runs git.

Everything git sees is pinned: no inherited GIT_* variables, no user or system config, no hooks, no filters,
no line-ending changes. A publish writes exactly the shared file set into a fresh work tree, stages those
paths and nothing else, and refuses to continue unless the committed tree is that set and hashes to the
same files_digest. Untrusted bundles are only ever fetched into a throwaway bare repository and read with
cat-file; nothing from them is checked out.
"""

import hashlib
import os
import platform
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from config import GATOR_DIR
from marketplace.permissions import files_digest

from . import bundle
from .errors import ShareError

REPOS_DIR = GATOR_DIR / "skill-repos"
GIT_TIMEOUT = 60
_NO_REPLY_EMAIL = "noreply@aigator.invalid"
_HEX40 = re.compile(r"[0-9a-f]{40}")
_TAG = re.compile(r"v([1-9][0-9]*)")
_FILE_MODE = "100644"
_HISTORY_MISMATCH = "History does not match the published skill."
_INSTALL = {
    "windows": {"url": "https://git-scm.com/download/win", "label": "Git for Windows"},
    "macos": {
        "url": "https://git-scm.com/download/mac",
        "label": "the Xcode command-line tools (run xcode-select --install) or Homebrew (brew install git)",
    },
    "linux": {"url": "https://git-scm.com/download/linux", "label": "your system package manager"},
}
_status_cache: dict | None = None


class GitMissing(ShareError):
    def __init__(self, install: dict):
        super().__init__("git_missing", "Publishing needs Git.")
        self.install = install


def _platform_key() -> str:
    system = platform.system()
    return "windows" if system == "Windows" else "macos" if system == "Darwin" else "linux"


def _path_dirs() -> list[str]:
    return [d for d in os.environ.get("PATH", "").split(os.pathsep) if d and os.path.isabs(d)]


def _find_git(skip: tuple[str, ...] = ()) -> str | None:
    """First git on PATH. Never the current directory, which Windows searches first by default."""
    names = ("git.exe",) if os.name == "nt" else ("git",)
    for directory in _path_dirs():
        for name in names:
            candidate = os.path.join(directory, name)
            if candidate in skip:
                continue
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def _macos_tools_installed() -> bool:
    """/usr/bin/git on macOS is a shim that opens an install dialog when the tools are missing, so ask xcode-select."""
    try:
        done = subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def git_status(refresh: bool = False) -> dict:
    """{available, path, version, install}. On macOS no git process starts unless the tools or another git exist."""
    global _status_cache
    if _status_cache is not None and not refresh:
        return _status_cache
    key = _platform_key()
    path = None
    if key == "macos":
        path = _find_git() if _macos_tools_installed() else _find_git(skip=("/usr/bin/git",))
    else:
        path = _find_git()
    version = ""
    if path:
        try:
            done = subprocess.run(
                [path, "--version"], capture_output=True, timeout=10, env=_bare_env(), creationflags=_NO_WINDOW
            )
            version = done.stdout.decode("utf-8", "replace").strip() if done.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            version = ""
        if not version:
            path = None
    _status_cache = {"available": bool(path), "path": path, "version": version, "install": _INSTALL[key]}
    return _status_cache


def require_git(refresh: bool = True) -> str:
    status = git_status(refresh=refresh)
    if not status["available"]:
        raise GitMissing(status["install"])
    return status["path"]


_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _bare_env() -> dict:
    return {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}


def _pins() -> dict:
    """Empty config, hooks directory, attributes and ignore files that every git invocation points at."""
    base = REPOS_DIR / ".pins"
    hooks = base / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    out = {"hooks": hooks}
    for name in ("config", "attributes", "ignore"):
        target = base / name
        if not target.exists():
            target.write_bytes(b"")
        out[name] = target
    return out


def _git_env() -> dict:
    pins = _pins()
    env = _bare_env()
    env.update(
        HOME=str(pins["hooks"].parent),
        USERPROFILE=str(pins["hooks"].parent),
        XDG_CONFIG_HOME=str(pins["hooks"].parent),
        GIT_CONFIG_GLOBAL=str(pins["config"]),
        GIT_CONFIG_SYSTEM=str(pins["config"]),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_LFS_SKIP_SMUDGE="1",
        GIT_LITERAL_PATHSPECS="1",
        GIT_OPTIONAL_LOCKS="0",
        LC_ALL="C",
    )
    return env


def _git_options() -> list[str]:
    pins = _pins()
    pairs = {
        "core.hooksPath": str(pins["hooks"]),
        "core.attributesFile": str(pins["attributes"]),
        "core.excludesFile": str(pins["ignore"]),
        "core.autocrlf": "false",
        "core.safecrlf": "false",
        "core.fileMode": "false",
        "core.symlinks": "false",
        "core.fsmonitor": "false",
        "core.protectNTFS": "true",
        "core.protectHFS": "true",
        "protocol.file.allow": "never",
        "transfer.fsckObjects": "true",
        "fetch.fsckObjects": "true",
        "submodule.recurse": "false",
        "gc.auto": "0",
        "maintenance.auto": "false",
        "commit.gpgsign": "false",
        "tag.gpgsign": "false",
    }
    options: list[str] = []
    for key, value in pairs.items():
        options += ["-c", f"{key}={value}"]
    return options


def _run(args: list[str], *, cwd: Path | None = None, stdin: bytes | None = None, env_extra: dict | None = None) -> bytes:
    path = require_git(refresh=False)
    env = _git_env()
    env.update(env_extra or {})
    try:
        done = subprocess.run(
            [path, *_git_options(), *args],
            cwd=str(cwd) if cwd else None,
            input=stdin,
            capture_output=True,
            timeout=GIT_TIMEOUT,
            env=env,
            creationflags=_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as err:
        raise ShareError("git_failed", "Git took too long, so nothing was shared.") from err
    except OSError as err:
        raise ShareError("git_failed", "Git could not be started, so nothing was shared.") from err
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ShareError("git_failed", f"Git failed: {detail[-1][:200] if detail else 'unknown error'}")
    return done.stdout


def git_tree_sha(files: dict[str, bytes]) -> str:
    """The git tree id for these files, computed without git. Every file is a regular 100644 blob."""

    def blob(data: bytes) -> bytes:
        return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).digest()

    def tree(node: dict) -> bytes:
        entries = []
        for name, child in node.items():
            if isinstance(child, dict):
                entries.append((name + "/", b"40000 " + name.encode("utf-8") + b"\0" + tree(child)))
            else:
                entries.append((name, b"100644 " + name.encode("utf-8") + b"\0" + blob(child)))
        body = b"".join(raw for _, raw in sorted(entries, key=lambda item: item[0].encode("utf-8")))
        return hashlib.sha1(b"tree %d\0" % len(body) + body, usedforsecurity=False).digest()

    root: dict = {}
    for path, data in files.items():
        parts = path.split("/")
        node = root
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = data
    return tree(root).hex() if root else hashlib.sha1(b"tree 0\0", usedforsecurity=False).hexdigest()


def _check_paths(files: dict[str, bytes]) -> None:
    for path in files:
        parts = path.split("/")
        if (
            not path
            or "\\" in path
            or "\0" in path
            or path.startswith("/")
            or any(part in ("", ".", "..") or part.lower() == ".git" for part in parts)
            or re.match(r"[A-Za-z]:", path)
        ):
            raise ShareError("invalid", "A file in this skill has a name that cannot be shared.")


def _read_tree(repo_dir: Path, tree: str) -> dict[str, bytes]:
    """The {path: bytes} of a committed tree. Anything but plain files (links, submodules) is refused."""
    listing = _run(["ls-tree", "-r", "-z", "--full-tree", tree], cwd=repo_dir)
    shas: dict[str, str] = {}
    for record in filter(None, listing.split(b"\0")):
        meta, _, raw_path = record.partition(b"\t")
        mode, kind, sha = meta.decode("ascii", "replace").split(" ")
        if kind != "blob" or mode != _FILE_MODE:
            raise ShareError("history_mismatch", _HISTORY_MISMATCH)
        shas[raw_path.decode("utf-8", "replace")] = sha
    return _read_blobs(repo_dir, shas)


def _read_blobs(repo_dir: Path, shas: dict[str, str]) -> dict[str, bytes]:
    if not shas:
        return {}
    request = "".join(f"{sha}\n" for sha in shas.values()).encode("ascii")
    out = _run(["cat-file", "--batch"], cwd=repo_dir, stdin=request)
    files: dict[str, bytes] = {}
    pos = 0
    for path in shas:
        end = out.index(b"\n", pos)
        header = out[pos:end].split(b" ")
        if len(header) != 3 or header[1] != b"blob":
            raise ShareError("history_mismatch", _HISTORY_MISMATCH)
        size = int(header[2])
        files[path] = out[end + 1 : end + 1 + size]
        pos = end + 1 + size + 1
    return files


def _identity(author: str) -> str:
    cleaned = re.sub(r"[<>\r\n\0]", "", author or "").strip()
    return cleaned[:100] or "AI Gator"


def _epoch(created_at: str) -> str:
    when = datetime.fromisoformat(created_at)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return f"{int(when.timestamp())} +0000"


class SkillRepository:
    def __init__(self, skill_id: str, root: Path | None = None):
        if not bundle.valid_share_name(skill_id):
            raise ShareError("invalid", "That skill name cannot be shared.")
        self.skill_id = skill_id
        self.dir = (root or REPOS_DIR) / skill_id

    def _ensure(self) -> None:
        if not (self.dir / ".git").is_dir():
            self.dir.mkdir(parents=True, exist_ok=True)
            _run(["init", "--quiet", "--object-format=sha1", "--initial-branch=main", str(self.dir)])
        info = self.dir / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_bytes(b"* -text -filter -ident -eol\n")

    def _wipe_work_tree(self) -> None:
        for child in self.dir.iterdir():
            if child.name == ".git":
                continue
            if child.is_dir() and not child.is_symlink():
                _remove_tree(child)
            else:
                child.unlink()

    def _tags(self) -> dict[int, str]:
        out = _run(["for-each-ref", "--format=%(refname:strip=2) %(objectname)", "refs/tags"], cwd=self.dir)
        tags = {}
        for line in out.decode("ascii", "replace").splitlines():
            name, _, sha = line.partition(" ")
            match = _TAG.fullmatch(name)
            if match:
                tags[int(match.group(1))] = sha
        return tags

    def commit_version(self, version: int, files: dict[str, bytes], *, author: str, created_at: str) -> dict:
        """Commit exactly `files` as version `version` and tag it v<version>.

        Returns {commit, tree, parent}. Raises before anything is uploaded when the committed tree is not
        the shared file set or does not hash to the same files_digest.
        """
        _check_paths(files)
        self._ensure()
        self._wipe_work_tree()
        for path, data in files.items():
            target = self.dir.joinpath(*path.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

        _run(["read-tree", "--empty"], cwd=self.dir)
        if files:
            names = b"".join(path.encode("utf-8") + b"\0" for path in sorted(files))
            _run(["add", "--force", "--pathspec-from-file=-", "--pathspec-file-nul"], cwd=self.dir, stdin=names)
        tree = _run(["write-tree"], cwd=self.dir).decode("ascii").strip()
        committed = _read_tree(self.dir, tree)
        if set(committed) != set(files):
            raise ShareError("history_mismatch", "The saved history does not list the same files as the skill, so nothing was shared.")
        if files_digest(committed) != files_digest(files) or tree != git_tree_sha(files):
            raise ShareError("history_mismatch", "The saved history does not match the skill's files, so nothing was shared.")

        tags = self._tags()
        parents = [n for n in tags if n < version]
        parent = tags[max(parents)] if parents else None
        stamp, name = _epoch(created_at), _identity(author)
        env = {
            "GIT_AUTHOR_NAME": name,
            "GIT_AUTHOR_EMAIL": _NO_REPLY_EMAIL,
            "GIT_AUTHOR_DATE": stamp,
            "GIT_COMMITTER_NAME": name,
            "GIT_COMMITTER_EMAIL": _NO_REPLY_EMAIL,
            "GIT_COMMITTER_DATE": stamp,
        }
        args = ["commit-tree", tree, "-m", f"Version {version}"]
        if parent:
            args[2:2] = ["-p", parent]
        commit = _run(args, cwd=self.dir, env_extra=env).decode("ascii").strip()

        updates = [f"delete refs/tags/v{number}\n" for number in tags if number > version]
        updates += [f"update refs/tags/v{version} {commit}\n", f"update refs/heads/main {commit}\n"]
        _run(["update-ref", "--stdin"], cwd=self.dir, stdin="".join(updates).encode("ascii"))
        return {"commit": commit, "tree": tree, "parent": parent}

    def drop_tags(self, numbers) -> None:
        """Forget local tags for versions that were attempted but never published under that number."""
        if not numbers:
            return
        tags = self._tags()
        updates = [f"delete refs/tags/v{n}\n" for n in numbers if n in tags]
        if updates:
            _run(["update-ref", "--stdin"], cwd=self.dir, stdin="".join(updates).encode("ascii"))

    def create_bundle(self, version: int) -> dict:
        """The history of v<version> as one immutable bundle: {data, base}. `base` is the version the bundle builds
        on (an incremental bundle, with that version's tag as a prerequisite) or 0 for a full bundle."""
        tags = self._tags()
        if version not in tags:
            raise ShareError("not_found", "That version has no saved history.")
        before = [n for n in tags if n < version]
        base = max(before) if before else 0
        args = ["bundle", "create", "-", f"refs/tags/v{version}"]
        if base:
            args.append(f"^refs/tags/v{base}")
        data = _run(args, cwd=self.dir)
        return {"data": data, "base": base}


def verify_history(bundles: list[bytes], commit: str, digest: str) -> None:
    """Apply the incremental bundles, oldest first, in a throwaway repository and require that `commit` has a tree
    whose files_digest is `digest`. Nothing is checked out and no hook, submodule or filter can run."""
    if not _HEX40.fullmatch(commit or ""):
        raise ShareError("history_mismatch", _HISTORY_MISMATCH)
    scratch = Path(tempfile.mkdtemp(prefix="gator-history-", dir=_scratch_parent()))
    try:
        repo = scratch / "repo"
        _run(["init", "--quiet", "--bare", "--object-format=sha1", str(repo)])
        for i, data in enumerate(bundles):
            path = scratch / f"b{i}.bundle"
            path.write_bytes(data)
            try:
                _run(["bundle", "verify", str(path)], cwd=repo)
                _run(["bundle", "unbundle", str(path)], cwd=repo)
            except ShareError as err:
                if err.code == "history_mismatch":
                    raise
                raise ShareError("history_mismatch", _HISTORY_MISMATCH) from err
        try:
            kind = _run(["cat-file", "-t", commit], cwd=repo).decode("ascii").strip()
            tree = _run(["rev-parse", f"{commit}^{{tree}}"], cwd=repo).decode("ascii").strip()
        except ShareError as err:
            raise ShareError("history_mismatch", _HISTORY_MISMATCH) from err
        if kind != "commit" or files_digest(_read_tree(repo, tree)) != digest:
            raise ShareError("history_mismatch", _HISTORY_MISMATCH)
    finally:
        _remove_tree(scratch)


def _remove_tree(path: Path) -> None:
    """Git writes read-only object files, which Windows will not delete until they are made writable."""
    for root, dirs, names in os.walk(path):
        for name in dirs + names:
            try:
                os.chmod(os.path.join(root, name), 0o700)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)


def _scratch_parent() -> str:
    REPOS_DIR.mkdir(parents=True, exist_ok=True)
    return str(REPOS_DIR)
