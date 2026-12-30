import json
import shutil
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from marketplace import installer
from marketplace import state as skill_state
from routes.skill_sharing import router
from security import get_csrf_token
from skills._sharing import messages, publisher, receiver

AUTHOR = "Mayuresh Kulkarni"
INSTALL = "/api/skills/share/install"
OLD_FILES = {"scripts/old.py": b"print('old')\n"}


def _ref(out):
    return messages.parse_share_link(out["link"])


def _recipient_with_v1_and_v2(provider, make_mine, skills_dir):
    """Recipient holds v1 (with scripts/old.py); the author has published v2 without that file."""
    skill_id = make_mine(extra=OLD_FILES)
    first = publisher.publish(provider, skill_id, author=AUTHOR)
    mine = skills_dir / "mine" / skill_id
    (mine / "scripts" / "old.py").unlink()
    (mine / "SKILL.md").write_text("---\nname: Weekly Report\n---\n\nChanged\n", encoding="utf-8")
    second = publisher.publish(provider, skill_id, author=AUTHOR)
    installer.save_installed([])
    shutil.rmtree(skills_dir / "mine")
    receiver.install(provider, _ref(first), version=1, digest=first["digest"])
    return skill_id, first, second


def _snapshot(skills_dir, skill_id):
    root = skills_dir / skill_id
    files = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    return files, json.dumps(installer.load_installed(), sort_keys=True)


def _nothing_left_behind(skills_dir):
    for name in (".skill-staging", ".skill-backups"):
        leftover = skills_dir.parent / name
        assert not leftover.exists() or not any(leftover.iterdir())
    assert not list(skills_dir.rglob("*.part"))


@pytest.fixture
def env(provider, skills_dir):
    app = FastAPI()
    app.include_router(router)
    with (
        patch("routes.skill_sharing._provider", return_value=provider),
        patch("routes.skill_sharing._author_name", return_value=AUTHOR),
        patch("routes.skill_sharing.load_installed_skill_prompts"),
        patch("routes.skill_sharing.load_skill_tools", return_value={"ok": True}) as tools,
        patch("routes.skill_sharing.skill_audit.log_install"),
    ):
        yield SimpleNamespace(http=TestClient(app), tools=tools)


def _post_install(env, out, version):
    return env.http.post(
        INSTALL,
        json={"link": out["link"], "version": version, "digest": out["digest"]},
        headers={"X-CSRF-Token": get_csrf_token("testserver")},
    )


# ── disabled state survives the HTTP update route ────────────────────────


def test_a_disabled_skill_stays_disabled_through_the_update_route(env, provider, make_mine, skills_dir):
    skill_id, _first, second = _recipient_with_v1_and_v2(provider, make_mine, skills_dir)
    skill_state.set_disabled(skill_id, True)

    res = _post_install(env, second, 2)

    assert res.status_code == 200
    assert "tools_error" not in res.json()
    assert skill_state.is_disabled(skill_id)
    assert skill_state.get_entry(skill_id)["shared_version"] == 2
    assert "Changed" in (skills_dir / skill_id / "SKILL.md").read_text(encoding="utf-8")
    env.tools.assert_not_called()


def test_an_enabled_skill_still_loads_its_tools_on_update(env, provider, make_mine, skills_dir):
    skill_id, _first, second = _recipient_with_v1_and_v2(provider, make_mine, skills_dir)

    res = _post_install(env, second, 2)

    assert res.status_code == 200
    assert not skill_state.is_disabled(skill_id)
    env.tools.assert_called_once()


# ── a failed update leaves the old install exactly as it was ─────────────


def _assert_untouched(before, skills_dir, skill_id):
    assert _snapshot(skills_dir, skill_id) == before
    assert (skills_dir / skill_id / "scripts" / "old.py").is_file()
    assert skill_state.get_entry(skill_id)["shared_version"] == 1
    _nothing_left_behind(skills_dir)


def _failing_update(provider, make_mine, skills_dir):
    skill_id, _first, second = _recipient_with_v1_and_v2(provider, make_mine, skills_dir)
    skill_state.set_disabled(skill_id, True)
    return skill_id, second, _snapshot(skills_dir, skill_id)


def test_a_later_file_write_failure_rolls_the_update_back(provider, make_mine, skills_dir):
    skill_id, second, before = _failing_update(provider, make_mine, skills_dir)
    real = installer._write_files_atomically

    def write_then_fail(dest, files):
        real(dest, {k: v for k, v in list(files.items())[:1]})
        raise OSError("disk full")

    with patch.object(installer, "_write_files_atomically", write_then_fail):
        result = receiver.install(provider, _ref(second), version=2, digest=second["digest"])

    assert result["ok"] is False
    _assert_untouched(before, skills_dir, skill_id)


def test_a_failure_replacing_the_old_tree_rolls_the_update_back(provider, make_mine, skills_dir):
    skill_id, second, before = _failing_update(provider, make_mine, skills_dir)
    real = installer.os.replace

    def fail_on_swap_in(src, dst):
        if ".skill-staging" in str(src) and str(dst) == str(skills_dir / skill_id):
            raise OSError("swap failed")
        return real(src, dst)

    with patch.object(installer.os, "replace", fail_on_swap_in):
        result = receiver.install(provider, _ref(second), version=2, digest=second["digest"])

    assert result["ok"] is False
    _assert_untouched(before, skills_dir, skill_id)


def test_an_index_save_failure_rolls_the_update_back(provider, make_mine, skills_dir):
    skill_id, second, before = _failing_update(provider, make_mine, skills_dir)
    real = installer.save_installed
    calls = []

    def fail_first_save(entries):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("index locked")
        return real(entries)

    with patch.object(installer, "save_installed", fail_first_save):
        result = receiver.install(provider, _ref(second), version=2, digest=second["digest"])

    assert result["ok"] is False
    _assert_untouched(before, skills_dir, skill_id)


def test_a_share_state_failure_rolls_files_and_index_back(provider, make_mine, skills_dir):
    skill_id, second, before = _failing_update(provider, make_mine, skills_dir)

    with patch.object(skill_state, "update_entry", side_effect=OSError("state write failed")):
        result = receiver.install(provider, _ref(second), version=2, digest=second["digest"])

    assert result["ok"] is False
    _assert_untouched(before, skills_dir, skill_id)


def test_a_successful_update_drops_the_orphan_and_leaves_no_staging(provider, make_mine, skills_dir):
    skill_id, _first, second = _recipient_with_v1_and_v2(provider, make_mine, skills_dir)

    result = receiver.install(provider, _ref(second), version=2, digest=second["digest"])

    assert result["ok"] is True
    assert not (skills_dir / skill_id / "scripts" / "old.py").exists()
    assert skill_state.get_entry(skill_id)["shared_version"] == 2
    _nothing_left_behind(skills_dir)
