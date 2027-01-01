import codecs
import os
import sys, pathlib
from pathlib import Path

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent.parent / "web"))

import pytest
import base64


# ── read_file ────────────────────────────────────────────────────────────────


def test_read_file_text(tmp_path):
    from skills.file_ops.tools import _tool_read_file

    f = tmp_path / "hello.txt"
    f.write_text("hello world", encoding="utf-8")
    result = _tool_read_file(path=str(f))
    assert result.get("error") is None
    assert result["content"] == "hello world"
    assert result["size_bytes"] == len("hello world")


def test_read_file_binary(tmp_path):
    from skills.file_ops.tools import _tool_read_file

    f = tmp_path / "img.bin"
    f.write_bytes(b"\x89PNG\r\n\x1a\n")
    result = _tool_read_file(path=str(f))
    assert result.get("error") is None
    assert result.get("binary") is True
    assert result.get("base64") is not None
    assert base64.b64decode(result["base64"])  # decodeable


def test_read_file_missing(tmp_path):
    from skills.file_ops.tools import _tool_read_file

    result = _tool_read_file(path=str(tmp_path / "nope.txt"))
    assert "error" in result


def test_read_file_on_a_folder_points_to_list_dir(tmp_path):
    from skills.file_ops.tools import _tool_read_file

    result = _tool_read_file(path=str(tmp_path))
    assert "folder" in result["error"] and "list_dir" in result["error"]


def test_read_file_too_large(tmp_path, monkeypatch):
    import skills.file_ops.tools as fo_mod

    monkeypatch.setattr(fo_mod, "_MAX_READ_BYTES", 10)
    from skills.file_ops.tools import _tool_read_file

    f = tmp_path / "big.txt"
    f.write_text("x" * 100, encoding="utf-8")
    result = _tool_read_file(path=str(f))
    assert "error" in result
    assert "too large" in result["error"].lower()


# ── write_file ───────────────────────────────────────────────────────────────


def test_write_file_creates_file(tmp_path):
    from skills.file_ops.tools import _tool_write_file

    dest = tmp_path / "out.txt"
    result = _tool_write_file(path=str(dest), content="hello")
    assert result["ok"] is True
    assert dest.read_text() == "hello"


def test_write_file_creates_parent_dirs(tmp_path):
    from skills.file_ops.tools import _tool_write_file

    dest = tmp_path / "a" / "b" / "c.txt"
    result = _tool_write_file(path=str(dest), content="data")
    assert result["ok"] is True
    assert dest.exists()


def test_write_file_overwrites(tmp_path):
    from skills.file_ops.tools import _tool_write_file

    dest = tmp_path / "x.txt"
    dest.write_text("old")
    result = _tool_write_file(path=str(dest), content="new")
    assert result["ok"] is True
    assert dest.read_text() == "new"


# ── list_dir ─────────────────────────────────────────────────────────────────


def test_list_dir_returns_entries(tmp_path):
    from skills.file_ops.tools import _tool_list_dir

    (tmp_path / "file.txt").write_text("x")
    (tmp_path / "subdir").mkdir()
    result = _tool_list_dir(path=str(tmp_path))
    assert result.get("error") is None
    names = [e["name"] for e in result["entries"]]
    assert "file.txt" in names
    assert "subdir" in names


def test_list_dir_dirs_first(tmp_path):
    from skills.file_ops.tools import _tool_list_dir

    (tmp_path / "afile.txt").write_text("x")
    (tmp_path / "bdir").mkdir()
    result = _tool_list_dir(path=str(tmp_path))
    types = [e["type"] for e in result["entries"]]
    assert types[0] == "dir"


def test_list_dir_missing_path(tmp_path):
    from skills.file_ops.tools import _tool_list_dir

    result = _tool_list_dir(path=str(tmp_path / "nope"))
    assert "error" in result


# ── glob_files ───────────────────────────────────────────────────────────────


def test_glob_files_finds_matches(tmp_path):
    from skills.file_ops.tools import _tool_glob_files

    (tmp_path / "a.py").write_text("")
    (tmp_path / "b.py").write_text("")
    (tmp_path / "c.txt").write_text("")
    result = _tool_glob_files(pattern="*.py", base_path=str(tmp_path))
    assert result["count"] == 2
    assert all(m.endswith(".py") for m in result["matches"])


def test_glob_files_truncates(tmp_path, monkeypatch):
    import skills.file_ops.tools as fo_mod

    monkeypatch.setattr(fo_mod, "_MAX_GLOB", 5)
    from skills.file_ops.tools import _tool_glob_files

    for i in range(10):
        (tmp_path / f"f{i}.txt").write_text("")
    result = _tool_glob_files(pattern="*.txt", base_path=str(tmp_path))
    assert result.get("truncated") is True
    assert len(result["matches"]) == 5


