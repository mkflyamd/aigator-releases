"""The four digests an MCP approval is bound to (spec section 6). Values are never part of any digest."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import threading
from pathlib import Path
from typing import Iterable

DIGEST_VERSION = 1
_SKIP_DIRS = {".git", "__pycache__"}


class UndigestableFolder(Exception):
    """A folder with a symlink or junction inside it has no stable content to bind."""


def _canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _fold(text: str, windows: bool) -> str:
    return text.casefold() if windows else text


def _normal_path(path: str | Path, windows: bool) -> str:
    text = os.path.normpath(str(path)).replace("\\", "/")
    return _fold(text, windows)


def launch_digest(command: str, args: Iterable[str], env_names: Iterable[str], cwd: str | Path | None = None,
                  server_dir: str | Path | None = None, windows: bool | None = None) -> str:
    """`command` is the string as configured, not the resolved path. `env_names` are names only."""
    windows = sys.platform == "win32" if windows is None else windows
    names = sorted({_fold(str(n), windows) for n in env_names})
    cwd_text: str | None = None
    if cwd:
        cwd_text = _normal_path(cwd, windows)
        if server_dir:
            base = _normal_path(server_dir, windows)
            if cwd_text == base:
                cwd_text = "<server>"
            elif cwd_text.startswith(base.rstrip("/") + "/"):
                cwd_text = "<server>/" + cwd_text[len(base.rstrip("/")) + 1:]
    return _sha(_canonical({"v": DIGEST_VERSION, "command": command, "args": [str(a) for a in args],
                            "env_names": names, "cwd": cwd_text}))


# ── Folder digest ────────────────────────────────────────────────────────────────────────────────────────

_FILE_CACHE: dict[tuple[str, int, int, int], str] = {}
_FILE_CACHE_LOCK = threading.Lock()
_FILE_CACHE_MAX = 50_000


def _is_link(entry: os.DirEntry) -> bool:
    if entry.is_symlink():
        return True
    if sys.platform == "win32":
        try:
            return bool(entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except OSError:
            return True
    return False


def _file_hash(path: str, info: os.stat_result) -> str:
    key = (os.path.normcase(path), info.st_size, info.st_mtime_ns, info.st_ino)
    with _FILE_CACHE_LOCK:
        hit = _FILE_CACHE.get(key)
    if hit:
        return hit
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    digest = h.hexdigest()
    with _FILE_CACHE_LOCK:
        if len(_FILE_CACHE) >= _FILE_CACHE_MAX:
            _FILE_CACHE.clear()
        _FILE_CACHE[key] = digest
    return digest


def _is_inside(path: Path, root: Path) -> bool:
    """True when `path` resolves to `root` or somewhere beneath it (both already realpath'd)."""
    if sys.platform == "win32":
        return os.path.normcase(str(path)) == os.path.normcase(str(root)) or os.path.normcase(
            str(path)).startswith(os.path.normcase(str(root)) + os.sep)
    return path == root or root in path.parents


def _is_uv_python_junction(rel_parent: str, *, is_symlink: bool, is_junction: bool, target: Path | None,
                           target_is_dir: bool, root: Path) -> bool:
    """Whether a link this digest would otherwise reject is uv's managed-Python alias.

    `uv` installs a minor-version junction `python/cpython-3.12-... -> cpython-3.12.X-...`. That one link is
    allowed — and only it: a junction (never a symlink) directly inside a folder named `python` (uv's
    managed-Python install folder, whatever the caller's root is), resolving to a real folder still inside the
    root. A junction pointing outside, or a symlink of any kind, is refused like every other link."""
    parent = rel_parent.rstrip("/").rsplit("/", 1)[-1]
    return (
        not is_symlink
        and is_junction
        and parent == "python"
        and target is not None
        and target_is_dir
        and _is_inside(target, root)
    )


def _uv_python_junction(entry: os.DirEntry, rel_parent: str, root: Path, *, windows: bool | None = None,
                        junction_check=None) -> Path | None:
    """Resolve `entry` to the folder uv's junction points at when it is uv's managed-Python alias, else None.
    Junctions exist only on Windows; elsewhere (and for every other link) this is None."""
    windows = sys.platform == "win32" if windows is None else windows
    if not windows:
        return None
    junction = os.path.isjunction if junction_check is None else junction_check
    try:
        if not junction(entry.path):
            return None
        target = Path(os.path.realpath(entry.path))
        target_is_dir = os.path.isdir(target)
    except OSError:
        return None
    if not _is_uv_python_junction(rel_parent, is_symlink=entry.is_symlink(), is_junction=True, target=target,
                                  target_is_dir=target_is_dir, root=root):
        return None
    return target


def folder_digest(folder: str | Path) -> str:
    """SHA-256 over sorted `<relative posix path>\\0<sha256 of file bytes>` lines for every regular file, excluding
    `.git`, `__pycache__` and a top-level `state/`. A symlink or junction anywhere raises UndigestableFolder,
    except uv's managed-Python minor-version junction directly under `deps/python`, whose target is walked instead."""
    root = Path(folder)
    lines: list[bytes] = []

    def walk(directory: str, rel: str, ancestors: frozenset[str] = frozenset()) -> None:
        # `ancestors` are the realpaths on the current walk path. Following a link back onto one of them would
        # loop forever, so it is refused; a sibling reached twice (uv's junction and its real folder) is fine.
        real = os.path.normcase(os.path.realpath(directory))
        if real in ancestors:
            raise UndigestableFolder(f"{rel.rstrip('/') or directory} is a link cycle")
        ancestors = ancestors | {real}
        try:
            with os.scandir(directory) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            raise UndigestableFolder(f"cannot read {directory}: {type(exc).__name__}") from exc
        for entry in entries:
            if _is_link(entry):
                target = _uv_python_junction(entry, rel, root)
                if target is None:
                    raise UndigestableFolder(f"{rel + entry.name} is a link")
                walk(str(target), rel + entry.name + "/", ancestors)  # digest the real files behind uv's junction
                continue
            if entry.is_dir(follow_symlinks=False):
                if entry.name in _SKIP_DIRS or (not rel and entry.name == "state"):
                    continue
                walk(entry.path, rel + entry.name + "/", ancestors)
            elif entry.is_file(follow_symlinks=False):
                try:
                    info = entry.stat(follow_symlinks=False)
                    digest = _file_hash(entry.path, info)
                except OSError as exc:
                    raise UndigestableFolder(f"cannot read {rel + entry.name}: {type(exc).__name__}") from exc
                lines.append(f"{rel}{entry.name}\0{digest}\n".encode("utf-8"))

    if not root.is_dir():
        raise UndigestableFolder(f"{root} is not a folder")
    walk(str(root), "")
    lines.sort()
    return _sha(b"".join(lines))


def content_digest(server: str | Path, deps: str | Path | None = None) -> str:
    """The folder digest of `server/` and, when there is one, `deps/`, as one value."""
    return _sha(_canonical({"v": DIGEST_VERSION, "server": folder_digest(server),
                            "deps": folder_digest(deps) if deps else None}))


# ── Approval and host approval ───────────────────────────────────────────────────────────────────────────

def approval_digest(launch: str, folder: str | None, fs_read: Iterable[str], fs_write: Iterable[str],
                    network: bool, env_names: Iterable[str], windows: bool | None = None) -> str:
    windows = sys.platform == "win32" if windows is None else windows
    return _sha(_canonical({
        "v": DIGEST_VERSION, "launch": launch, "folder": folder,
        "fs_read": sorted(_normal_path(p, windows) for p in fs_read),
        "fs_write": sorted(_normal_path(p, windows) for p in fs_write),
        "network": bool(network),
        "env_names": sorted({_fold(str(n), windows) for n in env_names}),
    }))


_BINARY_CACHE: dict[tuple[str, int, int], str] = {}


def binary_sha256(path: str | Path) -> str:
    """SHA-256 of an executable, cached by size and modified time."""
    path = str(path)
    info = os.stat(path)
    key = (os.path.normcase(path), info.st_size, info.st_mtime_ns)
    hit = _BINARY_CACHE.get(key)
    if hit:
        return hit
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    _BINARY_CACHE[key] = h.hexdigest()
    return _BINARY_CACHE[key]


def host_approval_digest(approval: str, binary_path: str | Path, binary_hash: str, windows: bool | None = None) -> str:
    windows = sys.platform == "win32" if windows is None else windows
    return _sha(_canonical({"v": DIGEST_VERSION, "approval": approval,
                            "binary": {"path": _normal_path(binary_path, windows), "sha256": binary_hash}}))
