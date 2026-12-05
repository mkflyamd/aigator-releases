"""The launch, folder, approval and host approval digests (spec section 6)."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest

from mcp import digests as dg


def _launch(**kw):
    base = dict(command="npx", args=["-y", "pkg@1.0.0"], env_names=["B", "A"], cwd=None, windows=False)
    base.update(kw)
    return dg.launch_digest(**base)


def test_launch_digest_has_the_documented_shape_and_known_value():
    import hashlib
    expected = '{"args":["-y","pkg@1.0.0"],"command":"npx","cwd":null,"env_names":["A","B"],"v":1}'
    assert _launch() == "sha256:" + hashlib.sha256(expected.encode()).hexdigest()


def test_the_order_and_duplicates_of_environment_names_do_not_matter():
    assert _launch(env_names=["A", "B"]) == _launch(env_names=["B", "A", "A"])


def test_values_are_never_part_of_the_digest():
    # the API takes names only; a dict is iterated by key
    assert _launch(env_names={"A": "aigator-fake-api-key", "B": "x"}) == _launch(env_names={"A": "other", "B": "y"})


def test_a_changed_command_argument_or_name_changes_the_launch_digest():
    base = _launch()
    assert _launch(command="uvx") != base
    assert _launch(args=["-y", "pkg@1.0.1"]) != base
    assert _launch(args=["pkg@1.0.0", "-y"]) != base
    assert _launch(env_names=["A", "B", "C"]) != base


def test_cwd_inside_the_server_folder_is_relative_and_other_paths_are_absolute():
    inside = _launch(cwd="/home/u/.gator/skills/s/sub", server_dir="/home/u/.gator/skills/s")
    moved = _launch(cwd="/other/home/.gator/skills/s/sub", server_dir="/other/home/.gator/skills/s")
    assert inside == moved
    assert _launch(cwd="/a/b") != _launch(cwd="/a/c")
    assert _launch(cwd="/a/b") != _launch()


def test_path_separators_do_not_change_the_digest():
    assert _launch(cwd="C:\\x\\y") == _launch(cwd="C:/x/y")


def test_windows_folds_case_in_names_and_paths_and_posix_does_not():
    assert _launch(env_names=["Path"], windows=True) == _launch(env_names=["PATH"], windows=True)
    assert _launch(env_names=["Path"]) != _launch(env_names=["PATH"])
    assert _launch(cwd="C:/X", windows=True) == _launch(cwd="c:/x", windows=True)


# ── folder digest ────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def folder(tmp_path):
    root = tmp_path / "srv"
    (root / "pkg").mkdir(parents=True)
    (root / "server.py").write_text("print(1)")
    (root / "pkg" / "a.py").write_text("a")
    return root


def test_folder_digest_is_stable_and_follows_content(folder):
    first = dg.folder_digest(folder)
    assert dg.folder_digest(folder) == first
    (folder / "pkg" / "a.py").write_text("changed")
    assert dg.folder_digest(folder) != first


def test_any_added_removed_or_renamed_file_changes_it(folder):
    base = dg.folder_digest(folder)
    (folder / "new.txt").write_text("x")
    added = dg.folder_digest(folder)
    assert added != base
    (folder / "new.txt").rename(folder / "other.txt")
    assert dg.folder_digest(folder) != added
    (folder / "other.txt").unlink()
    assert dg.folder_digest(folder) == base


def test_git_pycache_and_state_are_excluded(folder):
    base = dg.folder_digest(folder)
    for sub in (".git", "__pycache__", "pkg/__pycache__", "state"):
        (folder / sub).mkdir(parents=True, exist_ok=True)
        (folder / sub / "f").write_text("noise")
    assert dg.folder_digest(folder) == base


def test_a_nested_directory_called_state_is_not_excluded(folder):
    base = dg.folder_digest(folder)
    (folder / "pkg" / "state").mkdir()
    (folder / "pkg" / "state" / "f").write_text("kept")
    assert dg.folder_digest(folder) != base


def test_the_same_bytes_in_another_folder_give_the_same_digest(folder, tmp_path):
    copy = tmp_path / "copy"
    (copy / "pkg").mkdir(parents=True)
    (copy / "server.py").write_text("print(1)")
    (copy / "pkg" / "a.py").write_text("a")
    assert dg.folder_digest(copy) == dg.folder_digest(folder)


@pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs a privilege on Windows; the junction test covers it")
def test_a_symlink_makes_the_folder_undigestable(folder, tmp_path):
    (folder / "link").symlink_to(tmp_path)
    with pytest.raises(dg.UndigestableFolder):
        dg.folder_digest(folder)


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows only")
def test_a_junction_makes_the_folder_undigestable(folder, tmp_path):
    import subprocess
    target = tmp_path / "target"
    target.mkdir()
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(folder / "jn"), str(target)], capture_output=True)
    assert made.returncode == 0
    try:
        with pytest.raises(dg.UndigestableFolder):
            dg.folder_digest(folder)
    finally:
        os.rmdir(folder / "jn")


# ── uv's managed-Python junction ──────────────────────────────────────────────────────────────────────

def _junction(link, target):
    import subprocess
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
    assert made.returncode == 0, made
    return link


class _Entry:
    """The DirEntry surface the junction rule reads."""

    def __init__(self, path, symlink):
        self.path = str(path)
        self._symlink = symlink

    def is_symlink(self):
        return self._symlink


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows only")
def test_uvs_managed_python_junction_under_deps_python_is_allowed_and_digested(tmp_path):
    server = tmp_path / "srv"
    server.mkdir()
    (server / "server.py").write_text("print(1)")
    root = tmp_path / "deps"
    real = root / "python" / "cpython-3.12.10-windows-x86_64-none"
    (real / "Lib").mkdir(parents=True)
    (real / "python.exe").write_bytes(b"exe")
    (real / "Lib" / "os.py").write_text("os")
    link = _junction(root / "python" / "cpython-3.12-windows-x86_64-none", real)
    try:
        # Allowed: content_digest walks deps as a subfolder, digests the real files behind the junction, and a
        # change there still moves the digest.
        through = dg.content_digest(server, root)
        (real / "Lib" / "os.py").write_text("changed")  # a file behind the junction
        assert dg.content_digest(server, root) != through
        # folder_digest(deps) at the top must agree about allowing it.
        assert dg.folder_digest(root)
    finally:
        os.rmdir(link)


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows only")
def test_a_junction_under_deps_python_pointing_outside_deps_is_undigestable(tmp_path):
    root = tmp_path / "deps"
    (root / "python").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "f").write_text("x")
    link = _junction(root / "python" / "cpython-3.12-windows-x86_64-none", outside)
    try:
        with pytest.raises(dg.UndigestableFolder):
            dg.folder_digest(root)
    finally:
        os.rmdir(link)


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows only")
def test_a_junction_pointing_back_at_its_own_tree_is_undigestable_not_an_infinite_loop(tmp_path):
    # A junction under deps/python whose target is deps itself resolves inside the root and would re-walk everything.
    # It must be refused as a cycle, not loop forever (the digest runs during preparation).
    root = tmp_path / "deps"
    (root / "python").mkdir(parents=True)
    (root / "lib.py").write_text("x")
    link = _junction(root / "python" / "cpython-3.12-windows-x86_64-none", root)
    try:
        with pytest.raises(dg.UndigestableFolder):
            dg.folder_digest(root)
    finally:
        os.rmdir(link)


def test_only_a_junction_directly_inside_a_python_folder_pointing_inside_qualifies(tmp_path):
    # The rule is deliberately narrow: a junction (never a symlink), directly inside a folder named `python`
    # (uv's managed-Python install folder), resolving to a folder still inside the root. content_digest walks
    # deps as a subfolder, so the parent shows up as `deps/python/` — hence a basename match, not `== "python/"`.
    root = tmp_path / "deps"
    real = root / "python" / "cpython-3.12.10-windows-x86_64-none"
    real.mkdir(parents=True)

    def ok(**kw):
        base = dict(rel_parent="deps/python/", is_symlink=False, is_junction=True, target=real,
                    target_is_dir=True, root=root)
        base.update(kw)
        return dg._is_uv_python_junction(**base)

    assert ok() is True
    assert ok(rel_parent="python/") is True                    # folder_digest(deps) walks it at the top
    assert ok(is_symlink=True) is False                        # never a symlink
    assert ok(is_junction=False) is False
    assert ok(rel_parent="deps/python/Lib/") is False          # not directly inside python/
    assert ok(rel_parent="vendor/") is False
    assert ok(target_is_dir=False) is False
    assert ok(target=tmp_path) is False                        # outside the root
    assert ok(target=None) is False


def test_a_missing_folder_is_undigestable(tmp_path):
    with pytest.raises(dg.UndigestableFolder):
        dg.folder_digest(tmp_path / "nope")


def test_unchanged_files_are_not_rehashed(folder, monkeypatch):
    dg.folder_digest(folder)
    opened = []
    real_open = open
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: opened.append(p) or real_open(p, *a, **k))
    dg.folder_digest(folder)
    assert opened == []


# ── approval and host approval ─────────────────────────────────────────────────────────────────────────

def _approval(**kw):
    base = dict(launch="sha256:l", folder="sha256:f", fs_read=["/r/b", "/r/a"], fs_write=["/w"], network=False,
                env_names=["A"], windows=False)
    base.update(kw)
    return dg.approval_digest(**base)


def test_approval_ignores_path_order_and_separators_and_env_value_order():
    assert _approval() == _approval(fs_read=["/r/a", "/r/b"])
    assert dg.approval_digest("l", None, ["C:\\a"], [], False, [], windows=False) == dg.approval_digest("l", None, ["C:/a"], [], False, [], windows=False)


@pytest.mark.parametrize("change", [
    {"launch": "sha256:other"}, {"folder": "sha256:other"}, {"folder": None}, {"fs_read": ["/r/a"]},
    {"fs_write": ["/w", "/x"]}, {"network": True}, {"env_names": ["A", "B"]},
])
def test_any_capability_or_content_change_changes_the_approval(change):
    assert _approval(**change) != _approval()


def test_the_host_approval_changes_with_the_binary_path_and_hash():
    approval = _approval()
    base = dg.host_approval_digest(approval, "/usr/bin/node", "aa", windows=False)
    assert dg.host_approval_digest(approval, "/usr/bin/node", "aa", windows=False) == base
    assert dg.host_approval_digest(approval, "/opt/node", "aa", windows=False) != base
    assert dg.host_approval_digest(approval, "/usr/bin/node", "bb", windows=False) != base
    assert dg.host_approval_digest(_approval(network=True), "/usr/bin/node", "aa", windows=False) != base


def test_binary_hash_follows_the_file_and_is_cached(tmp_path):
    exe = tmp_path / "tool"
    exe.write_bytes(b"one")
    first = dg.binary_sha256(exe)
    assert dg.binary_sha256(exe) == first
    exe.write_bytes(b"twotwo")
    assert dg.binary_sha256(exe) != first


def test_content_digest_covers_the_server_and_deps_folders(folder, tmp_path):
    deps = tmp_path / "deps"
    deps.mkdir()
    (deps / "lib.py").write_text("x")
    both = dg.content_digest(folder, deps)
    assert dg.content_digest(folder, deps) == both
    assert dg.content_digest(folder) != both
    (deps / "lib.py").write_text("changed")
    assert dg.content_digest(folder, deps) != both
