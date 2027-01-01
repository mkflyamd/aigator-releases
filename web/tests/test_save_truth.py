"""A change that did not reach the file is never reported as saved."""

import asyncio
import contextlib
import json
import os
import sys
from types import ModuleType, SimpleNamespace

import httpx
import pytest
from docx import Document
from pptx import Presentation
from pptx.util import Inches

import agent_loop
import app  # noqa: F401 — populates registries
import run_outcome
import save_check
from llm.base import ToolCall
from skills.docx import tools as docx_tools
from skills.ppt import tools as ppt_tools


def _deck(path, lines=("Gator Status Count: 13 (updated 15:20 PST)", "Second bullet")):
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "Status"
    frame = slide.placeholders[1].text_frame
    frame.text = lines[0]
    for line in lines[1:]:
        frame.add_paragraph().text = line
    prs.save(path)
    return str(path)


def _body(path):
    return Presentation(path).slides[0].placeholders[1].text_frame


class _PowerPointText:
    """A PowerPoint TextRange: Characters() counts UTF-16 units from 1, not Python characters."""

    def __init__(self, text):
        self.units = bytearray(text.encode("utf-16-le"))

    @property
    def Text(self):
        return self.units.decode("utf-16-le")

    def Characters(self, start, length):
        units, cut = self.units, slice((start - 1) * 2, (start - 1 + length) * 2)

        class _Span:
            Text = property(None, lambda _, value: units.__setitem__(cut, value.encode("utf-16-le")))

        return _Span()


@pytest.mark.parametrize("find, new", [("Count: 13", "Count: 14"), ("🚀 ready", "🚀 done")])
def test_replace_in_an_open_deck_edits_the_right_characters_after_an_emoji(find, new):
    text = _PowerPointText("📈 Status 🚀 ready, Count: 13")
    shape = SimpleNamespace(Type=1, HasTable=False, HasTextFrame=True, TextFrame=SimpleNamespace(TextRange=text))
    expected = text.Text.replace(find, new)

    assert ppt_tools._replace_on_com_slide(SimpleNamespace(Shapes=[shape]), 1, find, new) is None
    assert text.Text == expected


# ── OneDrive upload ──────────────────────────────────────────────────────────


@pytest.fixture
def onedrive(tmp_path, monkeypatch):
    """A fake Graph for one deck; set `.put_status` / `.session_status` to refuse."""
    raw = open(_deck(tmp_path / "cloud.pptx"), "rb").read()
    fake = SimpleNamespace(put_status=200, session_status=200, uploaded=[], urls=[])

    def not_in_my_drive(*a, **k):
        raise RuntimeError("itemNotFound")

    class Client:
        def __init__(self, *a, **k):
            pass

        def close(self):
            pass

        def get(self, url, **k):
            fake.urls.append(url)
            return httpx.Response(200, content=raw, request=httpx.Request("GET", url))

        def post(self, url, **k):
            fake.urls.append(url)
            return httpx.Response(
                fake.session_status, json={"uploadUrl": "https://upload.invalid/1"},
                request=httpx.Request("POST", url))

        def put(self, url, content=b"", **k):
            fake.uploaded.append(content)
            return httpx.Response(fake.put_status, request=httpx.Request("PUT", url))

    monkeypatch.setattr(httpx, "Client", Client)
    import skills._m365.helpers as helpers
    import skills.onedrive.tools as od
    monkeypatch.setattr(helpers, "get_skill_client",
                        lambda _dir: SimpleNamespace(get_token=lambda: "aigator-fake-api-key", get=not_in_my_drive))
    monkeypatch.setattr(od, "_try_direct_lookup_with_download_url",
                        lambda *a: {"meta": {"id": "ITEM", "name": "deck.pptx"}, "drive_id": "D"})
    return fake


def _update_cloud(**kw):
    kw.setdefault("update_type", "title")
    kw.setdefault("new_text", "New")
    return ppt_tools._tool_update_pptx(slide_number=1, file_path="onedrive://ITEM", **kw)


@pytest.mark.parametrize("where", ["put_status", "session_status"])
def test_a_locked_onedrive_deck_is_reported_as_open(onedrive, where):
    setattr(onedrive, where, 423)

    result = _update_cloud()

    assert "ok" not in result
    assert "deck.pptx is open somewhere" in result["error"]
    assert result["not_saved"] == "Not saved: deck.pptx is open somewhere. Close it and run this again."


