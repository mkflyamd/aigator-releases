"""The distribution backend interface shared skills are published to and installed from.

Version concepts live here on purpose: a backend is asked to publish a version and fetch one, not to
store blobs, so a git host and a file store can both honour it. Every method raises ShareError.
"""

from typing import Any, Callable, Protocol, TypedDict, runtime_checkable

from marketplace.github_fetcher import MAX_TOTAL_BYTES

from .errors import ShareError

JSON_MAX_BYTES = 1024 * 1024
MAX_BUNDLE_BYTES = MAX_TOTAL_BYTES + 1024 * 1024  # the extraction cap plus zip overhead


class Artifact(TypedDict, total=False):
    snapshot_zip: bytes
    manifest: dict
    history_bundles: list[bytes] | None
    history_tree: str | None


ArtifactSource = Callable[[int], Artifact]


@runtime_checkable
class Backend(Protocol):
    kind: str

    def identity(self) -> dict: ...

    def locate(self, share_ref: dict, verify: bool = False) -> dict: ...

    def create_location(self, skill_id: str, audience: Any = None, *, parent: dict | None = None) -> dict: ...

    def latest(self, location: dict) -> dict | None: ...

    def publish(self, location: dict, version: int, artifact: ArtifactSource | Artifact, expect: dict | None) -> dict: ...

    def fetch(self, location: dict, version: int) -> Artifact: ...

    def owner(self, location: dict) -> dict: ...

    def version_creator(self, location: dict, version: int) -> str: ...

    def audience(self, location: dict, *rest: Any) -> dict: ...

    def requires_ack(self, audience: dict) -> bool: ...

    def grant(self, location: dict, identities: list[str], *, invitation_ack: bool = False) -> list[str]: ...

    def can_publish(self, location: dict) -> bool: ...

    def share_link(self, location: dict) -> str: ...


def same_owner(pinned: dict, current: dict) -> bool:
    """True when `current` is the account `pinned` recorded. Ids only; the tenant is compared when one was pinned."""
    pinned_id, current_id = pinned.get("id"), current.get("id")
    if not pinned_id or pinned_id != current_id:
        return False
    return not pinned.get("tenant") or pinned.get("tenant") == current.get("tenant")


def checked_doc(doc: dict) -> dict:
    versions = doc.get("versions")
    if (
        not isinstance(doc.get("latest"), int)
        or isinstance(doc.get("latest"), bool)
        or not isinstance(versions, list)
        or not all(isinstance(v, dict) for v in versions)
    ):
        raise ShareError("invalid", "The shared skill's skill.json is damaged, so it was not changed.")
    return doc