def test_glob_files_finds_nested_matches(tmp_path):
    """Plain filename patterns (no '/' or '\\') must still search recursively —
    this exercises the new os.walk-based fast path, which must not regress the
    prior glob.glob(**, recursive=True) behavior for the common case."""
    from skills.file_ops.tools import _tool_glob_files

    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "deep.py").write_text("")
    (tmp_path / "top.py").write_text("")
    result = _tool_glob_files(pattern="*.py", base_path=str(tmp_path))
    assert result["count"] == 2
    names = {os.path.basename(m) for m in result["matches"]}
    assert names == {"deep.py", "top.py"}


def test_is_filesystem_root_detects_real_root():
    from skills.file_ops.tools import _is_filesystem_root

    real_root = Path(os.path.abspath(os.sep))  # "C:\\" on Windows, "/" on posix
    assert _is_filesystem_root(real_root) is True


def test_is_filesystem_root_false_for_ordinary_dir(tmp_path):
    from skills.file_ops.tools import _is_filesystem_root

    assert _is_filesystem_root(tmp_path) is False


def test_glob_files_rejects_filesystem_root(tmp_path, monkeypatch):
    """A recursive glob starting at a filesystem root must be refused outright
    rather than walking the entire disk — this is the exact failure mode that
    produced a multi-minute apparent hang when a generic skill's instructions
    told the model to search from a nonexistent path that resolved to '/'."""
    import skills.file_ops.tools as fo_mod
    from skills.file_ops.tools import _tool_glob_files

    monkeypatch.setattr(fo_mod, "_is_filesystem_root", lambda p: True)
    result = _tool_glob_files(pattern="SKILL.md", base_path=str(tmp_path))
    assert "error" in result
    assert "filesystem root" in result["error"]
    assert result["matches"] == []


def test_glob_files_stops_at_time_budget(tmp_path, monkeypatch):
    """A huge tree with zero/sparse matches must not hang indefinitely — the
    time-budget check must fire even when os.walk yields no matching files,
    since the prior glob.glob-based implementation only had a check-point
    per MATCH found, which never runs at all when there are no matches."""
    import skills.file_ops.tools as fo_mod

    monkeypatch.setattr(fo_mod, "_GLOB_TIME_BUDGET_SECONDS", 1.0)
    monkeypatch.setattr(fo_mod, "_GLOB_TIME_CHECK_INTERVAL", 1)
    # Deterministic fake clock instead of relying on real elapsed time: on
    # fast test hardware the whole tiny walk below can complete within the
    # OS timer's own resolution, so a real time.monotonic() diff can read as
    # 0.0 on every check and never exceed the budget — flaky, not wrong.
    calls = {"n": 0}

    def _fake_monotonic():
        calls["n"] += 1
        return 0.0 if calls["n"] == 1 else 100.0

    monkeypatch.setattr(fo_mod.time, "monotonic", _fake_monotonic)
    from skills.file_ops.tools import _tool_glob_files

    for i in range(5):
        d = tmp_path / f"d{i}"
        d.mkdir()
        (d / "noise.txt").write_text("")
    result = _tool_glob_files(pattern="NEVER_MATCHES.md", base_path=str(tmp_path))
    assert result.get("timed_out") is True
    assert "error" in result


# ── grep_files ───────────────────────────────────────────────────────────────


def test_grep_files_finds_pattern(tmp_path):
    from skills.file_ops.tools import _tool_grep_files

    (tmp_path / "a.py").write_text("def hello():\n    pass\n")
    (tmp_path / "b.py").write_text("x = 1\n")
    result = _tool_grep_files(pattern="def hello", path=str(tmp_path))
    assert result["count"] == 1
    assert result["matches"][0]["line_number"] == 1


def test_grep_files_no_match(tmp_path):
    from skills.file_ops.tools import _tool_grep_files

    (tmp_path / "a.py").write_text("x = 1\n")
    result = _tool_grep_files(pattern="ZZZNOMATCH", path=str(tmp_path))
    assert result["count"] == 0
    assert result.get("error") is None


# ── delete_file ──────────────────────────────────────────────────────────────
# Deletion is intentionally not supported via any skill — users must delete manually.
# The implementation is commented out in tools.py; these tests verify it stays disabled.

# def test_delete_file_requires_confirmation(tmp_path): ...   # disabled with feature
# def test_delete_file_confirmed_deletes(tmp_path): ...        # disabled with feature
# def test_delete_file_missing_returns_error(tmp_path): ...    # disabled with feature
# def test_delete_file_directory_rejected(tmp_path): ...       # disabled with feature


def test_delete_file_not_in_tool_defs():
    """delete_file must not be exposed as a callable tool."""
    import skills.file_ops.tools as mod

    tool_names = [t["name"] for t in mod.TOOL_DEFS]
    assert "delete_file" not in tool_names


