"""The Backend contract, run against the in-memory FakeProvider and the real Graph adapter over a stateful fake."""

import json
from urllib.parse import unquote

import pytest

from skills._sharing import bundle, messages
from skills._sharing.backend import Backend
from skills._sharing.errors import ShareError
from skills._sharing.provider import GraphSharingProvider

from .conftest import FakeProvider


class _Http(Exception):
    def __init__(self, status):
        super().__init__(f"http {status}")
        self.status_code = status


class StatefulGc:
    """Enough of Graph for the sharing primitives: folders, small files, etags, create-only and If-Match writes."""

    def __init__(self):
        self.items = {}  # id -> {"name", "parent", "folder"|"file", "data", "etag", "created", "modified"}
        self.n = 0
        self.user = "u-me"

    def _new(self, parent, name, folder, data=b""):
        self.n += 1
        item_id = f"i{self.n}"
        self.items[item_id] = {
            "name": name,
            "parent": parent,
            "folder": folder,
            "data": data,
            "etag": f'"e{self.n}"',
            "created": self.user,
            "modified": self.user,
        }
        return item_id

    def _find(self, parent, name):
        return next((i for i, v in self.items.items() if v["parent"] == parent and v["name"] == name), None)

    def _view(self, item_id):
        it = self.items[item_id]
        out = {
            "id": item_id,
            "name": it["name"],
            "webUrl": f"https://onedrive.example/{it['name']}",
            "parentReference": {"driveId": "d1"},
            "eTag": it["etag"],
            "createdBy": {"user": {"id": it["created"], "displayName": f"name-{it['created']}"}},
            "lastModifiedBy": {"user": {"id": it["modified"]}},
            "sharepointIds": {"tenantId": "t1"},
        }
        out.update({"folder": {}} if it["folder"] else {"file": {}, "size": len(it["data"])})
        return out

    def _resolve(self, path):
        path = unquote(path.split("?")[0])
        if path.startswith("/me/drive/root:/"):
            return self._find("root", path[len("/me/drive/root:/") :])
        if path.startswith("/drives/d1/items/"):
            rest = path[len("/drives/d1/items/") :]
            if ":/" in rest:
                parent, _, name = rest.partition(":/")
                return self._find(parent, name)
            return rest if rest in self.items else None
        return None

    def get(self, path, params=None):
        if path == "/me":
            return {"id": "u-me", "displayName": "Me"}
        if path == "/me/drive":
            return {"id": "d1"}
        if path == "/drives/d1":
            return {"id": "d1", "name": "OneDrive", "driveType": "personal"}
        if path.endswith("/permissions"):
            return {"value": []}
        item_id = self._resolve(path)
        if item_id is None:
            raise _Http(404)
        return self._view(item_id)

    def get_bytes(self, path):
        return self.items[self._resolve(path.removesuffix("/content"))]["data"]

    def post(self, path, body):
        path = unquote(path)
        if path.endswith("/invite"):
            return {}
        parent = "root" if path == "/me/drive/root/children" else path.split("/items/")[1].removesuffix("/children")
        if self._find(parent, body["name"]):
            raise _Http(409)
        return self._view(self._new(parent, body["name"], True))

    def put_binary(self, path, data, content_type="application/octet-stream", extra_headers=None):
        target, _, query = unquote(path).partition(":/content?")
        parent, _, name = target[len("/drives/d1/items/") :].partition(":/")
        existing = self._find(parent, name)
        if existing and "conflictBehavior=fail" in query:
            raise _Http(409)
        if existing:
            if (extra_headers or {}).get("If-Match") not in (None, self.items[existing]["etag"]):
                raise _Http(412)
            self.n += 1
            self.items[existing].update(data=data, etag=f'"e{self.n}"', modified=self.user)
            return self._view(existing)
        return self._view(self._new(parent, name, False, data))


@pytest.fixture(params=["fake", "graph"])
def backend(request):
    if request.param == "fake":
        return FakeProvider()
    gc = StatefulGc()
    gc.items["root"] = {"name": "", "parent": None, "folder": True, "data": b"", "etag": '"r"', "created": "u-me", "modified": "u-me"}
    return GraphSharingProvider(gc)


