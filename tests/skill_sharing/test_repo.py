"""SkillRepository: hardened local git history for one shared skill."""

import os
import subprocess
from pathlib import Path

import pytest

from marketplace.permissions import files_digest
from skills._sharing import bundle, repo
from skills._sharing.errors import ShareError

NOW = "2026-12-01T00:00:00+00:00"
FILES = {"SKILL.md": b"---\nname: Weekly\ndescription: Summarise\n---\nDo the thing\n"}


@pytest.fixture(autouse=True)
def _fresh_git_status():
    repo._status_cache = None
    yield
    repo._status_cache = None


def _plain_git(cwd, *args, env=None, stdin=None):
    clean = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    clean.update(env or {})
    done = subprocess.run(["git", *args], cwd=cwd, env=clean, capture_output=True, input=stdin, check=True)
    return done.stdout


def _tree_paths(repository, ref="refs/heads/main"):
    out = repo._run(["ls-tree", "-r", "-z", "--name-only", ref], cwd=repository.dir)
    return sorted(p.decode() for p in out.split(b"\0") if p)


def test_git_tree_sha_matches_what_git_computes():
    files = {
        "SKILL.md": b"a\n",
        "a.b": b"1",
        "a/b": b"2",
        "a-b": b"3",
        "docs/deep/er/x.txt": b"4\r\n5\n",
        "docs/y.txt": b"",
        "\u00e9t\u00e9.md": b"unicode",
    }
    repository = repo.SkillRepository("weekly")
    out = repository.commit_version(1, files, author="Me", created_at=NOW)
    assert out["tree"] == repo.git_tree_sha(files)


def test_only_the_shared_file_set_reaches_the_repository(tmp_path):
    skill = tmp_path / "skill"
    (skill / ".hidden").mkdir(parents=True)
    (skill / ".git").mkdir()
    (skill / "scripts").mkdir()
    (skill / "SKILL.md").write_bytes(FILES["SKILL.md"])
    (skill / "scripts" / "run.txt").write_bytes(b"ok")
    (skill / ".env").write_bytes(b"TOKEN=aigator-fake-api-key")
    (skill / "deploy.pem").write_bytes(b"-----BEGIN-----")
    (skill / ".hidden" / "x").write_bytes(b"hidden")
    (skill / ".git" / "config").write_bytes(b"[core]")
    try:
        (skill / "link").symlink_to(skill / ".env")
    except OSError:
        pass
    files, skipped = bundle.scan_skill_dir(skill)
    assert {s["path"] for s in skipped} >= {".env", "deploy.pem", ".hidden/x", ".git/config"}

    repository = repo.SkillRepository("weekly")
    out = repository.commit_version(1, files, author="Me", created_at=NOW)
    assert _tree_paths(repository) == sorted(files) == ["SKILL.md", "scripts/run.txt"]
    assert out["tree"] == repo.git_tree_sha(files)
    assert not (skill / ".git" / "HEAD").exists()


def test_nothing_in_the_work_tree_outside_the_file_set_is_staged(tmp_path):
    repository = repo.SkillRepository("weekly")
    repository.commit_version(1, FILES, author="Me", created_at=NOW)
    (repository.dir / ".env").write_bytes(b"leftover")
    (repository.dir / "stray.txt").write_bytes(b"leftover")
    repository.commit_version(2, {**FILES, "extra.md": b"x"}, author="Me", created_at=NOW)
    assert _tree_paths(repository) == ["SKILL.md", "extra.md"]


def test_paths_that_could_escape_or_hit_git_internals_are_refused():
    repository = repo.SkillRepository("weekly")
    for bad in ("../x", "/abs", "a/../b", "a\\b", ".git/config", "a/.GIT/x", "C:/x", ""):
        with pytest.raises(ShareError) as err:
            repository.commit_version(1, {"SKILL.md": b"x", bad: b"y"}, author="Me", created_at=NOW)
        assert err.value.code == "invalid", bad


def test_pathspec_magic_in_a_file_name_is_taken_literally():
    files = {**FILES, "[ab].txt": b"brackets", "a.txt": b"a"}
    if os.name != "nt":
        files[":(glob)*.md"] = b"magic"
    repository = repo.SkillRepository("weekly")
    repository.commit_version(1, files, author="Me", created_at=NOW)
    assert _tree_paths(repository) == sorted(files)


def test_line_endings_and_attributes_cannot_change_the_digest(tmp_path, monkeypatch):
    hostile = tmp_path / "hostile.gitconfig"
    hostile.write_text("[core]\n\tautocrlf = true\n\teol = crlf\n[filter \"x\"]\n\tclean = false\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(hostile))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Someone Else")
    files = {
        **FILES,
        "crlf.txt": b"one\r\ntwo\r\n",
        "lf.txt": b"one\ntwo\n",
        ".gitattributes": b"* text eol=lf filter=x ident\n",
    }
    repository = repo.SkillRepository("weekly")
    out = repository.commit_version(1, files, author="Me", created_at=NOW)
    committed = repo._read_tree(repository.dir, out["tree"])
    assert committed == files
    assert files_digest(committed) == files_digest(files)
    author = repo._run(["log", "-1", "--format=%an <%ae>", "refs/heads/main"], cwd=repository.dir).decode().strip()
    assert author == "Me <noreply@aigator.invalid>"