def test_delete_file_not_in_tool_handlers():
    """delete_file must not be registered in TOOL_HANDLERS."""
    import skills.file_ops.tools as mod

    assert "delete_file" not in mod.TOOL_HANDLERS


def test_tool_contract():
    import skills.file_ops.tools as mod
    from skills._skill_utils import validate_tool_contract

    assert validate_tool_contract(mod, "file_ops") is True


# ── append_file ──────────────────────────────────────────────────────────────


def _append(path, content, **kwargs):
    from skills.file_ops.tools import TOOL_HANDLERS

    return TOOL_HANDLERS["append_file"](path=str(path), content=content, **kwargs)


def test_append_adds_to_the_end_and_keeps_what_was_there(tmp_path):
    f = tmp_path / "journal.md"
    f.write_bytes(b"# Journal\nWeek 51: planned.\n")

    result = _append(f, "Week 52: shipped.\n")

    assert result["ok"] and result["size_bytes"] == f.stat().st_size
    assert f.read_bytes() == b"# Journal\nWeek 51: planned.\nWeek 52: shipped.\n"


def test_append_starts_on_a_new_line_and_keeps_windows_line_endings(tmp_path):
    f = tmp_path / "log.txt"
    f.write_bytes(b"one\r\ntwo")

    _append(f, "three\nfour")
    _append(f, "five")

    assert f.read_bytes() == b"one\r\ntwo\r\nthree\r\nfour\r\nfive"


def test_append_creates_a_missing_file_and_its_folder(tmp_path):
    f = tmp_path / "notes" / "new.txt"

    assert _append(f, "first")["created"] is True
    assert f.read_text(encoding="utf-8") == "first"


def test_append_keeps_a_utf16_file_readable(tmp_path):
    f = tmp_path / "excel-export.csv"
    f.write_text("a,b\n", encoding="utf-16")

    _append(f, "café,2\n")

    assert f.read_text(encoding="utf-16") == "a,b\ncafé,2\n"


def test_append_writes_a_byte_order_mark_only_at_the_start(tmp_path):
    f = tmp_path / "excel-export.csv"

    _append(f, "a,b\n", encoding="utf-8-sig")
    _append(f, "c,2\n", encoding="utf-8-sig")

    data = f.read_bytes()
    assert data.startswith(codecs.BOM_UTF8) and data.count(codecs.BOM_UTF8) == 1


@pytest.mark.parametrize("name,data", [
    ("deck.pptx", b"PK\x03\x04rest"),
    ("report.PDF", b"%PDF-1.7"),
    ("photo.bin", b"\x00\x01\x02"),
    ("legacy.txt", "café".encode("latin-1")),
])
def test_append_refuses_a_file_that_is_not_utf8_text(tmp_path, name, data):
    f = tmp_path / name
    f.write_bytes(data)

    assert "error" in _append(f, "more")
    assert f.read_bytes() == data


@pytest.mark.parametrize("name", ["new.docx", "new.xlsx"])
def test_append_does_not_create_a_broken_office_file(tmp_path, name):
    assert "error" in _append(tmp_path / name, "text")
    assert not (tmp_path / name).exists()


@pytest.mark.parametrize("name", ["page.html", "data.json", "feed.xml"])
def test_append_sends_structured_files_to_edit_file(tmp_path, name):
    f = tmp_path / name
    f.write_text("<a></a>", encoding="utf-8")

    assert "edit_file" in _append(f, "more")["error"]
    assert f.read_text(encoding="utf-8") == "<a></a>"


def test_append_leaves_the_file_alone_when_the_text_does_not_fit_its_encoding(tmp_path):
    f = tmp_path / "old.txt"
    f.write_bytes("café\n".encode("latin-1"))

    assert "error" in _append(f, "€", encoding="latin-1")
    assert f.read_bytes() == "café\n".encode("latin-1")


def test_append_refuses_a_secrets_file(tmp_path, monkeypatch):
    from skills.file_ops import tools

    monkeypatch.setattr(tools, "is_secrets_path", lambda p: True)

    assert _append(tmp_path / "x.txt", "text")["error"] == tools.PROTECTED_MSG
    assert not (tmp_path / "x.txt").exists()


def test_append_tells_the_model_where_the_work_onedrive_is():
    from skills.file_ops.tools import _append_description

    assert r"C:\Users\me\OneDrive - Contoso" in _append_description(r"C:\Users\me\OneDrive - Contoso")
    assert "OneDrive" not in _append_description("")


def test_a_request_to_append_loads_the_file_tools():
    from routes.chat import _infer_skills_from_message

    assert "file_ops" in _infer_skills_from_message("Append a new entry each run")


def test_the_onedrive_upload_tool_points_to_append_for_an_existing_file():
    from skills.onedrive.tools import TOOL_DEFS

    upload = next(d for d in TOOL_DEFS if d["name"] == "file_upload")
    assert "append_file" in upload["description"] and "file_ops" in upload["description"]
