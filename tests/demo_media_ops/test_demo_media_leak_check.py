"""Deliverables must not point at, or carry, the raw recording they were built from."""

import importlib
import shutil
import subprocess

import demo_media as dm
from tests.demo_media_ops.helpers import make_video

tools = importlib.import_module("skills.gator-demo-recorder.tools")


def _kinds(result):
    return sorted(f["kind"] for f in result["findings"])


def test_clean_project_has_no_findings(project):
    pid, folder = project
    make_video(folder / "final" / "demo_v1.mp4", 3)
    (folder / "final" / "index.html").write_text("<video src='demo_v1.mp4'></video>", encoding="utf-8")
    result = dm.leak_check(pid)
    assert result == {"ok": True, "project_id": pid, "checked": result["checked"], "findings": []}
    assert result["checked"] >= 2


def test_text_file_naming_the_source_recording_is_flagged(project):
    pid, folder = project
    (folder / "final" / "index.html").write_text("<video src='../source/recording.mp4'></video>", encoding="utf-8")
    (folder / "final" / "captions.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")
    result = dm.leak_check(pid)
    assert not result["ok"]
    assert _kinds(result) == ["source_reference"]
    assert result["findings"][0]["rel"] == "final/index.html"
    assert result["findings"][0]["matched"] == "recording.mp4"


def test_source_media_copied_into_the_served_folder_is_flagged(project):
    pid, folder = project
    make_video(folder / "final" / "recording.mp4", 3)
    result = dm.leak_check(pid)
    assert _kinds(result) == ["source_media_in_served"]
    assert result["findings"][0]["rel"] == "final/recording.mp4"


def test_media_metadata_naming_the_source_is_flagged(project):
    pid, folder = project
    out = folder / "final" / "demo_v1.mp4"
    ffmpeg, _ = dm.find_binaries()
    subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(folder / "source" / "recording.mp4"),
                    "-c", "copy", "-metadata", "comment=edited from source/recording.mp4", str(out)], check=True)
    result = dm.leak_check(pid)
    assert _kinds(result) == ["source_in_metadata"]
    assert result["findings"][0]["rel"] == "final/demo_v1.mp4"


def test_source_and_work_folders_are_never_scanned(project):
    pid, folder = project
    (folder / "work").mkdir(exist_ok=True)
    (folder / "work" / "notes.json").write_text('{"raw": "source/recording.mp4"}', encoding="utf-8")
    (folder / "source" / "notes.txt").write_text("recording.mp4", encoding="utf-8")
    assert dm.leak_check(pid)["ok"]


def test_tool_layer_returns_the_same_result(project):
    pid, folder = project
    (folder / "final" / "index.html").write_text("recording.mp4", encoding="utf-8")
    result = tools.TOOL_HANDLERS["demo_leak_check"](project_id=pid)
    assert not result["ok"] and result["findings"][0]["kind"] == "source_reference"
    assert tools.TOOL_HANDLERS["demo_leak_check"](project_id="nope")["error"] == "project_not_found"


def test_renamed_byte_copy_of_the_source_is_flagged(project):
    pid, folder = project
    shutil.copyfile(folder / "source" / "recording.mp4", folder / "final" / "demo_v1.mp4")
    shutil.copyfile(folder / "source" / "recording.mp4", folder / "final" / "download.bin")
    result = dm.leak_check(pid)
    assert not result["ok"]
    assert sorted((f["kind"], f["rel"], f["matched"]) for f in result["findings"]) == [
        ("source_media_in_served", "final/demo_v1.mp4", "recording.mp4"),
        ("source_media_in_served", "final/download.bin", "recording.mp4"),
    ]


def test_a_different_video_is_not_a_content_match(project):
    pid, folder = project
    make_video(folder / "final" / "demo_v1.mp4", 3)
    assert not any(f["kind"] == "source_media_in_served" for f in dm.leak_check(pid)["findings"])


def test_a_same_size_served_file_with_different_content_is_not_a_content_match(project):
    # Same byte length as the source, but not the source: the size shortcut must fall through to the
    # hash comparison and come back clean rather than flagging on size alone.
    pid, folder = project
    raw = (folder / "source" / "recording.mp4").read_bytes()
    flipped = bytearray(raw)
    flipped[-1] ^= 0xFF
    served = folder / "final" / "demo_v1.mp4"
    served.write_bytes(bytes(flipped))
    assert served.stat().st_size == (folder / "source" / "recording.mp4").stat().st_size
    assert not any(f["kind"] == "source_media_in_served" for f in dm.leak_check(pid)["findings"])


def test_a_source_in_an_extra_accepted_format_is_fingerprinted(project):
    # .m4v/.aac/.ogg/.flac uploads are accepted sources; a renamed copy of one must be caught. Give the
    # source distinct bytes (so only it, never recording.mp4, can match the served file) and drop a
    # renamed copy in the served folder.
    pid, folder = project
    raw = (folder / "source" / "recording.mp4").read_bytes()
    extra = bytearray(raw)
    extra[0] ^= 0xFF
    (folder / "source" / "extra.m4v").write_bytes(bytes(extra))
    shutil.copyfile(folder / "source" / "extra.m4v", folder / "final" / "download.bin")
    result = dm.leak_check(pid)
    assert ("source_media_in_served", "final/download.bin", "extra.m4v") in [
        (f["kind"], f["rel"], f["matched"]) for f in result["findings"]
    ]


def test_a_source_too_large_to_hash_fails_closed_on_any_same_size_served_file(project, monkeypatch):
    pid, folder = project
    monkeypatch.setattr(dm, "_MAX_HASH_BYTES", 1)
    shutil.copyfile(folder / "source" / "recording.mp4", folder / "final" / "demo_v1.mp4")
    result = dm.leak_check(pid)
    assert not result["ok"]
    assert [(f["kind"], f["rel"], f["matched"]) for f in result["findings"]] == [
        ("source_unverifiable", "final/demo_v1.mp4", "recording.mp4"),
    ]


def test_an_unreadable_same_size_served_file_fails_closed(project, monkeypatch):
    pid, folder = project
    shutil.copyfile(folder / "source" / "recording.mp4", folder / "final" / "demo_v1.mp4")
    served = folder / "final" / "demo_v1.mp4"
    real = dm._sha256

    def flaky(path):
        if path == served:
            raise OSError("locked")
        return real(path)

    monkeypatch.setattr(dm, "_sha256", flaky)
    result = dm.leak_check(pid)
    assert [(f["kind"], f["rel"]) for f in result["findings"]] == [("source_unverifiable", "final/demo_v1.mp4")]
