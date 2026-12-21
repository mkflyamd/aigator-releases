"""Publishing commits the shared file set to the skill's local repository before anything is uploaded."""

import json
import shutil
import subprocess

import pytest

from marketplace import installer
from marketplace.permissions import files_digest
from skills._sharing import bundle, messages, publisher, receiver, repo
from skills._sharing.errors import ShareError


@pytest.fixture(autouse=True)
def _fresh_git_status():
    repo._status_cache = None
    yield
    repo._status_cache = None


def _git_missing(monkeypatch):
    monkeypatch.setattr(repo, "_platform_key", lambda: "linux")
    monkeypatch.setattr(repo, "_find_git", lambda skip=(): None)
    repo._status_cache = None
    started = []

    def refuse(cmd, *a, **k):
        started.append(cmd)
        raise AssertionError(f"a process was started: {cmd}")

    monkeypatch.setattr(subprocess, "run", refuse)
    return started


def test_a_publish_commits_the_files_and_records_the_history_in_the_manifest(provider, make_mine, skills_dir):
    skill_id = make_mine(extra={".env": b"TOKEN=aigator-fake-api-key", "deploy.pem": b"key", ".hidden/x": b"h"})
    out = publisher.publish(provider, skill_id, author="Mayuresh Kulkarni")
    manifest = next(
        json.loads(data)
        for (_folder, name), (data, _etag) in provider.files.items()
        if name == "manifest.json"
    )
    files = bundle.read_skill_dir(skills_dir / "mine" / skill_id)
    assert ".env" not in files and "deploy.pem" not in files
    history = manifest["history"]
    assert history["tree"] == repo.git_tree_sha(files)
    assert history["base"] == 0
    repository = repo.SkillRepository(skill_id)
    tree = repo._run(["rev-parse", f"{history['commit']}^{{tree}}"], cwd=repository.dir).decode().strip()
    assert tree == history["tree"]
    assert manifest["files_digest"] == out["digest"] == files_digest(repo._read_tree(repository.dir, tree))


def test_a_second_version_is_an_incremental_commit_on_the_first(provider, make_mine, skills_dir):
    skill_id = make_mine()
    publisher.publish(provider, skill_id, author="A")
    (skills_dir / "mine" / skill_id / "notes.md").write_bytes(b"more")
    out = publisher.publish(provider, skill_id, author="A")
    assert out["version"] == 2
    repository = repo.SkillRepository(skill_id)
    assert sorted(repository._tags()) == [1, 2]
    assert repository.create_bundle(2)["base"] == 1


def test_publishing_without_git_is_blocked_and_nothing_is_written(provider, make_mine, monkeypatch):
    skill_id = make_mine()
    started = _git_missing(monkeypatch)
    with pytest.raises(repo.GitMissing) as err:
        publisher.publish(provider, skill_id, author="A")
    assert err.value.code == "git_missing"
    assert err.value.message == "Publishing needs Git."
    assert provider.writes == [] and provider.folders == {} and started == []


def test_a_skill_published_with_git_still_installs_on_a_machine_without_git(provider, make_mine, skills_dir, monkeypatch):
    skill_id = make_mine()
    out = publisher.publish(provider, skill_id, author="A")
    installer.save_installed([])
    shutil.rmtree(skills_dir / "mine")
    started = _git_missing(monkeypatch)

    ref = messages.parse_share_link(out["link"])
    card = receiver.review(provider, ref)
    done = receiver.install(provider, ref, version=card["version"], digest=card["digest"])
    assert done["skill_id"] == skill_id
    assert started == []


def test_a_commit_that_does_not_match_the_files_aborts_before_upload(provider, make_mine, monkeypatch):
    skill_id = make_mine()
    real = repo.files_digest
    calls = {"n": 0}

    def lying(files):
        calls["n"] += 1
        return real(files) if calls["n"] % 2 else "0" * 64

    monkeypatch.setattr(repo, "files_digest", lying)
    with pytest.raises(ShareError) as err:
        publisher.publish(provider, skill_id, author="A")
    assert err.value.code == "history_mismatch"
    assert provider.files == {}


def _history_key(provider, out, version):
    folder = provider.child_folder(out["folder"], f"v{version}", create=False)
    return (folder["folder_id"], "history.bundle")