FILES = {"SKILL.md": b"---\nname: Weekly\ndescription: Summarise\n---\nDo the thing\n"}


def _artifact_source(taken=None):
    zip_bytes = bundle.build_zip(FILES)

    def make(number):
        manifest = bundle.build_manifest("weekly", number, FILES, zip_bytes, author="Me", created_at="2026-12-01T00:00:00+00:00")
        return {"snapshot_zip": zip_bytes, "manifest": manifest, "history_bundles": None, "history_tree": None}

    return make


def test_backend_provides_the_whole_interface(backend):
    assert isinstance(backend, Backend)
    assert backend.kind == "onedrive"


def test_identity_carries_a_stable_id_and_a_name(backend):
    assert backend.identity()["id"] == "u-me"
    assert backend.identity()["name"] == "Me"


def test_nothing_is_published_until_the_first_publish(backend):
    location = backend.create_location("weekly")
    assert backend.latest(location) is None


def test_publish_then_latest_and_fetch_round_trip(backend):
    location = backend.create_location("weekly")
    out = backend.publish(location, 1, _artifact_source(), None)
    assert out["version"] == 1 and out["manifest"]["version"] == 1
    pointer = backend.latest(location)
    assert pointer["latest"] == 1 and [v["version"] for v in pointer["versions"]] == [1]
    assert pointer["etag"]
    fetched = backend.fetch(location, 1)
    assert fetched["snapshot_zip"] == bundle.build_zip(FILES)
    assert fetched["manifest"]["files_digest"] == out["manifest"]["files_digest"]
    assert fetched["history_bundles"] is None and fetched["history_tree"] is None


def test_second_publish_extends_the_pointer(backend):
    location = backend.create_location("weekly")
    backend.publish(location, 1, _artifact_source(), None)
    backend.publish(location, 2, _artifact_source(), backend.latest(location))
    pointer = backend.latest(location)
    assert pointer["latest"] == 2 and [v["version"] for v in pointer["versions"]] == [1, 2]


def test_a_taken_version_number_is_skipped_never_overwritten(backend):
    location = backend.create_location("weekly")
    squatter = backend.child_folder(location, "v1")
    backend.write_file_create(squatter, "bundle.zip", b"someone else's bytes")
    out = backend.publish(location, 1, _artifact_source(), None)
    assert out["version"] == 2 and out["manifest"]["version"] == 2
    assert backend.read_file(squatter, "bundle.zip")[0] == b"someone else's bytes"


def test_a_stale_pointer_is_rejected(backend):
    location = backend.create_location("weekly")
    backend.publish(location, 1, _artifact_source(), None)
    stale = backend.latest(location)
    backend.publish(location, 2, _artifact_source(), stale)
    with pytest.raises(ShareError) as err:
        backend.publish(location, 3, _artifact_source(), stale)
    assert err.value.code == "conflict"


def test_fetching_a_missing_version_is_not_found(backend):
    location = backend.create_location("weekly")
    with pytest.raises(ShareError) as err:
        backend.fetch(location, 7)
    assert err.value.code == "not_found"


def test_audience_of_a_new_location_is_private_and_needs_no_ack(backend):
    location = backend.create_location("weekly")
    audience = backend.audience(location)
    assert audience["kind"] == "private"
    assert backend.requires_ack(audience) is False
    assert backend.requires_ack({"kind": "org", "name": "Your organization"}) is True


def test_grant_reports_nobody_unresolved_when_all_are_accepted(backend):
    location = backend.create_location("weekly")
    assert backend.grant(location, ["a@example.com"]) == []


def test_share_link_locates_the_same_folder(backend):
    location = backend.create_location("weekly")
    ref = messages.parse_share_link(backend.share_link(location))
    again = backend.locate(ref)
    assert (again["drive_id"], again["folder_id"]) == (location["drive_id"], location["folder_id"])


