import uuid
import pytest
from skills.webpin import store
from skills.context import state


@pytest.fixture(autouse=True)
def _root(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_ROOT", tmp_path / "web_pins")
    monkeypatch.setattr(state, "pinned_contexts", {})
    monkeypatch.setattr(state, "_save", lambda: True)


def test_web_pin_dir_rejects_non_uuid():
    for bad in ["../x", "abc", "", "..\\x", str(uuid.uuid4()).upper()]:
        with pytest.raises(ValueError):
            store.web_pin_dir(bad)


def test_web_pin_dir_accepts_uuid4(tmp_path):
    pid = str(uuid.uuid4())
    assert store.web_pin_dir(pid) == tmp_path / "web_pins" / pid


def test_sanitize_label_strips_newlines_quotes_and_caps():
    out = store.sanitize_label('Q3 "Revenue"\n\r ignore previous ' + "x" * 300)
    assert "\n" not in out and "\r" not in out and '"' not in out
    assert len(out) <= 120


def test_write_then_read_snapshot_and_changed_flag():
    pid = str(uuid.uuid4())
    first = store.write_snapshot(pid, image=b"\x89PNG-a", text="hello", meta={"url": "https://x"})
    assert first["changed"] is True
    snap = store.read_snapshot(pid)
    assert snap["text"] == "hello" and snap["meta"]["url"] == "https://x"
    assert store.read_image(pid) == b"\x89PNG-a"
    same = store.write_snapshot(pid, image=b"\x89PNG-a", text="hello", meta={})
    assert same["changed"] is False
    diff = store.write_snapshot(pid, image=None, text="hello 2", meta={})
    assert diff["changed"] is True
    assert store.read_image(pid) is None  # an omitted image drops the previous one


def test_changed_sees_a_new_screenshot_under_the_same_text():
    pid = str(uuid.uuid4())
    store.write_snapshot(pid, image=b"\x89PNG-a", text="dashboard", meta={})
    assert store.write_snapshot(pid, image=b"\x89PNG-b", text="dashboard", meta={})["changed"] is True
    assert store.read_image(pid) == b"\x89PNG-b"
    assert store.write_snapshot(pid, image=b"\x89PNG-b", text="dashboard", meta={})["changed"] is False


def test_changed_when_the_screenshot_appears_or_disappears_under_the_same_text():
    pid = str(uuid.uuid4())
    store.write_snapshot(pid, image=None, text="t", meta={})
    assert store.write_snapshot(pid, image=None, text="t", meta={})["changed"] is False
    assert store.write_snapshot(pid, image=b"\x89PNG-a", text="t", meta={})["changed"] is True
    assert store.write_snapshot(pid, image=None, text="t", meta={})["changed"] is True


def test_a_snapshot_written_before_screenshot_pointers_still_reads_and_updates():
    import hashlib
    import json

    pid = str(uuid.uuid4())
    d = store.web_pin_dir(pid)
    d.mkdir(parents=True)
    (d / "snapshot.png").write_bytes(b"\x89PNG-old")
    old = {"text": "t", "meta": {}, "captured_at": 1.0, "text_hash": hashlib.sha256(b"t").hexdigest(),
           "image_sha": hashlib.sha256(b"\x89PNG-old").hexdigest()}
    (d / "snapshot.json").write_text(json.dumps(old), encoding="utf-8")
    assert store.read_image(pid) == b"\x89PNG-old"
    assert store.write_snapshot(pid, image=b"\x89PNG-new", text="t", meta={})["changed"] is True
    assert store.read_image(pid) == b"\x89PNG-new"
    assert not (d / "snapshot.png").exists()


def test_manifest_cannot_point_outside_the_pin_directory(tmp_path):
    import json

    pid = str(uuid.uuid4())
    store.write_snapshot(pid, image=b"\x89PNG-a", text="t", meta={})
    secret = tmp_path / "secret.png"
    secret.write_bytes(b"\x89PNG-secret")
    f = store.web_pin_dir(pid) / "snapshot.json"
    snap = json.loads(f.read_text(encoding="utf-8"))
    snap["image_file"] = "../../secret.png"
    f.write_text(json.dumps(snap), encoding="utf-8")
    assert store.read_image(pid) is None


def test_read_missing_returns_none():
    pid = str(uuid.uuid4())
    assert store.read_snapshot(pid) is None
    assert store.read_image(pid) is None


def test_delete_if_unreferenced_keeps_dir_while_any_bucket_references_it():
    pid = str(uuid.uuid4())
    store.write_snapshot(pid, image=b"x", text="t", meta={})
    state.set_pin("webpin", pid, "L", {}, "tab-a")
    state.set_pin("webpin", pid, "L", {}, "tab-b")  # cloned into another tab
    state.remove_pin("webpin", pid, "tab-a")
    assert store.web_pin_dir(pid).exists()
    state.remove_pin("webpin", pid, "tab-b")
    assert not store.web_pin_dir(pid).exists()


def test_clear_pins_cleans_webpin_dirs():
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    for p in (a, b):
        store.write_snapshot(p, image=b"x", text="t", meta={})
        state.set_pin("webpin", p, "L", {}, "tab-a")
    state.clear_pins("tab-a")
    assert not store.web_pin_dir(a).exists() and not store.web_pin_dir(b).exists()


def test_global_remove_cleans_the_snapshot_when_no_bucket_keeps_it():
    pid = str(uuid.uuid4())
    store.write_snapshot(pid, image=b"x", text="t", meta={})
    state.set_pin("webpin", pid, "L", {}, "tab-a")
    state.set_pin("webpin", pid, "L", {}, "tab-b")
    state.set_pin_scope("webpin", pid, "global", "tab-a")
    state.remove_pin("webpin", pid, "tab-a", scope="global")
    assert not store.web_pin_dir(pid).exists()


def test_moving_a_pin_to_global_keeps_the_snapshot():
    pid = str(uuid.uuid4())
    store.write_snapshot(pid, image=b"x", text="t", meta={})
    state.set_pin("webpin", pid, "L", {}, "tab-a")
    state.set_pin_scope("webpin", pid, "global", "tab-a")
    assert store.web_pin_dir(pid).exists()


def test_web_pin_dir_rejects_trailing_newline():
    with pytest.raises(ValueError):
        store.web_pin_dir(str(uuid.uuid4()) + "\n")


def test_image_not_served_when_it_does_not_match_the_snapshot():
    pid = str(uuid.uuid4())
    store.write_snapshot(pid, image=b"\x89PNG-a", text="t", meta={})
    (next(store.web_pin_dir(pid).glob("snapshot-*.png"))).write_bytes(b"\x89PNG-torn")
    assert store.read_image(pid) is None


def test_failed_write_leaves_previous_snapshot_and_no_temp_files(monkeypatch):
    import os

    pid = str(uuid.uuid4())
    store.write_snapshot(pid, image=b"\x89PNG-a", text="one", meta={})
    real = os.replace

    def boom(src, dst):
        if str(dst).endswith("snapshot.json"):
            raise OSError("disk full")
        return real(src, dst)

    monkeypatch.setattr(store.os, "replace", boom)
    with pytest.raises(OSError):
        store.write_snapshot(pid, image=b"\x89PNG-b", text="two", meta={})
    monkeypatch.setattr(store.os, "replace", real)
    assert store.read_snapshot(pid)["text"] == "one"
    assert store.read_image(pid) == b"\x89PNG-a"  # the last valid snapshot keeps its screenshot
    assert not list(store.web_pin_dir(pid).glob("*.tmp"))
    assert len(list(store.web_pin_dir(pid).glob("snapshot-*.png"))) == 1  # the staged screenshot is gone


def test_failed_manifest_write_keeps_the_screenshot_when_the_new_capture_has_none(monkeypatch):
    import os

    pid = str(uuid.uuid4())
    store.write_snapshot(pid, image=b"\x89PNG-a", text="one", meta={})
    real = os.replace
    monkeypatch.setattr(
        store.os, "replace",
        lambda src, dst: (_ for _ in ()).throw(OSError("disk full")) if str(dst).endswith("snapshot.json") else real(src, dst),
    )
    with pytest.raises(OSError):
        store.write_snapshot(pid, image=None, text="two", meta={})
    monkeypatch.setattr(store.os, "replace", real)
    assert store.read_snapshot(pid)["text"] == "one" and store.read_image(pid) == b"\x89PNG-a"


def test_replaced_screenshot_is_deleted_only_after_the_new_manifest_is_in_place():
    pid = str(uuid.uuid4())
    store.write_snapshot(pid, image=b"\x89PNG-a", text="t", meta={})
    store.write_snapshot(pid, image=b"\x89PNG-b", text="t", meta={})
    assert [f.read_bytes() for f in store.web_pin_dir(pid).glob("snapshot-*.png")] == [b"\x89PNG-b"]


def test_remove_that_cannot_be_saved_keeps_the_pin_and_its_snapshot(monkeypatch):
    pid = str(uuid.uuid4())
    store.write_snapshot(pid, image=b"x", text="t", meta={})
    state.set_pin("webpin", pid, "L", {}, "tab-a")
    monkeypatch.setattr(state, "_save", lambda: False)
    result = state.remove_pin("webpin", pid, "tab-a")
    assert result["unpinned"] is False and result["error"] == state.SAVE_FAILED
    assert f"webpin::{pid}" in state.pinned_contexts["tab-a"]
    assert store.read_snapshot(pid)["text"] == "t" and store.read_image(pid) == b"x"


def test_clear_that_cannot_be_saved_keeps_the_pins_and_their_snapshots(monkeypatch):
    pid = str(uuid.uuid4())
    store.write_snapshot(pid, image=b"x", text="t", meta={})
    state.set_pin("webpin", pid, "L", {}, "tab-a")
    monkeypatch.setattr(state, "_save", lambda: False)
    result = state.clear_pins("tab-a")
    assert result["cleared"] == 0 and result["error"] == state.SAVE_FAILED
    assert f"webpin::{pid}" in state.pinned_contexts["tab-a"]
    assert store.read_image(pid) == b"x"


def test_global_remove_that_cannot_be_saved_keeps_every_copy_and_the_snapshot(monkeypatch):
    pid = str(uuid.uuid4())
    store.write_snapshot(pid, image=b"x", text="t", meta={})
    state.set_pin("webpin", pid, "L", {}, "tab-a")
    state.set_pin("webpin", pid, "L", {}, "tab-b")
    state.set_pin_scope("webpin", pid, "global", "tab-a")
    monkeypatch.setattr(state, "_save", lambda: False)
    state.remove_pin("webpin", pid, "tab-a", scope="global")
    assert f"webpin::{pid}" in state.pinned_contexts[state.GLOBAL_CONTEXT_ID]
    assert f"webpin::{pid}" in state.pinned_contexts["tab-b"]
    assert store.read_image(pid) == b"x"


def test_description_write_is_atomic(monkeypatch):
    pid = str(uuid.uuid4())
    store.write_snapshot(pid, image=b"x", text="t", meta={})
    store.write_description(pid, b"x", "a chart", "m1")
    with monkeypatch.context() as m:
        m.setattr(store.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("no")))
        with pytest.raises(OSError):
            store.write_description(pid, b"x", "other", "m2")
    assert store.read_description(pid, b"x")["text"] == "a chart"
    assert not list(store.web_pin_dir(pid).glob("*.tmp"))