def test_any_other_refused_upload_is_not_a_save(onedrive):
    onedrive.put_status = 500

    result = _update_cloud()

    assert "ok" not in result
    assert result["not_saved"] == "Not confirmed: check deck.pptx, OneDrive did not confirm the save."


def test_an_accepted_upload_is_a_save(onedrive):
    result = _update_cloud()

    assert result["ok"] and onedrive.uploaded
    assert "not_saved" not in result


def test_a_locked_word_file_that_word_cannot_edit_is_not_saved(monkeypatch):
    def locked(*a, **k):
        raise docx_tools._OneDriveLocked("plan.docx")

    import skills._office_com as com
    monkeypatch.setattr(docx_tools, "_onedrive_docx_context", locked)
    monkeypatch.setattr(com, "get_word_app", lambda: (object(), None))
    monkeypatch.setattr(com, "get_word_document", lambda *a: (None, "not open here"))

    result = docx_tools._tool_update_docx("onedrive://ITEM", "find_replace", find_text="a", replace_text="b")

    assert "plan.docx is open somewhere" in result["error"]
    assert result["not_saved"].startswith("Not saved: plan.docx is open somewhere")


# ── Updates that change nothing ──────────────────────────────────────────────


def test_an_update_that_matches_no_shape_is_an_error(tmp_path):
    path = tmp_path / "blank.pptx"
    prs = Presentation()
    prs.slides.add_slide(prs.slide_layouts[6])
    prs.save(path)

    result = ppt_tools._tool_update_pptx("title", slide_number=1, new_text="x", file_path=str(path))

    assert "ok" not in result and "Nothing was changed" in result["error"]


def test_a_batch_with_a_failed_operation_is_an_error(tmp_path):
    path = _deck(tmp_path / "d.pptx")

    result = ppt_tools._tool_update_pptx("batch", file_path=path, operations=[
        {"slide_number": 1, "update_type": "title", "new_text": "A"},
        {"slide_number": 9, "update_type": "title", "new_text": "B"},
    ])

    assert "ok" not in result
    assert result["error"].startswith("Only 1 of 2 changes were made.")


# ── Find and replace ─────────────────────────────────────────────────────────


def _replace(path, find, new):
    return ppt_tools._tool_update_pptx(
        "replace", slide_number=1, find_text=find, new_text=new, file_path=path)


def test_replace_changes_only_the_text_and_keeps_formatting(tmp_path):
    path = _deck(tmp_path / "d.pptx")
    prs = Presentation(path)
    paragraph = prs.slides[0].placeholders[1].text_frame.paragraphs[0]
    paragraph.runs[0].text = "Gator Status Count: "
    paragraph.runs[0].font.bold = True
    for part in ("1", "3 (updated 15:20 PST)"):
        paragraph.add_run().text = part
    prs.save(path)

    result = _replace(path, "Count: 13", "Count: 14")

    assert result["ok"]
    runs = _body(path).paragraphs[0].runs
    assert [r.text for r in runs] == ["Gator Status Count: ", "1", "4 (updated 15:20 PST)"]
    assert runs[0].font.bold is True and runs[1].font.bold is None
    assert _body(path).paragraphs[1].text == "Second bullet"


@pytest.mark.parametrize("find, new, expected", [
    ("Second", "Second new", "Second new bullet"),   # insertion only
    ("Second bullet", "Bullet", "Bullet"),
    ("Second ", "", "bullet"),
])
def test_replace_handles_insertions_and_removals(tmp_path, find, new, expected):
    path = _deck(tmp_path / "d.pptx")

    assert _replace(path, find, new)["ok"]
    assert _body(path).paragraphs[1].text == expected


def test_replace_reaches_table_cells(tmp_path):
    path = tmp_path / "t.pptx"
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    table = slide.shapes.add_table(1, 1, Inches(1), Inches(1), Inches(3), Inches(1)).table
    table.cell(0, 0).text = "Open: 4"
    prs.save(path)

    assert _replace(str(path), "Open: 4", "Open: 5")["ok"]
    assert Presentation(str(path)).slides[0].shapes[0].table.cell(0, 0).text == "Open: 5"


@pytest.mark.parametrize("find, says", [("Count: 99", "was not found"), ("t", "appears")])
def test_replace_changes_nothing_unless_there_is_exactly_one_match(tmp_path, find, says):
    path = _deck(tmp_path / "d.pptx")
    before = open(path, "rb").read()

    result = _replace(path, find, "z")

    assert says in result["error"] and "Nothing was changed" in result["error"]
    assert open(path, "rb").read() == before