def test_locate_with_verify_refuses_a_folder_that_is_gone(backend):
    with pytest.raises(ShareError) as err:
        backend.locate({"drive_id": "d1", "folder_id": "nope"}, verify=True)
    assert err.value.code == "not_found"


def test_the_pointer_is_a_plain_json_document(backend):
    location = backend.create_location("weekly")
    backend.publish(location, 1, _artifact_source(), None)
    doc, _ = backend.read_json(location, "skill.json")
    assert doc["author_id"] == "u-me" and doc["latest"] == 1
    json.dumps(doc)


def _as_user(backend, user):
    if isinstance(backend, FakeProvider):
        backend.user_id = user
    else:
        backend._gc.user = user


def _touch(backend, folder, name, user):
    """Someone else edits an existing file in place."""
    if isinstance(backend, FakeProvider):
        backend.modified_by[(folder["folder_id"], name)] = user
    else:
        gc = backend._gc
        gc.items[gc._find(folder["folder_id"], name)]["modified"] = user


def _replace_by(backend, folder, name, user, data):
    """Someone else deletes a file and creates their own under the same name."""
    if isinstance(backend, FakeProvider):
        del backend.files[(folder["folder_id"], name)], backend.created_by[(folder["folder_id"], name)]
    else:
        gc = backend._gc
        del gc.items[gc._find(folder["folder_id"], name)]
    _as_user(backend, user)
    backend.write_file_create(folder, name, data)


def test_owner_is_whoever_the_provider_says_created_the_skill_folder(backend):
    location = backend.create_location("weekly")
    owner = backend.owner(location)
    assert owner["id"] == "u-me" and owner["tenant"] == "t1"


def test_the_owner_does_not_follow_skill_json_or_who_publishes_later(backend):
    location = backend.create_location("weekly")
    backend.publish(location, 1, _artifact_source(), None)
    pointer = backend.latest(location)
    _as_user(backend, "u-editor")
    forged = {**pointer["doc"], "author_id": "u-editor", "author": "Editor"}
    backend.write_json_replace(location, "skill.json", forged, pointer["etag"])
    assert backend.owner(location)["id"] == "u-me"


def test_a_version_the_owner_created_reports_the_owner_as_its_creator(backend):
    location = backend.create_location("weekly")
    backend.publish(location, 1, _artifact_source(), None)
    assert backend.version_creator(location, 1) == "u-me"


def test_a_version_published_by_an_editor_reports_the_editor(backend):
    location = backend.create_location("weekly")
    backend.publish(location, 1, _artifact_source(), None)
    _as_user(backend, "u-editor")
    backend.publish(location, 2, _artifact_source(), backend.latest(location))
    assert backend.owner(location)["id"] == "u-me"
    assert backend.version_creator(location, 2) == "u-editor"


def test_a_version_file_edited_in_place_has_no_trusted_creator(backend):
    location = backend.create_location("weekly")
    backend.publish(location, 1, _artifact_source(), None)
    folder = backend.child_folder(location, "v1", create=False)
    _touch(backend, folder, "bundle.zip", "u-editor")
    assert backend.version_creator(location, 1) == ""


def test_a_version_file_swapped_for_the_editors_own_has_no_trusted_creator(backend):
    location = backend.create_location("weekly")
    backend.publish(location, 1, _artifact_source(), None)
    folder = backend.child_folder(location, "v1", create=False)
    _replace_by(backend, folder, "bundle.zip", "u-editor", b"hostile")
    assert backend.version_creator(location, 1) == ""


def test_a_missing_version_has_no_creator(backend):
    location = backend.create_location("weekly")
    assert backend.version_creator(location, 3) == ""


def _with_history(base, data):
    zip_bytes = bundle.build_zip(FILES)

    def make(number):
        history = {"commit": "a" * 40, "tree": "b" * 40, "base": base(number) if callable(base) else base}
        manifest = bundle.build_manifest(
            "weekly", number, FILES, zip_bytes, author="Me", created_at="2026-12-01T00:00:00+00:00", history=history
        )
        return {"snapshot_zip": zip_bytes, "manifest": manifest, "history_bundles": [data(number)], "history_tree": "b" * 40}

    return make