def _as_recipient(skills_dir):
    installer.save_installed([])
    shutil.rmtree(skills_dir / "mine")


def test_every_version_folder_holds_an_incremental_history_bundle(provider, make_mine, skills_dir):
    skill_id = make_mine()
    first = publisher.publish(provider, skill_id, author="A")
    (skills_dir / "mine" / skill_id / "notes.md").write_bytes(b"more")
    second = publisher.publish(provider, skill_id, author="A")
    assert _history_key(provider, first, 1) in provider.files
    assert _history_key(provider, second, 2) in provider.files
    bundles = provider.fetch(second["folder"], 2)["history_bundles"]
    assert len(bundles) == 2
    repo.verify_history(bundles, provider.fetch(second["folder"], 2)["manifest"]["history"]["commit"], second["digest"])


def test_review_verifies_the_history_and_a_swapped_bundle_blocks_it(provider, make_mine, skills_dir):
    skill_id = make_mine()
    out = publisher.publish(provider, skill_id, author="A")
    _as_recipient(skills_dir)
    ref = messages.parse_share_link(out["link"])
    assert receiver.review(provider, ref)["version"] == 1

    key = _history_key(provider, out, 1)
    provider.files[key] = (b"not a bundle", provider.files[key][1])
    with pytest.raises(ShareError) as err:
        receiver.review(provider, ref)
    assert err.value.code == "history_mismatch"
    assert err.value.message == "History does not match the published skill."


def test_a_history_bundle_for_other_files_is_refused(provider, make_mine, skills_dir):
    first_id = make_mine("First Skill", instructions="alpha")
    other = publisher.publish(provider, first_id, author="A")
    second_id = make_mine("Second Skill", instructions="beta")
    mine = publisher.publish(provider, second_id, author="A")
    _as_recipient(skills_dir)
    stolen = provider.files[_history_key(provider, other, 1)]
    provider.files[_history_key(provider, mine, 1)] = (stolen[0], provider.files[_history_key(provider, mine, 1)][1])
    with pytest.raises(ShareError) as err:
        receiver.review(provider, messages.parse_share_link(mine["link"]))
    assert err.value.code == "history_mismatch"


def test_without_git_a_swapped_history_bundle_is_not_checked_and_the_digest_still_protects(provider, make_mine, skills_dir, monkeypatch):
    skill_id = make_mine()
    out = publisher.publish(provider, skill_id, author="A")
    _as_recipient(skills_dir)
    key = _history_key(provider, out, 1)
    provider.files[key] = (b"not a bundle", provider.files[key][1])
    started = _git_missing(monkeypatch)
    card = receiver.review(provider, messages.parse_share_link(out["link"]))
    assert card["digest"] == out["digest"] and started == []


def test_a_version_number_taken_by_someone_else_does_not_leave_a_broken_history_chain(provider, make_mine, skills_dir):
    skill_id = make_mine()
    first = publisher.publish(provider, skill_id, author="A")
    squatter = provider.child_folder(first["folder"], "v2")
    provider.write_file_create(squatter, "bundle.zip", b"someone else's bytes")
    (skills_dir / "mine" / skill_id / "notes.md").write_bytes(b"more")
    out = publisher.publish(provider, skill_id, author="A")
    assert out["version"] == 3
    assert repo.SkillRepository(skill_id)._tags().keys() >= {1, 3} and 2 not in repo.SkillRepository(skill_id)._tags()
    _as_recipient(skills_dir)
    card = receiver.review(provider, messages.parse_share_link(out["link"]))
    assert card["version"] == 3 and card["digest"] == out["digest"]


def test_a_second_machine_with_no_local_history_publishes_a_full_bundle_that_still_verifies(provider, make_mine, skills_dir):
    skill_id = make_mine()
    publisher.publish(provider, skill_id, author="A")
    repo._remove_tree(repo.SkillRepository(skill_id).dir)
    (skills_dir / "mine" / skill_id / "notes.md").write_bytes(b"more")
    out = publisher.publish(provider, skill_id, author="A")
    fetched = provider.fetch(out["folder"], 2)
    assert fetched["manifest"]["history"]["base"] == 0
    assert len(fetched["history_bundles"]) == 1
    _as_recipient(skills_dir)
    assert receiver.review(provider, messages.parse_share_link(out["link"]))["version"] == 2