# ── Saved on this computer but not uploaded ──────────────────────────────────


@pytest.fixture
def synced(tmp_path, monkeypatch):
    """`.state` is what Windows reports for every file; None means not cloud-synced."""
    fake = SimpleNamespace(state=2)
    monkeypatch.setattr(save_check, "_provider_state", lambda _path: fake.state)
    monkeypatch.setattr(save_check, "WAIT_SECONDS", 0)
    return fake


def _confirm(inputs, result=None, write=True):
    async def go():
        started = save_check.started()
        if write:
            with open(inputs["file_path"], "w") as fh:
                fh.write("x")
        return await save_check.confirm_upload(result or {"ok": True}, inputs, started)

    return asyncio.run(go())


def test_a_save_that_onedrive_has_not_uploaded_says_so(tmp_path, synced):
    synced.state = 4
    path = str(tmp_path / "deck.pptx")

    result = _confirm({"file_path": path})

    assert result["upload"] == {
        "file": os.path.normcase(path),
        "confirmed": False,
        "reason": "Saved on this computer only: OneDrive has not uploaded deck.pptx.",
    }
    assert "may be open somewhere else" in result["warning"]


@pytest.mark.parametrize("state", [1, 2, 3])
def test_an_uploaded_save_is_confirmed(tmp_path, synced, state):
    synced.state = state

    result = _confirm({"file_path": str(tmp_path / "deck.pptx")})

    assert result["upload"]["confirmed"] is True and "warning" not in result


@pytest.mark.parametrize("case", ["read_only", "not_synced", "failed"])
def test_nothing_is_claimed_about_other_calls(tmp_path, synced, case):
    synced.state = 4
    path = tmp_path / "deck.pptx"
    if case == "read_only":
        path.write_text("x")
        os.utime(path, (1, 1))
    if case == "not_synced":
        synced.state = None
    result = {"error": "no"} if case == "failed" else {"ok": True}

    assert "upload" not in _confirm({"file_path": str(path)}, result, write=case != "read_only")


@pytest.fixture
def refused():
    token = run_outcome.refused_in_run.set({})
    yield run_outcome.refused_in_run.get()
    run_outcome.refused_in_run.reset(token)


def test_a_run_remembers_an_unsaved_change_until_that_file_is_confirmed(refused):
    pending = {"ok": True, "upload": {"file": "d.pptx", "confirmed": False, "reason": "not uploaded"}}
    run_outcome.note_tool_result("update_pptx", pending, {"n": 1})
    run_outcome.note_tool_result("read_pptx", {"ok": True}, {"file_path": "d.pptx"})
    assert list(refused.values()) == ["not uploaded"]

    run_outcome.note_tool_result("update_pptx", {"ok": True, "upload": {"file": "d.pptx", "confirmed": True}}, {"n": 2})
    assert refused == {}


def test_a_run_remembers_a_refused_save(refused):
    run_outcome.note_tool_result("update_pptx", {"error": "e", "not_saved": "Not saved: open."}, {"n": 1})

    assert list(refused.values()) == ["Not saved: open."]


class _OneCallProvider:
    is_subscription = False

    def __init__(self, path):
        self.path = path
        self.calls = 0

    async def stream_turn(self, model, system, msgs, tools):
        self.calls += 1
        first = self.calls == 1
        yield {
            "type": "done", "stop_reason": "tool_use" if first else "end_turn", "text": "" if first else "ok",
            "thinking": "", "usage": {},
            "raw_content": [],
            "tool_calls": [ToolCall("t1", "save_note", {"file_path": self.path})] if first else [],
        }

    def normalize_tool_schema(self, tool):
        return tool

    def build_assistant_message(self, raw_content):
        return {"role": "assistant", "content": raw_content}

    def build_tool_result_message(self, tool_calls, results):
        return {"role": "user", "content": json.dumps(results)}


def test_the_loop_checks_the_upload_after_a_tool_writes(tmp_path, synced, refused):
    synced.state = 4
    path = str(tmp_path / "note.txt")
    tool = {"name": "save_note", "description": "save", "input_schema": {"type": "object", "properties": {}}}
    msgs = [{"role": "user", "content": "save it"}]

    async def execute(name, inputs):
        with open(inputs["file_path"], "w") as fh:
            fh.write("x")
        return {"ok": True}

    async def go():
        async for _ in agent_loop._single_agent_loop(
            _OneCallProvider(path), "m", "sys", msgs, [tool], execute, set(), {},
            lambda *a, **k: None, "safe", context_id="tab-1",
        ):
            pass

    asyncio.run(go())

    assert "has not uploaded note.txt" in json.dumps(msgs)
    assert list(refused.values()) == ["Saved on this computer only: OneDrive has not uploaded note.txt."]