def test_commits_are_deterministic_and_tagged_per_version():
    one = repo.SkillRepository("weekly")
    first = one.commit_version(1, FILES, author="Me", created_at=NOW)
    again = one.commit_version(1, FILES, author="Me", created_at=NOW)
    assert first["commit"] == again["commit"]
    other = repo.SkillRepository("weekly2")
    assert other.commit_version(1, FILES, author="Me", created_at=NOW)["commit"] == first["commit"]

    second = one.commit_version(2, {**FILES, "more.md": b"m"}, author="Me", created_at="2026-12-02T00:00:00+00:00")
    assert second["parent"] == first["commit"]
    assert one._tags() == {1: first["commit"], 2: second["commit"]}


def test_renumbering_a_version_replaces_only_its_own_and_later_local_tags():
    repository = repo.SkillRepository("weekly")
    v1 = repository.commit_version(1, FILES, author="Me", created_at=NOW)
    repository.commit_version(2, {**FILES, "a.md": b"a"}, author="Me", created_at=NOW)
    repository.commit_version(3, {**FILES, "a.md": b"a", "b.md": b"b"}, author="Me", created_at=NOW)
    again = repository.commit_version(2, {**FILES, "c.md": b"c"}, author="Me", created_at=NOW)
    assert again["parent"] == v1["commit"]
    assert sorted(repository._tags()) == [1, 2]


def test_incremental_bundles_verify_against_their_predecessor():
    repository = repo.SkillRepository("weekly")
    files2 = {**FILES, "more.md": b"m"}
    files3 = {**FILES, "more.md": b"m2"}
    c1 = repository.commit_version(1, FILES, author="Me", created_at=NOW)
    c2 = repository.commit_version(2, files2, author="Me", created_at=NOW)
    c3 = repository.commit_version(3, files3, author="Me", created_at=NOW)
    b1, b2, b3 = (repository.create_bundle(n) for n in (1, 2, 3))
    assert (b1["base"], b2["base"], b3["base"]) == (0, 1, 2)
    assert len(b2["data"]) < len(b1["data"]) + len(b3["data"]) + 4096

    repo.verify_history([b1["data"]], c1["commit"], files_digest(FILES))
    repo.verify_history([b1["data"], b2["data"], b3["data"]], c3["commit"], files_digest(files3))
    repo.verify_history([b1["data"], b2["data"]], c2["commit"], files_digest(files2))
    with pytest.raises(ShareError) as err:
        repo.verify_history([b2["data"]], c2["commit"], files_digest(files2))
    assert err.value.code == "history_mismatch"


def test_a_commit_whose_files_differ_from_the_approved_digest_is_rejected():
    repository = repo.SkillRepository("weekly")
    c1 = repository.commit_version(1, FILES, author="Me", created_at=NOW)
    data = repository.create_bundle(1)["data"]
    with pytest.raises(ShareError) as err:
        repo.verify_history([data], c1["commit"], files_digest({**FILES, "extra.md": b"x"}))
    assert err.value.code == "history_mismatch"
    assert err.value.message == "History does not match the published skill."


