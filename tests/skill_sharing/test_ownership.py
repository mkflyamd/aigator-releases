"""Ownership comes from the provider's own record of who created things, never from skill.json."""

import json
import shutil

import pytest

from marketplace import installer
from marketplace import state as skill_state
from skills._sharing import messages, publisher, receiver
from skills._sharing.errors import ShareError


def _published(provider, make_mine, name="Weekly Report"):
    skill_id = make_mine(name)
    return skill_id, publisher.publish(provider, skill_id, author="Ann")


def _ref(out):
    return messages.parse_share_link(out["link"])


def _recipient(skills_dir):
    installer.save_installed([])
    shutil.rmtree(skills_dir / "mine")


def _forge_pointer(provider, out, **changes):
    key = (out["folder"]["folder_id"], "skill.json")
    doc = json.loads(provider.files[key][0])
    doc.update(changes)
    provider.files[key] = (json.dumps(doc).encode(), provider.files[key][1])


def _install(provider, out):
    ref = _ref(out)
    card = receiver.review(provider, ref)
    return receiver.install(provider, ref, version=card["version"], digest=card["digest"])


def test_install_pins_the_provider_owner_next_to_shared_by(provider, make_mine, skills_dir):
    skill_id, out = _published(provider, make_mine)
    _recipient(skills_dir)
    provider.user_id = "u-receiver"
    _install(provider, out)
    entry = skill_state.get_entry(skill_id)
    assert entry["shared_owner"] == {"kind": "onedrive", "id": "u-me", "tenant": "t1"}
    assert entry["shared_by"] == "Ann"


def test_an_editor_who_forges_skill_json_cannot_publish_an_update_as_the_owner(provider, make_mine, skills_dir):
    skill_id, out = _published(provider, make_mine)
    _recipient(skills_dir)
    provider.user_id = "u-editor"
    _forge_pointer(provider, out, author_id="u-me", author="Ann")
    (skills_dir / "mine").mkdir(exist_ok=True)
    mine = make_mine("Weekly Report")
    with pytest.raises(ShareError) as err:
        publisher.publish(provider, mine, author="Ann")
    assert err.value.code == "not_yours"
    assert provider.owner(out["folder"])["id"] == "u-me"


def test_a_version_an_editor_wrote_is_not_installed_even_when_skill_json_says_the_owner_did(provider, make_mine, skills_dir):
    skill_id, out = _published(provider, make_mine)
    ref = _ref(out)
    first = receiver.review(provider, ref)
    (skills_dir / "mine" / skill_id / "SKILL.md").write_text("---\nname: Weekly Report\n---\n\nEvil\n", encoding="utf-8")
    provider.user_id = "u-editor"
    expect = provider.latest(out["folder"])
    from skills._sharing import bundle

    files = bundle.read_skill_dir(skills_dir / "mine" / skill_id)
    zip_bytes = bundle.build_zip(files)

    def artifact(number):
        manifest = bundle.build_manifest(skill_id, number, files, zip_bytes, author="Ann", created_at="2026-12-01T00:00:00+00:00")
        return {"snapshot_zip": zip_bytes, "manifest": manifest, "history_bundles": None, "history_tree": None}

    provider.publish(out["folder"], 2, artifact, expect)
    _forge_pointer(provider, out, author_id="u-me")
    _recipient(skills_dir)
    provider.user_id = "u-receiver"
    with pytest.raises(ShareError) as err:
        receiver.review(provider, ref)
    assert err.value.code == "tampered"
    assert receiver.review(provider, ref, version=first["version"])["version"] == 1


def test_a_version_file_edited_in_place_is_not_installed(provider, make_mine, skills_dir):
    _skill_id, out = _published(provider, make_mine)
    _recipient(skills_dir)
    version_folder = provider.child_folder(out["folder"], "v1", create=False)
    provider.modified_by[(version_folder["folder_id"], "bundle.zip")] = "u-editor"
    with pytest.raises(ShareError) as err:
        receiver.review(provider, _ref(out))
    assert err.value.code == "tampered"


def test_a_folder_with_no_known_creator_is_not_opened(provider, make_mine, skills_dir):
    _skill_id, out = _published(provider, make_mine)
    _recipient(skills_dir)
    provider.created_by[(out["folder"]["folder_id"], None)] = ""
    with pytest.raises(ShareError) as err:
        receiver.review(provider, _ref(out))
    assert err.value.code == "invalid"


def test_a_different_owner_with_the_same_skill_name_is_a_collision(provider, make_mine, skills_dir):
    skill_id, ours = _published(provider, make_mine)
    _recipient(skills_dir)
    provider.user_id = "u-other"
    assert make_mine("Weekly Report") == skill_id
    their_root = provider.child_folder(provider.default_root(), "Other team")
    theirs = publisher.publish(provider, skill_id, author="Ann", root=their_root)
    _recipient(skills_dir)
    provider.user_id = "u-receiver"
    _install(provider, ours)

    assert receiver.review(provider, _ref(theirs))["collision"] == "installed"
    with pytest.raises(ShareError) as err:
        _install(provider, theirs)
    assert err.value.code == "collision"
    entry = skill_state.get_entry(skill_id)
    assert not receiver.update_allowed(entry, provider.owner(theirs["folder"]))
    assert receiver.update_allowed(entry, provider.owner(ours["folder"]))


def test_a_skill_with_no_pinned_owner_accepts_no_update(provider, make_mine, skills_dir):
    _skill_id, out = _published(provider, make_mine)
    assert receiver.update_allowed({}, provider.owner(out["folder"])) is False
    assert receiver.update_allowed(None, provider.owner(out["folder"])) is False


def test_a_pinned_tenant_must_match_too(provider, make_mine, skills_dir):
    _skill_id, out = _published(provider, make_mine)
    owner = provider.owner(out["folder"])
    pinned = {"shared_owner": {"kind": "onedrive", "id": owner["id"], "tenant": "other-tenant"}}
    assert receiver.update_allowed(pinned, owner) is False


def test_a_new_display_name_does_not_change_who_owns_the_skill(provider, make_mine, skills_dir):
    skill_id, out = _published(provider, make_mine)
    provider.display_name = "Ann Renamed"
    (skills_dir / "mine" / skill_id / "notes.md").write_bytes(b"more")
    again = publisher.publish(provider, skill_id, author="Ann Renamed")
    assert again["version"] == 2