@pytest.mark.parametrize("tool, key", [
    ("update_pptx", "file_path"), ("update_docx", "file_path"), ("edit_file", "path"), ("append_file", "path"),
])
def test_a_run_remembers_a_failed_edit_until_that_file_is_edited(refused, tool, key):
    run_outcome.note_tool_result(tool, {"error": "'13' was not found. Nothing was changed."}, {key: "d.pptx", "n": 1})
    run_outcome.note_tool_result(tool, {"ok": True}, {key: "other.pptx"})
    assert list(refused.values()) == ["Not changed: '13' was not found. Nothing was changed."]

    run_outcome.note_tool_result(tool, {"ok": True}, {key: "d.pptx", "n": 2})
    assert refused == {}


def test_a_refused_save_is_forgotten_once_a_retry_saves_that_file(refused):
    locked = {"error": "e", "not_saved": "Not saved: deck.pptx is open somewhere."}
    run_outcome.note_tool_result("update_pptx", locked, {"file_path": "onedrive://A", "n": 1})
    assert list(refused.values()) == ["Not saved: deck.pptx is open somewhere."]

    run_outcome.note_tool_result("update_pptx", {"ok": True}, {"file_path": "onedrive://A", "n": 2})
    assert refused == {}


def test_a_failed_read_does_not_mark_the_run(refused):
    run_outcome.note_tool_result("read_file", {"error": "missing"}, {"path": "d.txt"})

    assert refused == {}


@pytest.mark.parametrize("tool, inputs", [
    ("file_upload", {"local_path": "C:/r.xlsx"}),
    ("create_onenote_page", {"section_id": "s", "title": "Notes"}),
    ("create_contact", {"email": "a@contoso.test"}),
    ("update_confluence_page", {"page_id": "1"}),
    ("file_transfer", {"source_item_id": "a", "dest_folder_id": "f"}),
    ("jira_mutate", {"issue_key": "AB-1"}),
    ("pptx_write_table_cell", {"file_path": "d.pptx"}),
    ("create_docx", {"file_path": "d.docx"}),
])
def test_a_failed_change_stays_on_the_run_until_it_succeeds(refused, tool, inputs):
    run_outcome.note_tool_result(tool, {"error": "The server said no."}, inputs)
    assert list(refused.values()) == ["Not changed: The server said no."]

    run_outcome.note_tool_result(tool, {"ok": True}, {**inputs, "retry": 1})
    assert refused == {}


def test_a_refused_schedule_change_marks_the_run(refused):
    run_outcome.note_tool_result("update_schedule", {"error": "schedule_change_not_allowed_unattended"}, {"n": 1})

    assert list(refused.values()) == [run_outcome.REFUSED_SCHEDULE]


@pytest.mark.parametrize("tool", ["read_email", "jira_search", "run_command"])
def test_a_failed_lookup_does_not_mark_the_run(refused, tool):
    run_outcome.note_tool_result(tool, {"error": "nothing found"}, {"n": 1})

    assert refused == {}


def test_another_edit_of_the_same_file_does_not_hide_a_failed_one(refused):
    run_outcome.note_tool_result("pptx_write_table_cell", {"error": "no such cell"}, {"file_path": "d.pptx"})
    run_outcome.note_tool_result("pptx_set_shape", {"ok": True}, {"file_path": "d.pptx"})

    assert list(refused.values()) == ["Not changed: no such cell"]


@pytest.mark.parametrize("key", ["to", "chat_id", "channel_id", "user_id"])
def test_a_message_to_someone_else_does_not_hide_a_failed_one(refused, key):
    run_outcome.note_tool_result("send_email", {"error": "refused"}, {key: "first"})
    run_outcome.note_tool_result("send_email", {"ok": True}, {key: "second"})

    assert list(refused.values()) == ["Not changed: refused"]


def test_reading_a_word_table_is_not_a_change(refused):
    run_outcome.note_tool_result("update_docx", {"error": "out of range"},
                                 {"file_path": "d.docx", "action": "introspect_table"})

    assert refused == {}


def _word(path, text="Hello"):
    doc = Document()
    doc.add_paragraph(text)
    doc.add_table(rows=1, cols=1)
    doc.save(path)
    return str(path)


