"""A share link and folder written by the OneDrive-only build must keep reviewing and installing, byte for byte."""

import json

from marketplace import installer
from marketplace import state as skill_state
from marketplace.permissions import files_digest
from skills._sharing import bundle, messages, receiver

LEGACY_LINK = "aigator://share?d=eyJkcml2ZV9pZCI6ImIhYWJjIiwiZm9sZGVyX2lkIjoiMDFYWVoiLCJ2IjoxfQ"
FILES = {"SKILL.md": b"---\nname: Weekly Report\ndescription: Summarise the week\n---\nDo the thing\n"}


def _legacy_folder(provider):
    """skill.json, v1/bundle.zip and v1/manifest.json exactly as the previous build wrote them."""
    zip_bytes = bundle.build_zip(FILES)
    manifest = bundle.build_manifest(
        "weekly-report", 1, FILES, zip_bytes, author="Mayuresh Kulkarni", created_at="2026-11-20T10:00:00+00:00"
    )
    skill = {
        "schema": bundle.SCHEMA,
        "name": "weekly-report",
        "title": "Weekly Report",
        "description": "Summarise the week",
        "author": "Mayuresh Kulkarni",
        "author_id": "u-someone",
        "latest": 1,
        "versions": [{"version": 1, "files_digest": files_digest(FILES), "created_at": "2026-11-20T10:00:00+00:00"}],
        "updated_at": "2026-11-20T10:00:00+00:00",
    }
    folder = {"drive_id": "b!abc", "folder_id": "01XYZ", "web_url": "", "name": "weekly-report"}
    provider.folders[("x", "weekly-report")] = folder
    receiver_user, provider.user_id = provider.user_id, "u-someone"
    provider.created_by[("01XYZ", None)] = provider.modified_by[("01XYZ", None)] = "u-someone"
    version_folder = provider.child_folder(folder, "v1")
    provider.write_json_create(folder, "skill.json", skill)
    provider.write_file_create(version_folder, "bundle.zip", zip_bytes)
    provider.write_file_create(version_folder, "manifest.json", json.dumps(manifest, indent=2, sort_keys=True).encode())
    provider.user_id = receiver_user
    return manifest


def test_a_legacy_link_reviews_to_the_same_digest(provider, skills_dir):
    manifest = _legacy_folder(provider)
    card = receiver.review(provider, messages.parse_share_link(LEGACY_LINK))
    assert card["digest"] == files_digest(FILES) == manifest["files_digest"]
    assert card["author"] == "Mayuresh Kulkarni" and card["version"] == 1


def test_a_legacy_link_installs_the_same_bytes(provider, skills_dir):
    _legacy_folder(provider)
    ref = messages.parse_share_link(LEGACY_LINK)
    card = receiver.review(provider, ref)
    result = receiver.install(provider, ref, version=1, digest=card["digest"])
    assert result["ok"] and result["digest"] == files_digest(FILES)
    installed = installer.INSTALLED_SKILLS_DIR / result["skill_id"] / "SKILL.md"
    assert installed.read_bytes() == FILES["SKILL.md"]
    entry = skill_state.get_entry(result["skill_id"])
    assert entry["share_source"] == {"kind": "onedrive", "drive_id": "b!abc", "folder_id": "01XYZ"}