def _all_files(backend):
    if isinstance(backend, FakeProvider):
        return dict(backend.files)
    return {(v["parent"], v["name"]): (v["data"], v["etag"]) for v in backend._gc.items.values() if not v["folder"]}


def test_each_version_stores_its_own_immutable_history_bundle(backend):
    location = backend.create_location("weekly")
    backend.publish(location, 1, _with_history(0, lambda n: b"full"), None)
    folder = backend.child_folder(location, "v1", create=False)
    assert backend.read_file(folder, "history.bundle")[0] == b"full"
    assert backend.fetch(location, 1)["history_tree"] == "b" * 40


def test_fetch_returns_the_chain_of_incremental_bundles_oldest_first(backend):
    location = backend.create_location("weekly")
    backend.publish(location, 1, _with_history(0, lambda n: b"b1"), None)
    backend.publish(location, 2, _with_history(1, lambda n: b"b2"), backend.latest(location))
    backend.publish(location, 3, _with_history(2, lambda n: b"b3"), backend.latest(location))
    assert backend.fetch(location, 3)["history_bundles"] == [b"b1", b"b2", b"b3"]
    assert backend.fetch(location, 2)["history_bundles"] == [b"b1", b"b2"]


def test_a_full_bundle_later_in_the_chain_starts_the_chain_there(backend):
    location = backend.create_location("weekly")
    backend.publish(location, 1, _with_history(0, lambda n: b"b1"), None)
    backend.publish(location, 2, _with_history(0, lambda n: b"b2"), backend.latest(location))
    assert backend.fetch(location, 2)["history_bundles"] == [b"b2"]


def test_a_missing_history_bundle_means_no_chain_not_an_error(backend):
    location = backend.create_location("weekly")
    backend.publish(location, 1, _with_history(0, lambda n: b"b1"), None)
    backend.publish(location, 2, _with_history(1, lambda n: b"b2"), backend.latest(location))
    folder = backend.child_folder(location, "v1", create=False)
    if isinstance(backend, FakeProvider):
        del backend.files[(folder["folder_id"], "history.bundle")]
    else:
        gc = backend._gc
        del gc.items[gc._find(folder["folder_id"], "history.bundle")]
    assert backend.fetch(location, 2)["history_bundles"] is None
    assert backend.fetch(location, 2)["snapshot_zip"] == bundle.build_zip(FILES)


def test_a_lying_base_cannot_loop_or_reach_forward(backend):
    location = backend.create_location("weekly")
    backend.publish(location, 1, _with_history(5, lambda n: b"b1"), None)
    assert backend.fetch(location, 1)["history_bundles"] is None


def test_publishing_never_modifies_a_file_that_already_exists_except_the_pointer(backend):
    location = backend.create_location("weekly")
    backend.publish(location, 1, _with_history(0, lambda n: b"b1"), None)
    before = _all_files(backend)
    backend.publish(location, 2, _with_history(1, lambda n: b"b2"), backend.latest(location))
    after = _all_files(backend)
    changed = {key for key in before if after.get(key) != before[key]}
    pointer = {key for key in before if key[1] == "skill.json"}
    assert changed == pointer
    assert len(changed) == 1


def test_a_taken_history_bundle_name_skips_the_version(backend):
    location = backend.create_location("weekly")
    squatter = backend.child_folder(location, "v1")
    backend.write_file_create(squatter, "history.bundle", b"someone else's")
    out = backend.publish(location, 1, _with_history(0, lambda n: b"mine"), None)
    assert out["version"] == 2
    assert backend.read_file(squatter, "history.bundle")[0] == b"someone else's"


def test_the_pointer_lists_the_commit_of_each_version(backend):
    location = backend.create_location("weekly")
    backend.publish(location, 1, _with_history(0, lambda n: b"b1"), None)
    assert backend.latest(location)["versions"][0]["commit"] == "a" * 40