def test_a_word_batch_with_a_failed_operation_is_an_error(tmp_path):
    result = docx_tools._tool_update_docx(_word(tmp_path / "d.docx"), "batch", operations=[
        {"action": "find_replace", "find_text": "Hello", "replace_text": "Hi"},
        {"action": "insert_after", "find_text": "absent", "text": "Done"},
    ])

    assert "ok" not in result
    assert result["error"].startswith("Only 1 of 2 changes were made.")


def test_a_shared_word_file_is_read_and_saved_in_its_own_drive(onedrive):
    with docx_tools._onedrive_docx_context("ITEM") as (local, _name):
        with open(local, "ab") as edit:
            edit.write(b" ")

    assert onedrive.uploaded
    graph = [url for url in onedrive.urls if url.startswith("https://graph.microsoft.com")]
    assert graph and all("/drives/D/items/ITEM/" in url for url in graph)


def test_reading_a_word_table_saves_nothing_back(tmp_path, monkeypatch):
    path, opened = _word(tmp_path / "d.docx"), []

    @contextlib.contextmanager
    def download(item_id, readonly=False):
        opened.append(readonly)
        yield path, "d.docx"

    monkeypatch.setattr(docx_tools, "_onedrive_docx_context", download)

    result = docx_tools._tool_update_docx("onedrive://ITEM", "introspect_table")

    assert opened == [True]
    assert "error" not in result


def test_an_upload_check_that_cannot_run_says_so_in_the_log(monkeypatch, caplog):
    def broken():
        raise OSError("no property store")

    win32com, propsys = ModuleType("win32com"), ModuleType("win32com.propsys")
    propsys.propsys = None
    monkeypatch.setitem(sys.modules, "pythoncom", SimpleNamespace(CoInitialize=broken, CoUninitialize=broken))
    monkeypatch.setitem(sys.modules, "win32com", win32com)
    monkeypatch.setitem(sys.modules, "win32com.propsys", propsys)

    assert save_check._provider_state("C:/Users/x/note.txt") is None
    assert "no property store" in caplog.text


def _locked_word(monkeypatch, own_drive, open_result):
    """A Word file OneDrive refuses with 423 while Word is running."""
    import shared_changes
    import skills._office_com as office

    real, in_word = docx_tools._tool_update_docx, []

    @contextlib.contextmanager
    def download(item_id, readonly=False):
        raise docx_tools._OneDriveLocked("Status.docx")
        yield

    def update(file_path, action, **kwargs):
        in_word.append(file_path)
        return dict(open_result)

    monkeypatch.setattr(docx_tools, "_onedrive_docx_context", download)
    monkeypatch.setattr(docx_tools, "_tool_update_docx", update)
    monkeypatch.setattr(office, "get_word_app", lambda: (object(), None))
    monkeypatch.setattr(shared_changes, "in_own_drive", lambda item_id: own_drive, raising=False)
    return real, in_word


def test_a_partly_applied_batch_on_a_locked_file_does_not_say_nothing_changed(monkeypatch):
    partial = {"error": "Only 1 of 2 changes were made.", "results": [{"op": 1, "ok": True}, {"op": 2, "error": "x"}]}
    real, _ = _locked_word(monkeypatch, True, partial)

    result = real("onedrive://ITEM", "batch", operations=[{}, {}])

    assert result["error"].startswith("Only 1 of 2") and "_via" in result


def test_a_locked_shared_word_file_is_not_edited_in_whatever_window_has_its_name(monkeypatch):
    real, in_word = _locked_word(monkeypatch, False, {"ok": True})

    result = real("onedrive://ITEM", "append", text="x")

    assert in_word == [] and result["error"]


@pytest.mark.parametrize("batch", [True, False])
def test_a_word_table_cell_that_could_not_be_written_is_an_error(tmp_path, batch):
    path = _word(tmp_path / "d.docx")
    write = {"table_index": 0, "cells": [{"row": 9, "col": 0, "text": "x"}]}

    if batch:
        result = docx_tools._tool_update_docx(path, "batch", operations=[{"action": "table_update", **write}])
    else:
        result = docx_tools._tool_update_docx(path, "table_update", **write)

    assert "ok" not in result and "cell(9,0)" in result["error"]


