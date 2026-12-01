"""The OneDrive implementation of the Backend interface, over folder, file and permission primitives.

A class using this mixin provides default_root, child_folder, describe_folder, item_meta, read_file, read_json,
write_file_create, write_json_create, write_json_replace, grant_read, my_user_id and my_display_name.
Layout is unchanged: <skill>/skill.json is the pointer, <skill>/v<N>/bundle.zip and manifest.json are immutable.
"""

import json

from . import messages
from .backend import JSON_MAX_BYTES, MAX_BUNDLE_BYTES, Artifact, checked_doc
from .errors import ShareError

_MAX_VERSION_CLAIMS = 5
_TAKEN = (
    "Other versions of this skill are being saved in the shared folder right now, so nothing was "
    "overwritten. Try again in a minute."
)


def _json_bytes(doc: dict) -> bytes:
    return json.dumps(doc, indent=2, sort_keys=True).encode("utf-8")


def audience_args(location, folder_id=None, name=None) -> tuple[str, str, str]:
    """Accept a location dict or the older (drive_id, folder_id, name) triple."""
    if isinstance(location, dict):
        return location["drive_id"], location["folder_id"], location.get("name", "")
    return location, folder_id, name


class OneDriveBackendMixin:
    kind = "onedrive"

    def identity(self) -> dict:
        return {"id": self.my_user_id(), "name": self.my_display_name()}

    def locate(self, share_ref: dict, verify: bool = False) -> dict:
        location = {
            "drive_id": share_ref["drive_id"],
            "folder_id": share_ref["folder_id"],
            "web_url": share_ref.get("web_url", ""),
            "name": share_ref.get("name", ""),
        }
        if verify:
            described = self.describe_folder(location["drive_id"], location["folder_id"])
            location = {**location, "name": described["name"], "web_url": described["web_url"]}
        return location

    def create_location(self, skill_id: str, audience=None, *, parent: dict | None = None) -> dict:
        return self.child_folder(parent or self.default_root(), skill_id)

    def requires_ack(self, audience: dict) -> bool:
        return audience["kind"] != "private"

    def latest(self, location: dict) -> dict | None:
        found = self.read_json(location, "skill.json", JSON_MAX_BYTES)
        if found is None:
            return None
        doc = checked_doc(found[0])
        return {"latest": doc["latest"], "versions": doc["versions"], "etag": found[1], "doc": doc}

    def owner(self, location: dict) -> dict:
        """Who created the skill folder, from OneDrive's own record. skill.json is never consulted."""
        meta = self.item_meta(location) or {}
        created = meta.get("created_by") or {}
        return {
            "id": str(created.get("id") or ""),
            "name": str(created.get("name") or ""),
            "tenant": str(created.get("tenant") or ""),
        }

    def version_creator(self, location: dict, version: int) -> str:
        """The one account that created vN's files and has not been replaced since, or "" when that cannot be shown."""
        version_folder = self.child_folder(location, f"v{version}", create=False)
        if version_folder is None:
            return ""
        creators = set()
        for name in ("bundle.zip", "manifest.json"):
            meta = self.item_meta(version_folder, name)
            created = ((meta or {}).get("created_by") or {}).get("id") or ""
            if not created or created != (meta or {}).get("modified_by"):
                return ""
            creators.add(created)
        return creators.pop() if len(creators) == 1 else ""

    def fetch(self, location: dict, version: int) -> Artifact:
        version_folder = self.child_folder(location, f"v{version}", create=False)
        manifest_read = self.read_json(version_folder, "manifest.json", JSON_MAX_BYTES) if version_folder else None
        bundle_read = self.read_file(version_folder, "bundle.zip", MAX_BUNDLE_BYTES) if version_folder else None
        if manifest_read is None or bundle_read is None:
            raise ShareError("not_found", f"Version {version} of this shared skill is incomplete.")
        return {
            "snapshot_zip": bundle_read[0],
            "manifest": manifest_read[0],
            "history_bundles": None,
            "history_tree": None,
        }

    def _claim_version(self, location: dict, version: int, artifact) -> tuple[int, dict]:
        """Write vN without ever overwriting an existing version folder. Returns (version, manifest).

        A version folder that skill.json does not list yet is either an earlier attempt of ours that stopped
        before skill.json was written, or another publish still in flight. Identical bytes are adopted (a retry);
        anything else is left alone and the next number is tried, so a stale or concurrent writer can never
        replace files another publish is about to commit.
        """
        renumber = callable(artifact)
        for _ in range(_MAX_VERSION_CLAIMS):
            built = artifact(version) if renumber else artifact
            zip_bytes, manifest = built["snapshot_zip"], built["manifest"]
            version_folder = self.child_folder(location, f"v{version}")
            try:
                self.write_file_create(version_folder, "bundle.zip", zip_bytes)
            except ShareError as err:
                if err.code != "conflict":
                    raise
                theirs = self.read_file(version_folder, "bundle.zip")
                if theirs is None or theirs[0] != zip_bytes:
                    if not renumber:
                        raise ShareError("conflict", _TAKEN) from err
                    version += 1
                    continue
            try:
                self.write_file_create(version_folder, "manifest.json", _json_bytes(manifest))
            except ShareError as err:
                if err.code != "conflict":
                    raise
                found = self.read_json(version_folder, "manifest.json")
                if not found or found[0].get("bundle_sha256") != manifest["bundle_sha256"]:
                    if not renumber:
                        raise ShareError("conflict", _TAKEN) from err
                    version += 1
                    continue
                manifest = {**manifest, **found[0]}
            return version, manifest
        raise ShareError("conflict", _TAKEN)

    def publish(self, location: dict, version: int, artifact, expect: dict | None) -> dict:
        """Create the version's files, then move the skill.json pointer. `expect` is the pointer last read."""
        version, manifest = self._claim_version(location, version, artifact)
        doc = expect["doc"] if expect else None
        new_doc = {
            "schema": manifest["schema"],
            "name": manifest["name"],
            "title": manifest["title"],
            "description": manifest["description"],
            "author": manifest["author"],
            "author_id": self.my_user_id(),
            "latest": version,
            "versions": [
                *(doc["versions"] if doc else []),
                {"version": version, "files_digest": manifest["files_digest"], "created_at": manifest["created_at"]},
            ],
            "updated_at": manifest["created_at"],
        }
        if doc is None:
            self.write_json_create(location, "skill.json", new_doc)
        else:
            self.write_json_replace(location, "skill.json", new_doc, expect["etag"])
        return {
            "latest": version,
            "versions": new_doc["versions"],
            "etag": "",
            "doc": new_doc,
            "manifest": manifest,
            "version": version,
        }

    def grant(self, location: dict, identities: list[str]) -> list[str]:
        return self.grant_read(location, list(identities))

    def share_link(self, location: dict) -> str:
        return messages.make_share_link(location)