def test_a_tampered_bundle_is_rejected():
    repository = repo.SkillRepository("weekly")
    c1 = repository.commit_version(1, FILES, author="Me", created_at=NOW)
    data = bytearray(repository.create_bundle(1)["data"])
    data[len(data) // 2] ^= 0xFF
    with pytest.raises(ShareError) as err:
        repo.verify_history([bytes(data)], c1["commit"], files_digest(FILES))
    assert err.value.code == "history_mismatch"
    with pytest.raises(ShareError):
        repo.verify_history([b"not a bundle"], c1["commit"], files_digest(FILES))


@pytest.mark.parametrize("commit", ["", "HEAD", "--upload-pack=x", "abc", "G" * 40])
def test_a_commit_id_that_is_not_a_full_hash_never_reaches_git(commit):
    with pytest.raises(ShareError) as err:
        repo.verify_history([], commit, "x")
    assert err.value.code == "history_mismatch"


def test_a_bundle_with_hooks_submodules_and_links_executes_nothing_and_is_rejected(tmp_path):
    hostile = tmp_path / "hostile"
    hostile.mkdir()
    marker = tmp_path / "executed"
    _plain_git(hostile, "init", "--quiet", "--initial-branch=main")
    hook = hostile / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch '{marker.as_posix()}'\n", encoding="utf-8")
    hook.chmod(0o755)
    (hostile / "SKILL.md").write_bytes(FILES["SKILL.md"])
    (hostile / ".gitmodules").write_text(
        '[submodule "x"]\n\tpath = x\n\turl = file:///does/not/exist\n', encoding="utf-8"
    )
    (hostile / ".gitattributes").write_text("* filter=pwn\n", encoding="utf-8")
    _plain_git(hostile, "config", "filter.pwn.clean", f"touch '{marker.as_posix()}'")
    _plain_git(hostile, "add", "-A")
    blob = _plain_git(hostile, "hash-object", "-w", "--stdin", stdin=b"/etc/passwd").decode().strip()
    _plain_git(hostile, "update-index", "--add", "--cacheinfo", f"120000,{blob},link")
    _plain_git(hostile, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},x")
    _plain_git(
        hostile, "commit", "--quiet", "-m", "v1", env={"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@b", "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@b"}
    )
    _plain_git(hostile, "tag", "v1")
    _plain_git(hostile, "bundle", "create", str(tmp_path / "evil.bundle"), "refs/tags/v1")
    commit = _plain_git(hostile, "rev-parse", "HEAD").decode().strip()
    marker.unlink(missing_ok=True)

    with pytest.raises(ShareError) as err:
        repo.verify_history([(tmp_path / "evil.bundle").read_bytes()], commit, files_digest(FILES))
    assert err.value.code == "history_mismatch"
    assert not marker.exists()
    leftovers = [p for p in (tmp_path / "skill-repos").iterdir() if p.name.startswith("gator-history-")]
    assert leftovers == []


def _no_git_process(monkeypatch):
    calls = []

    def fake_run(cmd, *a, **k):
        calls.append(cmd)
        raise AssertionError(f"a process was started: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def test_macos_without_developer_tools_and_without_another_git_starts_no_git_process(monkeypatch):
    monkeypatch.setattr(repo, "_platform_key", lambda: "macos")
    monkeypatch.setattr(repo, "_macos_tools_installed", lambda: False)
    seen = []

    def find(skip=()):
        seen.append(skip)
        return None if "/usr/bin/git" in skip else "/usr/bin/git"

    monkeypatch.setattr(repo, "_find_git", find)
    calls = _no_git_process(monkeypatch)
    status = repo.git_status(refresh=True)
    assert status["available"] is False and calls == [] and seen == [("/usr/bin/git",)]
    assert "xcode-select" in status["install"]["label"]
    with pytest.raises(repo.GitMissing) as err:
        repo.require_git()
    assert err.value.code == "git_missing" and err.value.message == "Publishing needs Git."
    assert err.value.install["url"].startswith("https://git-scm.com/")


def test_macos_without_developer_tools_uses_a_homebrew_git_by_its_resolved_path(monkeypatch):
    monkeypatch.setattr(repo, "_platform_key", lambda: "macos")
    monkeypatch.setattr(repo, "_macos_tools_installed", lambda: False)
    monkeypatch.setattr(repo, "_find_git", lambda skip=(): None if "/usr/bin/git" in skip else "/usr/bin/git")
    assert repo.git_status(refresh=True)["available"] is False

    monkeypatch.setattr(
        repo, "_find_git", lambda skip=(): "/opt/homebrew/bin/git" if "/usr/bin/git" in skip else "/usr/bin/git"
    )
    started = []

    class Done:
        returncode = 0
        stdout = b"git version 2.45.0\n"

    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **k: started.append(cmd) or Done())
    status = repo.git_status(refresh=True)
    assert status["available"] and status["path"] == "/opt/homebrew/bin/git"
    assert started == [["/opt/homebrew/bin/git", "--version"]]


def test_macos_with_developer_tools_checks_the_tools_before_running_git(monkeypatch):
    order = []
    monkeypatch.setattr(repo, "_platform_key", lambda: "macos")
    monkeypatch.setattr(repo, "_macos_tools_installed", lambda: order.append("xcode-select") or True)
    monkeypatch.setattr(repo, "_find_git", lambda skip=(): "/usr/bin/git")

    class Done:
        returncode = 0
        stdout = b"git version 2.39.0\n"

    monkeypatch.setattr(subprocess, "run", lambda cmd, *a, **k: order.append(cmd[0]) or Done())
    assert repo.git_status(refresh=True)["available"] is True
    assert order == ["xcode-select", "/usr/bin/git"]


def test_git_is_never_looked_up_in_the_current_directory(tmp_path, monkeypatch):
    name = "git.exe" if os.name == "nt" else "git"
    (tmp_path / name).write_bytes(b"#!/bin/sh\n")
    (tmp_path / name).chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "relative", str(tmp_path / "nowhere")]))
    assert repo._find_git() is None


def test_the_real_git_on_this_machine_is_found():
    status = repo.git_status(refresh=True)
    assert status["available"] and status["version"].startswith("git version")
    assert Path(status["path"]).is_absolute()
