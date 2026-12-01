"""Publish a Mine skill as an immutable version in a OneDrive folder."""

import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Sequence

from marketplace import installer
from marketplace import state as skill_state
from marketplace.permissions import files_digest

from . import bundle, destinations
from . import repo as skill_repo
from .errors import ShareError
from .messages import share_message


_publish_locks: dict[str, threading.Lock] = {}
_publish_locks_guard = threading.Lock()


def _publish_lock(skill_id: str) -> threading.Lock:
    """One lock per skill, so two publishes of the same skill in this process never interleave."""
    with _publish_locks_guard:
        return _publish_locks.setdefault(skill_id, threading.Lock())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _latest_digest(doc: dict) -> str:
    for v in doc["versions"]:
        if v.get("version") == doc["latest"]:
            return v.get("files_digest", "")
    return ""


@contextmanager
def _refusal_is_policy(message: str):
    """Once the skill folder exists we can write here, so a refusal after that is policy, not access."""
    try:
        yield
    except ShareError as err:
        if err.code == "forbidden":
            raise ShareError("policy_blocked", message) from err
        raise


def _fixed_folder(entry: dict, skill_id: str) -> dict | None:
    fixed = entry.get("share_source") or {}
    if fixed.get("folder_id") and fixed.get("drive_id"):
        return {
            "drive_id": fixed["drive_id"],
            "folder_id": fixed["folder_id"],
            "web_url": fixed.get("web_url", ""),
            "name": skill_id,
        }
    return None


def _require_audience_ack(provider, audience: dict, audience_ack: bool) -> None:
    if provider.requires_ack(audience) and not audience_ack:
        raise ShareError(
            "audience_unacknowledged",
            f"{audience['name']} can already see this folder. Confirm who it is shared with before saving the skill here.",
        )


def _vet_root(provider, skill_id: str, root: dict | None, audience_ack: bool) -> tuple[dict, dict]:
    """Check the chosen folder (or the default) before anything is written. Returns (location, audience)."""
    if root:
        location = provider.describe_folder(root["drive_id"], root["folder_id"])
    else:
        default = provider.default_root()
        location = provider.describe_folder(default["drive_id"], default["folder_id"])
    audience = provider.audience(location["drive_id"], location["folder_id"], location["name"])
    _require_audience_ack(provider, audience, audience_ack)
    existing = destinations.existing_skill(provider, location, skill_id)
    if existing and not existing["yours"]:
        raise ShareError(
            "not_yours",
            f'A skill named "{skill_id}" by {existing["author"] or "someone else"} is already in that folder.',
        )
    return location, audience


def publish(
    provider,
    skill_id: str,
    *,
    author: str,
    root: dict | None = None,
    people: Sequence[str] = (),
    audience_ack: bool = False,
    inventory_digest: str | None = None,
) -> dict:
    with _publish_lock(skill_id):
        return _publish(
            provider,
            skill_id,
            author=author,
            root=root,
            people=people,
            audience_ack=audience_ack,
            inventory_digest=inventory_digest,
        )