def test_a_column_past_the_table_is_not_written_into_the_next_row(tmp_path):
    from docx import Document

    document = Document()
    table = document.add_table(rows=2, cols=2)
    table.cell(1, 0).text = "keep"
    path = tmp_path / "d.docx"
    document.save(path)

    result = docx_tools._tool_update_docx(str(path), "table_update", table_index=0,
                                          cells=[{"row": 0, "col": 2, "text": "x"}])

    assert "ok" not in result
    assert Document(path).tables[0].cell(1, 0).text == "keep"


def _three_columns(path, checkbox_above=False):
    from docx import Document
    from docx.oxml.ns import qn

    document = Document()
    table = document.add_table(rows=3, cols=3)
    for row, texts in enumerate((("Item", "Done", "Note"), ("Total", "", "500"), ("x", "y", "z"))):
        for col, text in enumerate(texts):
            table.cell(row, col).text = text
    if checkbox_above:  # a content control around a cell, as checkbox cells have, and a merged row below it
        table.cell(1, 0).merge(table.cell(1, 1))
        cell = table.rows[0].cells[1]._tc
        control = cell.makeelement(qn("w:sdt"), {})
        content = cell.makeelement(qn("w:sdtContent"), {})
        control.append(content)
        cell.addprevious(control)
        content.append(cell)
    else:  # a row that stops one column short
        row = table.rows[0]._tr
        row.remove(row.tc_lst[2])
        after = row.makeelement(qn("w:gridAfter"), {qn("w:val"): "1"})
        row.get_or_add_trPr().append(after)
    document.save(path)
    return str(path)


def _rows(path):
    from docx import Document
    from docx.oxml.ns import qn

    return [["".join(t.text or "" for t in cell.iter(qn("w:t"))) for cell in row.iter(qn("w:tc"))]
            for row in Document(path).tables[0]._tbl.tr_lst]


def test_a_column_a_short_row_does_not_reach_is_not_written_into_the_next_row(tmp_path):
    path = _three_columns(tmp_path / "d.docx")
    before = _rows(path)

    result = docx_tools._tool_update_docx(path, "table_update", table_index=0,
                                          cells=[{"row": 0, "col": 2, "text": "new"}])

    assert "ok" not in result
    assert _rows(path) == before


def test_a_grid_column_below_a_checkbox_cell_stays_in_its_own_row(tmp_path):
    path = _three_columns(tmp_path / "d.docx", checkbox_above=True)

    result = docx_tools._tool_update_docx(path, "table_update", table_index=0,
                                          cells=[{"row": 1, "col": 2, "text": "600"}])

    assert result.get("ok"), result
    assert _rows(path)[1][-1] == "600" and _rows(path)[2] == ["x", "y", "z"]


def test_a_batch_with_a_partly_written_table_does_not_say_nothing_was_made(tmp_path):
    path = _word(tmp_path / "d.docx")
    from docx import Document

    document = Document(path)
    document.add_table(rows=1, cols=1)
    document.save(path)

    result = docx_tools._tool_update_docx(path, "batch", operations=[
        {"action": "table_update", "cells": [{"row": 0, "col": 0, "text": "a"}, {"row": 9, "col": 0, "text": "x"}]}])

    assert "ok" not in result
    assert "was only partly made" in result["error"]


def test_a_refused_deck_edit_uploads_nothing(onedrive):
    result = ppt_tools._tool_write_table_cell("onedrive://ITEM", 1, 0, 0, 0, text="x")  # the slide has no table

    assert "ok" not in result
    assert onedrive.uploaded == []


def test_a_word_table_write_with_no_cell_written_uploads_nothing(onedrive, tmp_path, monkeypatch):
    from docx import Document

    document = Document()
    document.add_table(rows=1, cols=1)
    document.save(tmp_path / "cloud.docx")
    raw = open(tmp_path / "cloud.docx", "rb").read()
    monkeypatch.setattr(httpx.Client, "get",
                        lambda self, url, **k: httpx.Response(200, content=raw, request=httpx.Request("GET", url)))

    result = docx_tools._tool_update_docx("onedrive://ITEM", "table_update", table_index=0,
                                          cells=[{"row": 9, "col": 0, "text": "x"}])

    assert "ok" not in result
    assert onedrive.uploaded == []


def test_a_partly_made_change_is_not_noted_as_unchanged():
    import run_outcome

    refused = {}
    run_outcome.refused_in_run.set(refused)
    run_outcome.note_tool_result("update_docx", {"error": "cell(9,0): out of range", "updated": 1},
                                 {"file_path": "C:/a.docx", "action": "table_update"})

    assert next(iter(refused.values())).startswith("Partly changed:")