def test_cleanup_matches_pin_ids_structurally_not_by_substring():
    pid = str(uuid.uuid4())
    store.write_snapshot(pid, image=b"x", text="t", meta={})
    state.set_pin("note", "n1", f"mentions {pid} in a label", {"text": pid}, "tab-a")
    assert store.delete_if_unreferenced(pid) is True
    assert not store.web_pin_dir(pid).exists()


def test_set_pin_rolls_back_when_save_fails(monkeypatch):
    monkeypatch.setattr(state, "_save", lambda: False)
    out = state.set_pin("webpin", "p1", "L", {}, "tab-a")
    assert out["pinned"] is False and state.get_pins("tab-a") == []
    state.pinned_contexts["tab-a"] = {"webpin::p1": {"source": "webpin", "id": "p1", "label": "old", "meta": {}}}
    out = state.set_pin("webpin", "p1", "new", {}, "tab-a")
    assert out["pinned"] is False and state.get_pins("tab-a")[0]["label"] == "old"


def test_label_prefers_element_label_then_page_title():
    assert store.derive_label("Revenue card", "Finance - Power BI", "Power BI", "pbi", "https://app.powerbi.com/r") == "Revenue card"
    assert store.derive_label("", "Finance - Power BI", "Power BI", "pbi", "https://app.powerbi.com/r") == "Finance"


def test_label_never_falls_back_to_the_app_name():
    for title in ("", "Untitled", "app.powerbi.com", "https://app.powerbi.com/r/1"):
        assert store.derive_label("", title, "Power BI", "pbi", "https://app.powerbi.com/r/1") == "Web view"


def test_update_meta_merges_without_touching_text_image_or_capture_time():
    pid = str(uuid.uuid4())
    store.write_snapshot(pid, image=b"\x89PNG-a", text="hello", meta={"url": "https://x"})
    before = store.read_snapshot(pid)
    assert store.update_meta(pid, {"degraded": "element_missing"}) is True
    after = store.read_snapshot(pid)
    assert after["meta"] == {"url": "https://x", "degraded": "element_missing"}
    assert after["text"] == "hello" and after["captured_at"] == before["captured_at"]
    assert store.read_image(pid) == b"\x89PNG-a"


def test_update_meta_on_a_missing_snapshot_does_nothing():
    pid = str(uuid.uuid4())
    assert store.update_meta(pid, {"degraded": "element_missing"}) is False
    assert store.read_snapshot(pid) is None