def _publish(
    provider,
    skill_id: str,
    *,
    author: str,
    root: dict | None,
    people: Sequence[str],
    audience_ack: bool,
    inventory_digest: str | None,
) -> dict:
    entry = skill_state.get_entry(skill_id)
    if not entry or entry.get("tier") != "Mine" or entry.get("id") != skill_id:
        raise ShareError("not_mine", "Only skills you created can be shared.")
    if not bundle.valid_share_name(skill_id):
        raise ShareError("invalid", f'The skill name "{skill_id[:80]}" cannot be shared. {bundle.INVALID_NAME_MESSAGE}')
    skill_dir = installer.INSTALLED_SKILLS_DIR / "mine" / skill_id
    if not skill_dir.is_dir():
        raise ShareError("not_found", "The skill's files could not be found.")

    skill_repo.require_git()
    files = bundle.read_skill_dir(skill_dir)
    digest = files_digest(files)
    if inventory_digest is not None and inventory_digest != digest:
        raise ShareError(
            "content_changed",
            "The skill's files changed since you reviewed the list. Review the files again before sharing.",
        )
    my_id = provider.my_user_id()
    if not my_id:
        raise ShareError("forbidden", "Could not confirm who you are in Microsoft 365, so nothing was shared.")
    folder = _fixed_folder(entry, skill_id)
    location = audience = None
    relinked = False
    if folder:
        try:
            saved_path = provider.describe_folder(folder["drive_id"], folder["folder_id"])["path"]
            audience = provider.audience(folder["drive_id"], folder["folder_id"], skill_id)
            _require_audience_ack(provider, audience, audience_ack)
        except ShareError as err:
            if err.code != "not_found":
                raise
            folder, relinked = None, True
            saved_path = [skill_id]
    if not folder:
        location, audience = _vet_root(provider, skill_id, root, audience_ack)
        folder = provider.child_folder(location, skill_id)
        saved_path = [*location["path"], skill_id]

    expect = provider.latest(folder)
    doc = expect["doc"] if expect else None
    owner = provider.owner(folder)
    if owner["id"] != my_id:
        raise ShareError(
            "not_yours",
            f'A skill named "{skill_id}" by {owner["name"] or (doc or {}).get("author") or "someone else"} '
            "is already in that folder.",
        )

    if doc is not None and _latest_digest(doc) == digest:
        version, reused = doc["latest"], True
        title = doc.get("title") or skill_id
        description = doc.get("description") or ""
    else:
        version, reused = (doc["latest"] if doc else 0) + 1, False
        created_at = _now()
        zip_bytes = bundle.build_zip(files)

        repository = skill_repo.SkillRepository(skill_id)
        attempted: list[int] = []

        def artifact(number: int) -> dict:
            repository.drop_tags([n for n in attempted if n != number])
            attempted.append(number)
            committed = repository.commit_version(number, files, author=author, created_at=created_at)
            made = repository.create_bundle(number)
            history = {"commit": committed["commit"], "tree": committed["tree"], "base": made["base"]}
            manifest = bundle.build_manifest(
                skill_id, number, files, zip_bytes, author=author, created_at=created_at, history=history
            )
            return {
                "snapshot_zip": zip_bytes,
                "manifest": manifest,
                "history_bundles": [made["data"]],
                "history_tree": committed["tree"],
            }

        with _refusal_is_policy("Your organization's policy blocked saving the skill there. Nothing was shared."):
            published = provider.publish(folder, version, artifact, expect)
        version, manifest = published["version"], published["manifest"]
        title, description = manifest["title"], manifest["description"]

    skill_state.update_entry(
        skill_id,
        {
            "share_source": {
                "kind": provider.kind,
                "drive_id": folder["drive_id"],
                "folder_id": folder["folder_id"],
                "web_url": folder["web_url"],
            },
            "published_version": version,
            "published_digest": digest,
        },
    )
    with _refusal_is_policy("The skill was saved, but your organization does not allow sharing it with other people."):
        ungranted = provider.grant(folder, list(people))
    if root and location:
        destinations.remember(location)
    link = provider.share_link(folder)
    return {
        "skill_id": skill_id,
        "version": version,
        "reused": reused,
        "digest": digest,
        "folder": folder,
        "link": link,
        "web_url": folder["web_url"],
        "message": share_message(title, author, description, link, folder["web_url"]),
        "ungranted": ungranted,
        "saved_path": saved_path,
        "audience": audience,
        "relinked": relinked,
    }


def inventory(skill_id: str) -> dict:
    """The exact files that publishing this Mine skill would upload, and what is left out."""
    entry = skill_state.get_entry(skill_id)
    if not entry or entry.get("tier") != "Mine" or entry.get("id") != skill_id:
        raise ShareError("not_mine", "Only skills you created can be shared.")
    skill_dir = installer.INSTALLED_SKILLS_DIR / "mine" / skill_id
    if not skill_dir.is_dir():
        raise ShareError("not_found", "The skill's files could not be found.")
    return bundle.inventory(skill_dir)
