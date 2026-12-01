"""Review and install a shared skill. Nothing is trusted except the digest the user approved."""

import os
import time
from contextlib import contextmanager
from pathlib import Path

from marketplace import installer
from marketplace import state as skill_state
from marketplace.permissions import declared_permissions, files_digest, summarize_package

from . import bundle
from . import policy as sharing_policy
from . import repo as skill_repo
from .backend import JSON_MAX_BYTES as MAX_JSON_BYTES
from .backend import MAX_BUNDLE_BYTES, same_owner
from .errors import ShareError

_NATIVE_DIR = Path(__file__).resolve().parent.parent
_COLLISION_TEXT = {
    "mine": "You already have a skill of your own with this name.",
    "installed": "A skill with this name is already installed.",
    "native": "This name is used by a built-in skill.",
}


_INSTALL_LOCK_WAIT = 120.0


def _lock_file() -> Path:
    root = Path(installer.INSTALLED_SKILLS_DIR)
    return root.with_name(root.name + ".install.lock")


def _try_lock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def _install_transaction():
    """One shared-skill install at a time across threads and every AI Gator process using the install directory."""
    path = _lock_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with installer._SKILL_OPS_LOCK:
        fd = os.open(path, os.O_RDWR | os.O_CREAT)
        try:
            deadline = time.monotonic() + _INSTALL_LOCK_WAIT
            while True:
                try:
                    _try_lock(fd)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise ShareError(
                            "locked", "Another AI Gator window is installing a skill. Try again in a moment."
                        ) from None
                    time.sleep(0.05)
            try:
                yield
            finally:
                _unlock(fd)
        finally:
            os.close(fd)


def _invalid(message: str) -> ShareError:
    return ShareError("invalid", message)


def _check_manifest(manifest, version: int) -> None:
    ok = (
        isinstance(manifest, dict)
        and manifest.get("schema") == bundle.SCHEMA
        and manifest.get("version") == version
        and bundle.valid_share_name(manifest.get("name"))
        and isinstance(manifest.get("bundle_sha256"), str)
        and isinstance(manifest.get("files_digest"), str)
    )
    if not ok:
        raise _invalid("This shared skill's manifest is not valid, so it was not opened.")


def _verify_history(fetched: dict, manifest: dict, digest: str) -> None:
    """Checked when the version carries its history and this machine has git; otherwise the digest checks stand alone."""
    bundles, history = fetched.get("history_bundles"), manifest.get("history")
    if not bundles or not history or not skill_repo.git_status(refresh=False)["available"]:
        return
    skill_repo.verify_history(bundles, history.get("commit") if isinstance(history, dict) else None, digest)


def _fetch(provider, ref: dict, version: int | None) -> dict:
    location = provider.locate(ref)
    pointer = provider.latest(location)
    if pointer is None:
        raise ShareError("not_found", "This shared skill could not be found. It may have been removed.")
    doc = pointer["doc"]
    owner = provider.owner(location)
    if not owner["id"]:
        raise ShareError("invalid", "Could not confirm who published this skill, so it was not opened.")
    sharing_policy.check_install(provider.kind, owner["id"])
    wanted = doc["latest"] if version is None else version
    if isinstance(wanted, bool) or not isinstance(wanted, int) or not 1 <= wanted <= doc["latest"]:
        raise ShareError("not_found", "That version of the shared skill is not available.")

    fetched = provider.fetch(location, wanted)
    if provider.version_creator(location, wanted) != owner["id"]:
        raise ShareError("tampered", "This version was not saved by the skill's owner, so it was not opened.")
    manifest, zip_bytes = fetched["manifest"], fetched["snapshot_zip"]
    _check_manifest(manifest, wanted)
    listed = next((v for v in doc["versions"] if v.get("version") == wanted), None)
    if listed is None:
        raise ShareError("invalid", "This shared skill's version list is damaged, so it was not opened.")
    if listed.get("files_digest") != manifest["files_digest"]:
        raise ShareError("tampered", "The published version does not match its manifest.")

    if bundle.bundle_sha256(zip_bytes) != manifest["bundle_sha256"]:
        raise ShareError("tampered", "The downloaded skill does not match what the author published.")
    preview = installer.preview_package(local_zip_bytes=zip_bytes)
    if not preview.get("ok"):
        raise _invalid(preview.get("error", "The shared skill could not be read."))
    files = preview["files"]
    if "SKILL.md" not in files:
        raise _invalid("The shared skill has no SKILL.md.")
    digest = files_digest(files)
    if digest != manifest["files_digest"]:
        raise ShareError("tampered", "The skill's files do not match what the author published.")
    tree = fetched.get("history_tree")
    if tree and skill_repo.git_tree_sha(files) != tree:
        raise ShareError("history_mismatch", "History does not match the published skill.")
    _verify_history(fetched, manifest, digest)
    return {
        "doc": doc,
        "owner": owner,
        "manifest": manifest,
        "version": wanted,
        "zip_bytes": zip_bytes,
        "files": files,
        "digest": digest,
    }


def _collision(skill_id: str) -> str:
    entry = skill_state.get_entry(skill_id)
    if entry:
        return "mine" if entry.get("tier") == "Mine" else "installed"
    if (_NATIVE_DIR / skill_id).exists():
        return "native"
    return ""


def pinned_owner(entry: dict | None) -> dict:
    return (entry or {}).get("shared_owner") or {}


def update_allowed(entry: dict | None, owner: dict) -> bool:
    """An update installs only from the account pinned at first install. Any other owner is a different skill."""
    return same_owner(pinned_owner(entry), owner)


def _author(manifest: dict) -> str:
    return str(manifest.get("author") or "")[:200]


def review(provider, ref: dict, version: int | None = None) -> dict:
    got = _fetch(provider, ref, version)
    manifest, files = got["manifest"], got["files"]
    return {
        "skill_id": manifest["name"],
        "title": str(manifest.get("title") or manifest["name"]),
        "description": str(manifest.get("description") or ""),
        "author": _author(manifest),
        "version": got["version"],
        "latest": got["doc"]["latest"],
        "created_at": str(manifest.get("created_at") or ""),
        "digest": got["digest"],
        "has_scripts": bundle.has_scripts(files),
        "requested_tools": declared_permissions(files).to_dict(),
        "summary": summarize_package(files),
        "collision": _collision(manifest["name"]),
    }


def install(provider, ref: dict, *, version: int, digest: str) -> dict:
    got = _fetch(provider, ref, version)
    if not digest or got["digest"] != digest:
        raise ShareError("content_changed", "The skill changed since you reviewed it. Review it again before installing.")
    skill_id = got["manifest"]["name"]
    author = _author(got["manifest"])
    with _install_transaction():  # the name check, the install and the metadata update are one step, even across processes
        collision = _collision(skill_id)
        if collision:
            raise ShareError("collision", _COLLISION_TEXT[collision])
        result = installer.install_skill_md(
            skill_id, "", str(got["version"]), "Community", "", got["zip_bytes"], expected_digest=digest
        )
        if not result.get("ok"):
            return result
        skill_state.update_entry(
            result["skill_id"],
            {
                "share_source": {"kind": provider.kind, **{k: v for k, v in ref.items() if k != "kind"}},
                "shared_version": got["version"],
                "files_digest": digest,
                "shared_by": author,
                "shared_owner": {"kind": provider.kind, "id": got["owner"]["id"], "tenant": got["owner"].get("tenant", "")},
            },
        )
    return {**result, "version": got["version"], "digest": digest, "shared_by": author}
