"""A background run cannot change what other people see. Uploading to a shared folder, writing a team
notebook or editing a shared deck is saved with what it would do, and happens only when approved."""

import asyncio
import contextlib
import pathlib
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

import pytest

import app
import data_sources as ds
import run_outcome
import task_approvals as ta
import task_queue
from agent_loop import _make_tool_runner
from permissions import actions
from routes import tasks as task_routes
from skills._files import local_access
from skills._m365 import helpers as m365
from skills.onedrive import tools as onedrive

SITE = "contoso.sharepoint.test,00000000-0000-0000-0000-000000000000,11111111-1111-1111-1111-111111111111"
OWN_ITEM = "01OWNDECKAAAAAAAAAAAAAAAA"
TEAM_ITEM = "01TEAMDECKBBBBBBBBBBBBBBB"
PAGE_URL = "https://contoso.sharepoint.test/notes/page"


class FakeDrive:
    def __init__(self):
        self.uploads, self.content, self.missing = [], "v1", False

    def own_drive_id(self):
        return "mine"

    def owner_label(self, drive_id, folder_id):
        return "your OneDrive" if drive_id == "mine" else "the Sales team's files"

    def version(self, ref):
        if self.missing:
            return {"missing": True}
        return {"content": self.content, "name": "Status.pptx", "parent": "folder"}

    def upload(self, local_path, dest_folder, name=""):
        self.uploads.append((local_path, dest_folder, name))
        return {"item_id": "new", "drive_id": dest_folder["drive_id"], "name": name,
                "web_url": "https://contoso.sharepoint.test/report.xlsx", "size": 3}


class FakeGraph:
    def __init__(self):
        self.modified, self.html = "2026-12-01T00:00:00Z", '<body><p id="p1">Owner: Priya</p></body>'

    def get(self, path, params=None):
        if path == "/me/drive":
            return {"webUrl": "https://contoso-my.sharepoint.test/personal/me/Documents"}
        if path.startswith("/me/drive/items/"):
            if path.endswith(OWN_ITEM):
                return {"id": OWN_ITEM}
            raise RuntimeError("itemNotFound")
        if path.startswith("/drives/"):
            return {"webDavUrl": TEAM_URL if path.endswith(TEAM_ITEM) else ARCHIVE_URL}
        if "/pages/" in path:
            return {"title": "Team status", "lastModifiedDateTime": self.modified,
                    "links": {"oneNoteWebUrl": {"href": PAGE_URL}}}
        if path.startswith("/sites/"):
            return {"displayName": "Sales"}
        raise AssertionError(path)


def _serve_deck(tmp_path, monkeypatch):
    """The team deck: three slides, with a table on the second."""
    from pptx import Presentation
    from pptx.util import Inches
    from skills.ppt import tools as ppt

    deck = Presentation()
    slides = [deck.slides.add_slide(deck.slide_layouts[5]) for _ in range(3)]
    table = slides[1].shapes.add_table(2, 2, Inches(1), Inches(2), Inches(4), Inches(1)).table
    table.cell(1, 1).text = "Old cell"
    path = tmp_path / "team.pptx"
    deck.save(path)

    @contextlib.contextmanager
    def download(item_id, drive_id="", readonly=False):
        yield str(path), "Status.pptx"

    monkeypatch.setattr(ppt, "_onedrive_pptx_context", download)


@pytest.fixture(autouse=True)
def world(tmp_path, monkeypatch):
    fake = SimpleNamespace(drive=FakeDrive(), graph=FakeGraph(), calls=[])
    ds._reset()
    actions.forget_own_drive()
    monkeypatch.setattr(ta, "DB_PATH", tmp_path / "tasks.db")
    monkeypatch.setattr(task_queue, "DB_PATH", tmp_path / "tasks.db")
    monkeypatch.setattr(onedrive, "_od_provider", lambda: fake.drive)
    monkeypatch.setattr(m365, "get_skill_client", lambda *_: fake.graph)
    monkeypatch.setattr(onedrive, "_tool_get_onedrive_item",
                        lambda d, i: {"name": "Reports", "web_url": "https://contoso.sharepoint.test/Reports"})
    monkeypatch.setattr(onedrive, "_try_direct_lookup_with_download_url", lambda gc, item, drive="": {
        "id": item, "drive_id": "team", "name": "Status.pptx",
        "web_url": "https://contoso.sharepoint.test/Status.pptx", "meta": {"parentReference": {"id": "folder"}}})
    import shared_changes

    monkeypatch.setattr(shared_changes, "_page_html", lambda *_: fake.graph.html)

    async def execute_tool(name, inputs, **kwargs):
        fake.calls.append((name, inputs))
        return {"updated": True}

    _serve_deck(tmp_path, monkeypatch)
    monkeypatch.setattr(app, "execute_tool", execute_tool)
    asyncio.run(task_queue.init_db())
    ta.current_task_id.set("task-1")
    yield fake
    ds._reset()
    actions.forget_own_drive()
    ta.current_task_id.set(None)


@pytest.fixture
def report(tmp_path):
    path = tmp_path / "report.xlsx"
    path.write_bytes(b"abc")
    return path


def _run(world, tool, inputs):
    async def execute_tool(name, args):
        world.calls.append((name, args))
        return {"ok": True}

    run, _, _ = _make_tool_runner(execute_tool, frozenset(), {}, lambda n, r: None, "safe", context_id=None)
    return run(SimpleNamespace(id="c1", name=tool, inputs=inputs), asyncio.Queue())


async def _only_saved():
    saved = await ta.list_for_task("task-1")
    assert len(saved) == 1
    return saved[0]


def _changes(row, op):
    return [c["text"] for c in row["details"]["changes"] if c["op"] == op]


def _upload(path, drive="team"):
    return {"local_path": str(path), "dest_drive_id": drive, "dest_folder_id": "folder"}


async def test_an_upload_to_a_shared_folder_waits_for_approval(world, report):
    res = await _run(world, "file_upload", _upload(report))

    assert res["error"] == "saved_for_approval"
    assert world.calls == [] and world.drive.uploads == []
    details = (await _only_saved())["details"]
    assert (details["kind"], details["title"]) == ("change", "Upload report.xlsx")
    assert details["where"] == "to Reports in the Sales team's files"
    assert details["source"] == str(report.resolve())


async def test_an_upload_card_says_when_the_folders_owner_is_unknown(world, report, monkeypatch):
    monkeypatch.setattr(world.drive, "owner_label", lambda *_: "")

    await _run(world, "file_upload", _upload(report))

    where = (await _only_saved())["details"]["where"]
    assert where == "to Reports (Microsoft 365 did not say whose folder this is)"


async def test_a_file_gator_made_goes_to_the_users_own_onedrive_unasked(world, report, monkeypatch):
    monkeypatch.setattr(local_access, "OUTPUTS_DIR", report.parent)

    await _run(world, "file_upload", _upload(report, "mine"))

    assert [c[0] for c in world.calls] == ["file_upload"]
    assert await ta.list_for_task("task-1") == []


async def test_sending_the_users_file_to_their_own_onedrive_waits_for_one_click(world, report):
    res = await _run(world, "file_upload", _upload(report, "mine"))

    assert res["error"] == "saved_for_approval" and world.calls == []
    row = await _only_saved()
    assert row["details"]["private"] is True
    assert row["details"]["where"] == "to Reports in your OneDrive"

    out = await task_routes.approve_saved_action(row["approval_id"])

    assert out["status"] == "approved" and len(world.drive.uploads) == 1


async def test_an_approval_nobody_can_give_is_not_announced_as_a_card(world):
    async def execute_tool(name, args):
        return {"approval_required": True, "request_id": "r1", "message": "an approval card is now shown",
                "_sandbox_approval": {"request_id": "r1"}}

    events = asyncio.Queue()
    run, _, _ = _make_tool_runner(execute_tool, frozenset(), {}, lambda n, r: None, "safe", context_id=None)
    res = await run(SimpleNamespace(id="c1", name="read_file", inputs={"path": "x"}), events)

    assert res["approval_required"] is True  # the run still ends as needing the user
    assert "no approval card" in res["message"] and "_sandbox_approval" not in res
    assert all(events.get_nowait()["kind"] != "sandbox_approval" for _ in range(events.qsize()))


async def test_approving_an_upload_uploads_the_file_that_was_shown(world, report):
    await _run(world, "file_upload", _upload(report))

    out = await task_routes.approve_saved_action((await _only_saved())["approval_id"])

    assert out["status"] == "approved"
    assert out["result"]["dest_url"] == "https://contoso.sharepoint.test/report.xlsx"
    assert world.drive.uploads == [(str(report.resolve()), {"drive_id": "team", "folder_id": "folder"}, "report.xlsx")]


async def test_a_file_rewritten_since_it_was_saved_is_not_uploaded(world, report):
    await _run(world, "file_upload", _upload(report))
    report.write_bytes(b"different")

    out = await task_routes.approve_saved_action((await _only_saved())["approval_id"])

    assert out["status"] == "failed" and "changed since" in out["result"]["message"]
    assert world.drive.uploads == []


async def test_a_missing_file_is_reported_and_nothing_is_saved(world, tmp_path):
    res = await _run(world, "file_upload", _upload(tmp_path / "gone.xlsx"))

    assert "not found" in res["error"].lower()
    assert await ta.list_for_task("task-1") == []


async def test_a_team_notebook_change_waits_for_approval(world):
    inputs = {"page_id": "p", "content": "Week 52: shipped.", "site_id": SITE}

    res = await _run(world, "update_onenote_page", inputs)

    assert res["error"] == "saved_for_approval" and world.calls == []
    row = await _only_saved()
    assert row["details"]["title"] == "Update Team status"
    assert row["details"]["where"] == "in the Sales site's notebook"
    assert _changes(row, "add") == ["Week 52: shipped."]


async def test_a_change_in_the_users_own_notebook_runs(world):
    await _run(world, "update_onenote_page", {"page_id": "p", "content": "note"})
    await _run(world, "create_onenote_page", {"section_id": "s", "title": "t", "body": "b"})

    assert [c[0] for c in world.calls] == ["update_onenote_page", "create_onenote_page"]


async def test_an_added_note_still_applies_after_the_page_changed(world):
    inputs = {"page_id": "p", "content": "x", "site_id": SITE}
    await _run(world, "update_onenote_page", inputs)
    world.graph.modified = "2026-12-02T00:00:00Z"

    out = await task_routes.approve_saved_action((await _only_saved())["approval_id"])

    assert out["status"] == "approved" and world.calls == [("update_onenote_page", inputs)]


async def test_a_replacement_shows_the_old_text_and_is_refused_after_a_change(world):
    await _run(world, "update_onenote_page",
               {"page_id": "p", "content": "Owner: Sam", "site_id": SITE, "action": "replace", "target": "p1"})
    row = await _only_saved()
    assert (_changes(row, "remove"), _changes(row, "add")) == (["Owner: Priya"], ["Owner: Sam"])
    world.graph.modified = "2026-12-02T00:00:00Z"

    out = await task_routes.approve_saved_action(row["approval_id"])

    assert out["status"] == "failed" and "changed since" in out["result"]["message"]
    assert world.calls == []


async def test_a_new_team_page_is_created_only_on_approval(world):
    inputs = {"section_id": "s", "title": "Release notes", "body": "First.", "site_id": SITE}
    await _run(world, "create_onenote_page", inputs)
    assert world.calls == []

    row = await _only_saved()
    assert _changes(row, "add") == ["Release notes", "First."]
    await task_routes.approve_saved_action(row["approval_id"])

    assert world.calls == [("create_onenote_page", inputs)]


def _deck(ref):
    return {"file_path": ref, "update_type": "replace", "slide_number": 3,
            "find_text": "Count 1", "new_text": "Count 2"}


async def test_editing_a_shared_deck_waits_for_approval(world):
    res = await _run(world, "update_pptx", _deck("onedrive://" + TEAM_ITEM))

    assert res["error"] == "saved_for_approval" and world.calls == []
    row = await _only_saved()
    assert row["details"]["title"] == "Update Status.pptx"
    assert row["details"]["where"] == "in the Sales team's files"
    assert _changes(row, "context") == ["Slide 3"]
    assert (_changes(row, "remove"), _changes(row, "add")) == (["Count 1"], ["Count 2"])


@pytest.mark.parametrize("ref", ["onedrive://" + OWN_ITEM, OWN_ITEM, "C:/Users/x/Deck.pptx", "open"])
async def test_editing_ones_own_deck_runs(world, monkeypatch, ref):
    _open_as(monkeypatch, "")
    await _run(world, "update_pptx", _deck(ref))

    assert [c[0] for c in world.calls] == ["update_pptx"]


async def test_a_deck_that_changed_since_it_was_saved_is_left_alone(world):
    await _run(world, "update_pptx", _deck(TEAM_ITEM))
    world.drive.content = "v2"

    out = await task_routes.approve_saved_action((await _only_saved())["approval_id"])

    assert out["status"] == "failed" and "changed since" in out["result"]["message"]
    assert world.calls == []


async def test_moving_a_file_inside_a_team_folder_is_saved_as_a_copy(world):
    res = await _run(world, "file_transfer", {
        "source_drive_id": "team", "source_item_id": "a", "dest_drive_id": "team", "dest_folder_id": "folder"})

    assert res["error"] == "saved_for_approval" and world.calls == []
    assert (await _only_saved())["tool"] == "file_transfer"


async def test_a_change_that_cannot_be_described_is_refused(world, monkeypatch):
    world.drive.missing = True

    res = await _run(world, "update_pptx", _deck(TEAM_ITEM))

    assert res["error"] == "irreversible_not_allowed_unattended" and world.calls == []


def test_a_result_that_asks_for_approval_is_not_a_success():
    assert ta.outcome_of({"approval_required": True, "message": "Allow?"})["outcome"] == "failed"


def test_an_expired_or_failed_change_is_not_called_a_copy():
    change = {"details": {"kind": "change"}, "expired": True, "status": "pending", "result": None}
    broken = {"details": {"kind": "change"}, "expired": False, "status": "failed", "result": {}}

    assert task_queue._outcome_once_decided([change], [], None) == ("failed", run_outcome.CHANGE_EXPIRED)
    assert task_queue._outcome_once_decided([broken], [], None) == ("failed", run_outcome.CHANGE_FAILED)


_DECK_EDITS = {
    "pptx_write_table_cell": {"slide_locator": 2, "table_locator": 0, "row": 1, "col": 1, "text": "98%"},
    "pptx_add_table_row": {"slide_locator": 2, "table_locator": 0},
    "pptx_replace_picture": {"slide_locator": 2, "picture_locator": 0, "new_image_path": "C:/Users/x/chart.png"},
    "pptx_add_autoshape": {"slide_locator": 2, "shape_type": "rect", "left": 1, "top": 1, "width": 2, "height": 1},
    "pptx_set_shape": {"slide_locator": 2, "shape_locator": 0, "left": 3},
    "pptx_add_hyperlink": {"slide_locator": 2, "shape_locator": 0, "run_match": "Q4", "url": "https://contoso.test"},
    "pptx_apply_theme": {"bg_hex": "FFFFFF"},
    "update_docx": {"action": "find_replace", "find_text": "Count 1", "replace_text": "Count 2"},
}


def _edit(tool, image):
    inputs = dict(_DECK_EDITS[tool])
    if "new_image_path" in inputs:
        inputs["new_image_path"] = str(image)
    return inputs


@pytest.mark.parametrize("tool", sorted(_DECK_EDITS))
async def test_every_tool_that_writes_a_shared_file_waits_for_approval(world, report, tool):
    res = await _run(world, tool, {"file_path": "onedrive://" + TEAM_ITEM, **_edit(tool, report)})

    assert res["error"] == "saved_for_approval" and world.calls == []
    row = await _only_saved()
    assert row["details"]["changes"]
    assert (await task_routes.approve_saved_action(row["approval_id"]))["status"] != "failed"
    assert [c[0] for c in world.calls] == [tool]


@pytest.mark.parametrize("tool", sorted(_DECK_EDITS))
async def test_every_tool_that_writes_ones_own_file_runs(world, report, tool):
    await _run(world, tool, {"file_path": "onedrive://" + OWN_ITEM, **_edit(tool, report)})

    assert [c[0] for c in world.calls] == [tool]


TEAM_URL = "https://contoso.sharepoint.test/sites/Sales/Shared%20Documents/Status.pptx"
OWN_URL = "https://contoso-my.sharepoint.test/personal/me/Documents/Status.pptx"


def _open_as(monkeypatch, address):
    import shared_changes

    monkeypatch.setattr(shared_changes, "_open_file_address", lambda tool, ref: address, raising=False)


@pytest.mark.parametrize("tool", ["update_pptx", "update_docx", "update_excel", "pptx_set_shape"])
async def test_a_shared_file_open_in_office_is_not_changed_unasked(world, monkeypatch, tool):
    _open_as(monkeypatch, TEAM_URL)

    res = await _run(world, tool, {"file_path": "open"})

    assert res.get("error") and world.calls == []


@pytest.mark.parametrize("address", [OWN_URL, "C:/Users/x/Status.pptx", ""])
async def test_ones_own_file_open_in_office_is_changed(world, monkeypatch, address):
    _open_as(monkeypatch, address)

    await _run(world, "update_pptx", _deck("open"))

    assert [c[0] for c in world.calls] == ["update_pptx"]


@pytest.mark.parametrize("update_type, shape_index", [("title", 0), ("body", 0), ("shape", 1)])
async def test_the_card_shows_the_text_a_rewrite_removes(world, monkeypatch, tmp_path, update_type, shape_index):
    from pptx import Presentation
    from skills.ppt import tools as ppt

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "Old words" if update_type == "title" else "Status"
    slide.placeholders[1].text = "Old words"
    path = tmp_path / "deck.pptx"
    deck.save(path)

    @contextlib.contextmanager
    def download(item_id, drive_id="", readonly=False):
        assert readonly
        yield str(path), "Status.pptx"

    monkeypatch.setattr(ppt, "_onedrive_pptx_context", download)

    await _run(world, "update_pptx", {"file_path": "onedrive://" + TEAM_ITEM, "update_type": update_type,
                                      "slide_number": 1, "shape_index": shape_index, "new_text": "New words",
                                      "find_text": "Old"})  # a rewrite ignores it and replaces everything

    row = await _only_saved()
    assert (_changes(row, "remove"), _changes(row, "add")) == (["Old words"], ["New words"])


def _writes_change_the_file(world, monkeypatch):
    running = []

    async def execute_tool(name, inputs, **kwargs):
        assert not running, "two writes of one file at once lose one of them"
        running.append(name)
        await asyncio.sleep(0.05)
        running.pop()
        world.calls.append((name, inputs))
        world.drive.content += "+"
        return {"ok": True}

    monkeypatch.setattr(app, "execute_tool", execute_tool)


async def _save_cells(world, *cols, task="task-1"):
    ta.current_task_id.set(task)
    for col in cols:
        await _run(world, "pptx_write_table_cell", {"file_path": "onedrive://" + TEAM_ITEM, "slide_locator": 2,
                                                    "table_locator": 0, "row": 1, "col": col, "text": "98%"})
    return await ta.list_for_task(task)


async def _approve(row):
    return (await task_routes.approve_saved_action(row["approval_id"]))["status"]


async def test_approving_one_edit_leaves_the_runs_other_edits_of_that_file_approvable(world, monkeypatch):
    _writes_change_the_file(world, monkeypatch)
    first, second = await _save_cells(world, 0, 1)

    assert [await _approve(first), await _approve(second)] == [ta.APPROVED, ta.APPROVED]


async def test_edits_of_one_file_approved_together_are_written_one_after_the_other(world, monkeypatch):
    _writes_change_the_file(world, monkeypatch)
    rows = await _save_cells(world, 0, 1)

    assert await asyncio.gather(*map(_approve, rows)) == [ta.APPROVED, ta.APPROVED]


async def test_someone_elses_change_between_two_approvals_is_still_refused(world, monkeypatch):
    _writes_change_the_file(world, monkeypatch)
    first, second = await _save_cells(world, 0, 1)
    await _approve(first)
    world.drive.content = "theirs"

    assert await _approve(second) == ta.FAILED


async def test_another_runs_saved_edit_of_the_file_is_still_refused(world, monkeypatch):
    _writes_change_the_file(world, monkeypatch)
    (mine,) = await _save_cells(world, 0)
    (older,) = await _save_cells(world, 1, task="task-2")
    await _approve(mine)

    assert await _approve(older) == ta.FAILED


async def test_the_card_shows_what_a_cell_write_overwrites(world):
    await _save_cells(world, 1)

    assert _changes(await _only_saved(), "remove") == ["Old cell"]


async def test_a_picture_changed_after_it_was_shown_is_not_inserted(world, report):
    await _run(world, "pptx_replace_picture",
               {"file_path": "onedrive://" + TEAM_ITEM, **_edit("pptx_replace_picture", report)})
    report.write_bytes(b"another picture")

    out = await task_routes.approve_saved_action((await _only_saved())["approval_id"])

    assert out["status"] == ta.FAILED and "picture" in out["result"]["message"]
    assert world.calls == []


@pytest.mark.parametrize("ref", ["onedrive://" + TEAM_ITEM, "open"])
async def test_reading_a_table_in_a_shared_word_file_needs_no_approval(world, monkeypatch, ref):
    _open_as(monkeypatch, TEAM_URL)

    await _run(world, "update_docx", {"file_path": ref, "action": "introspect_table"})

    assert [c[0] for c in world.calls] == ["update_docx"] and await ta.list_for_task("task-1") == []


async def test_following_the_shared_open_file_hint_leaves_only_the_saved_change(world, monkeypatch):
    _open_as(monkeypatch, TEAM_URL)
    refused = {}
    run_outcome.refused_in_run.set(refused)

    await _run(world, "update_pptx", _deck("open"))
    assert refused  # with no retry the run must still say the change was not made
    await _run(world, "update_pptx", _deck("onedrive://" + TEAM_ITEM))

    assert refused == {}


def _writes_really_happen(world, monkeypatch):
    """An approved edit writes the fake team deck, as the real tool would."""
    from skills.ppt import tools as ppt

    writers = {"pptx_write_table_cell": ppt._tool_write_table_cell,
               "pptx_add_table_row": ppt._tool_add_table_row, "update_pptx": ppt._tool_update_pptx}

    async def execute_tool(name, inputs, **kwargs):
        world.calls.append((name, inputs))
        result = writers[name](**inputs)
        world.drive.content += "+"
        return result

    monkeypatch.setattr(app, "execute_tool", execute_tool)


def _cell(**inputs):
    return {"file_path": "onedrive://" + TEAM_ITEM, "slide_locator": 2, "table_locator": 0, "row": 1, "col": 1,
            **inputs}


def _retitle(text):
    return {"file_path": "onedrive://" + TEAM_ITEM, "update_type": "title", "slide_number": 1, "new_text": text}


@pytest.mark.parametrize("tool, first, second", [
    ("pptx_write_table_cell", _cell(text="Hire A"), _cell(text="Hire B")),
    ("update_pptx", _retitle("Hire A"), _retitle("Hire B")),
])
async def test_a_second_rewrite_of_one_place_is_not_run_over_the_first(world, monkeypatch, tool, first, second):
    _writes_really_happen(world, monkeypatch)
    await _run(world, tool, first)
    await _run(world, tool, second)
    one, two = await ta.list_for_task("task-1")

    assert await _approve(one) == ta.APPROVED
    assert await _approve(two) == ta.FAILED
    assert len(world.calls) == 1


async def test_cells_of_a_row_an_earlier_edit_adds_are_saved_and_written(world, monkeypatch):
    _writes_really_happen(world, monkeypatch)
    await _run(world, "pptx_add_table_row", {"file_path": "onedrive://" + TEAM_ITEM, "slide_locator": 2,
                                             "table_locator": 0})
    res = await _run(world, "pptx_write_table_cell", _cell(row=2, text="98%"))

    assert res["error"] == "saved_for_approval"
    one, two = await ta.list_for_task("task-1")
    assert [await _approve(one), await _approve(two)] == [ta.APPROVED, ta.APPROVED]


async def test_a_colour_only_cell_write_removes_nothing(world):
    await _run(world, "pptx_write_table_cell", _cell(fill_hex="00B050"))

    assert _changes(await _only_saved(), "remove") == []


async def test_a_wrong_table_name_is_reported_as_itself_and_a_corrected_call_clears_it(world):
    refused = {}
    run_outcome.refused_in_run.set(refused)

    res = await _run(world, "pptx_write_table_cell", _cell(table_locator="nope", text="98%"))

    assert "no table" in res["error"] and refused
    await _run(world, "pptx_write_table_cell", _cell(text="98%"))
    assert refused == {}


async def test_saving_ones_own_deck_does_not_clear_a_skipped_shared_change(world, monkeypatch):
    _open_as(monkeypatch, TEAM_URL)
    refused = {}
    run_outcome.refused_in_run.set(refused)

    await _run(world, "update_pptx", _deck("open"))
    await _run(world, "update_pptx", _deck("onedrive://" + OWN_ITEM))

    assert refused


async def test_the_card_of_a_word_table_write_shows_what_it_overwrites(world, tmp_path, monkeypatch):
    from docx import Document
    from skills.docx import tools as word

    document = Document()
    document.add_table(rows=1, cols=2).cell(0, 1).text = "42%"
    path = tmp_path / "team.docx"
    document.save(path)

    @contextlib.contextmanager
    def download(item_id, readonly=False):
        yield str(path), "Status.docx"

    monkeypatch.setattr(word, "_onedrive_docx_context", download)

    await _run(world, "update_docx", {"file_path": "onedrive://" + TEAM_ITEM, "action": "table_update",
                                      "cells": [{"row": 0, "col": 1, "text": "98%"}]})

    assert _changes(await _only_saved(), "remove") == ["42%"]


async def test_saving_another_shared_deck_does_not_clear_the_skipped_open_one(world, monkeypatch):
    _open_as(monkeypatch, TEAM_URL.replace("Status.pptx", "Other%20deck.pptx"))
    refused = {}
    run_outcome.refused_in_run.set(refused)

    await _run(world, "update_pptx", _deck("open"))
    await _run(world, "update_pptx", _deck("onedrive://" + TEAM_ITEM))

    assert refused


async def test_a_column_the_table_does_not_have_is_told_to_the_run_not_saved(world):
    res = await _run(world, "pptx_write_table_cell", _cell(col=9, text="x"))

    assert "col 9" in res["error"]
    assert await ta.list_for_task("task-1") == []


async def test_a_partly_written_edit_still_moves_the_other_saved_ones_on(world, monkeypatch):
    async def execute_tool(name, inputs, **kwargs):
        world.calls.append((name, inputs))
        world.drive.content += "+"
        return {"error": "Only 1 of 2 changes were made.", "updated": 1}

    monkeypatch.setattr(app, "execute_tool", execute_tool)
    await _run(world, "pptx_add_table_row", {"file_path": "onedrive://" + TEAM_ITEM, "slide_locator": 2,
                                             "table_locator": 0})
    await _run(world, "pptx_write_table_cell", _cell(text="98%"))
    one, two = await ta.list_for_task("task-1")

    assert await _approve(one) == ta.FAILED
    await _approve(two)

    assert [name for name, _ in world.calls] == ["pptx_add_table_row", "pptx_write_table_cell"]


def test_the_text_of_the_cell_a_merged_row_write_lands_in_is_shown(tmp_path, monkeypatch):
    from docx import Document
    from skills.docx import tools as word

    document = Document()
    table = document.add_table(rows=1, cols=3)
    table.cell(0, 0).merge(table.cell(0, 1)).text = "Total"
    table.cell(0, 2).text = "500"
    path = tmp_path / "team.docx"
    document.save(path)

    @contextlib.contextmanager
    def download(item_id, readonly=False):
        yield str(path), "Status.docx"

    monkeypatch.setattr(word, "_onedrive_docx_context", download)

    assert word.text_a_table_write_removes(TEAM_ITEM, 0, [{"row": 0, "col": 2, "text": "0"}]) == ["500"]


async def test_a_colour_only_write_to_a_column_that_is_not_there_is_not_saved(world):
    res = await _run(world, "pptx_write_table_cell", _cell(col=9, fill_hex="00B050"))

    assert "col 9" in res["error"]
    assert await ta.list_for_task("task-1") == []


async def test_a_word_table_cell_that_is_not_there_is_told_to_the_run_not_saved(world, tmp_path, monkeypatch):
    from docx import Document
    from skills.docx import tools as word

    document = Document()
    document.add_table(rows=1, cols=2)
    path = tmp_path / "team.docx"
    document.save(path)

    @contextlib.contextmanager
    def download(item_id, readonly=False):
        yield str(path), "Status.docx"

    monkeypatch.setattr(word, "_onedrive_docx_context", download)

    res = await _run(world, "update_docx", {"file_path": "onedrive://" + TEAM_ITEM, "action": "table_update",
                                            "cells": [{"row": 9, "col": 0, "text": "x"}]})

    assert "row 9" in res["error"]
    assert await ta.list_for_task("task-1") == []


# Folders OneDrive keeps in sync: writing a local file there changes what other people see.

OWN_LIBRARY = "https://contoso-my.sharepoint.test/personal/me/Documents/"
TEAM_LIBRARY = "https://contoso.sharepoint.test/sites/Sales/Shared%20Documents/"
ARCHIVE_URL = TEAM_LIBRARY + "Archive/Status.pptx"


@pytest.fixture
def synced(tmp_path, monkeypatch):
    """The user's OneDrive folder, with a team library synced inside it as OneDrive does."""
    import shared_changes

    own = tmp_path / "OneDrive"
    team = own / "Sales - Documents"
    team.mkdir(parents=True)
    monkeypatch.setattr(shared_changes, "_sync_mounts",
                        lambda: [(str(own), OWN_LIBRARY), (str(team), TEAM_LIBRARY)], raising=False)
    return SimpleNamespace(own=own, team=team)


def _file_tools_really_run(world, monkeypatch):
    from skills.file_ops import tools as files

    async def execute_tool(name, inputs, **kwargs):
        world.calls.append((name, inputs))
        return getattr(files, "_tool_" + name)(**inputs)

    monkeypatch.setattr(app, "execute_tool", execute_tool)


def _writes(path):
    return {
        "write_file": {"path": str(path), "content": "Owner: Sam\nDue: Friday\n"},
        "edit_file": {"path": str(path), "old_str": "Priya", "new_str": "Sam"},
        "append_file": {"path": str(path), "content": "Due: Friday"},
    }


def _notes(folder):
    path = folder / "notes.md"
    path.write_bytes(b"Owner: Priya\n")
    return path


@pytest.mark.parametrize("tool", ["write_file", "edit_file", "append_file"])
async def test_a_file_in_a_synced_team_folder_is_not_changed_unasked(world, synced, tool):
    notes = _notes(synced.team)

    res = await _run(world, tool, _writes(notes)[tool])

    assert res["error"] == "saved_for_approval" and world.calls == []
    assert notes.read_bytes() == b"Owner: Priya\n"
    assert (await _only_saved())["tool"] == tool


@pytest.mark.parametrize("where", ["OneDrive/notes.md", "OneDrive/Sales - Documents-old.md", "elsewhere/notes.md"])
async def test_ones_own_files_are_written_without_asking(world, synced, tmp_path, where):
    await _run(world, "write_file", {"path": str(tmp_path / where), "content": "hello"})

    assert [c[0] for c in world.calls] == ["write_file"] and await ta.list_for_task("task-1") == []


@pytest.mark.parametrize("tool, removed, added", [
    ("write_file", ["Owner: Priya"], ["Owner: Sam", "Due: Friday"]),
    ("edit_file", ["Owner: Priya"], ["Owner: Sam"]),
    ("append_file", [], ["Due: Friday"]),
])
async def test_the_card_shows_the_lines_the_change_removes_and_adds(world, synced, tool, removed, added):
    await _run(world, tool, _writes(_notes(synced.team))[tool])

    row = await _only_saved()
    assert (_changes(row, "remove"), _changes(row, "add")) == (removed, added)
    assert row["details"]["title"] == "Update notes.md"
    assert row["details"]["link_url"] == ""  # a link built from the synced path can point nowhere


@pytest.mark.parametrize("tool, left", [
    ("write_file", b"Owner: Sam\nDue: Friday\n"),
    ("edit_file", b"Owner: Sam\n"),
    ("append_file", b"Owner: Priya\nDue: Friday"),
])
async def test_approving_makes_the_change(world, synced, monkeypatch, tool, left):
    _file_tools_really_run(world, monkeypatch)
    notes = _notes(synced.team)
    await _run(world, tool, _writes(notes)[tool])

    assert await _approve(await _only_saved()) == ta.APPROVED
    assert notes.read_bytes().replace(b"\r\n", b"\n") == left


@pytest.mark.parametrize("existed", [True, False])
async def test_a_rewrite_never_replaces_text_its_card_did_not_show(world, synced, monkeypatch, existed):
    _file_tools_really_run(world, monkeypatch)
    notes = _notes(synced.team) if existed else synced.team / "notes.md"
    await _run(world, "write_file", _writes(notes)["write_file"])
    notes.write_bytes(b"A colleague's words\n")

    assert await _approve(await _only_saved()) == ta.FAILED
    assert notes.read_bytes() == b"A colleague's words\n" and world.calls == []


async def test_adding_to_the_end_keeps_what_others_added_meanwhile(world, synced, monkeypatch):
    _file_tools_really_run(world, monkeypatch)
    notes = _notes(synced.team)
    await _run(world, "append_file", _writes(notes)["append_file"])
    notes.write_bytes(b"Owner: Priya\nTheirs\n")

    assert await _approve(await _only_saved()) == ta.APPROVED
    assert notes.read_bytes() == b"Owner: Priya\nTheirs\nDue: Friday"


async def test_a_change_that_cannot_be_made_is_said_at_once_and_not_saved(world, synced):
    res = await _run(world, "edit_file",
                     {"path": str(_notes(synced.team)), "old_str": "nobody", "new_str": "x"})

    assert "old_str not found" in res["error"] and await ta.list_for_task("task-1") == []


@pytest.mark.parametrize("tool, inputs", [
    ("create_docx", {"file_path": "new.docx", "content": []}),
    ("create_excel", {"file_path": "new.xlsx", "sheets": []}),
    ("create_pptx", {"file_path": "new.pptx", "slides": []}),
    ("update_excel", {"file_path": "new.xlsx", "cell": "A1", "values": [["x"]]}),
])
async def test_office_files_in_a_synced_team_folder_wait_for_the_user(world, synced, tool, inputs):
    res = await _run(world, tool, {**inputs, "file_path": str(synced.team / inputs["file_path"])})

    assert res["error"] == "irreversible_not_allowed_unattended" and world.calls == []


async def test_a_deck_edited_by_its_synced_path_is_asked_for_by_its_reference(world, synced):
    res = await _run(world, "update_pptx", _deck(str(synced.team / "Status.pptx")))

    assert res.get("pass_reference") and world.calls == []


@pytest.mark.parametrize("own", [True, False])
async def test_an_open_file_reported_by_its_synced_path_is_judged_by_its_folder(world, synced, monkeypatch, own):
    _open_as(monkeypatch, str((synced.own if own else synced.team) / "Status.pptx"))

    await _run(world, "update_pptx", _deck("open"))

    assert bool(world.calls) is own


async def test_saving_a_same_named_file_elsewhere_keeps_the_warning_for_the_open_one(world, monkeypatch):
    _open_as(monkeypatch, TEAM_URL)
    refused = {}
    run_outcome.refused_in_run.set(refused)

    await _run(world, "update_pptx", _deck("open"))
    await _run(world, "update_pptx", _deck("onedrive://01ARCHIVEDECKCCCCCCCCCCCC"))

    assert len(refused) == 1


async def test_an_approved_write_that_onedrive_does_not_upload_is_not_called_saved(world, synced, monkeypatch):
    import save_check

    _file_tools_really_run(world, monkeypatch)
    await _run(world, "append_file", _writes(_notes(synced.team))["append_file"])
    monkeypatch.setattr(save_check, "WAIT_SECONDS", 0)
    monkeypatch.setattr(save_check, "_provider_state", lambda path: 4)

    out = await task_routes.approve_saved_action((await _only_saved())["approval_id"])

    assert out["status"] == ta.FAILED and "has not uploaded notes.md" in out["result"]["message"]
    assert out["result"]["unconfirmed"] is True


def _spellings(path):
    full = str(path)
    return {"long-path": "\\\\?\\" + full, "slashes": "//?/" + full.replace("\\", "/"),
            "own-share": "\\\\localhost\\" + full[0] + "$" + full[2:]}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows path spellings")
@pytest.mark.parametrize("spelling", ["long-path", "slashes", "own-share"])
@pytest.mark.parametrize("existed", [True, False])
async def test_another_spelling_of_a_team_path_does_not_get_past_the_approval(world, synced, spelling, existed):
    notes = _notes(synced.team) if existed else synced.team / "new" / "notes.md"
    path = _spellings(notes)[spelling]
    if spelling == "own-share" and not pathlib.Path(_spellings(synced.team)[spelling]).exists():
        pytest.skip("this machine has no administrative share")

    await _run(world, "write_file", {"path": path, "content": "x"})

    assert world.calls == []


async def test_a_large_rewrite_shows_every_line_it_removes(world, synced):
    notes = synced.team / "log.txt"
    notes.write_text("".join(f"entry {n}\n" for n in range(500)))

    await _run(world, "write_file", {"path": str(notes), "content": "new\n"})

    details = (await _only_saved())["details"]
    assert details["more_changes"] and all(f"entry {n}\n" in details["source"] + "\n" for n in range(500))


def _other_writers(folder):
    return {"download_onedrive_file": {"file_id": TEAM_ITEM, "local_path": str(folder / "Plan.xlsx")},
            "recalc_excel": {"file_path": str(folder / "Plan.xlsx")}}


@pytest.mark.parametrize("tool", ["download_onedrive_file", "recalc_excel"])
async def test_other_writers_do_not_change_a_team_file_unasked(world, synced, tool):
    res = await _run(world, tool, _other_writers(synced.team)[tool])

    assert res["error"] == "irreversible_not_allowed_unattended" and world.calls == []


@pytest.mark.parametrize("tool", ["download_onedrive_file", "recalc_excel"])
async def test_other_writers_change_ones_own_files_without_asking(world, synced, tool):
    await _run(world, tool, _other_writers(synced.own)[tool])

    assert [c[0] for c in world.calls] == [tool]


async def test_a_download_with_no_chosen_place_runs(world, synced):
    await _run(world, "download_onedrive_file", {"file_id": TEAM_ITEM})

    assert [c[0] for c in world.calls] == ["download_onedrive_file"]


async def test_a_team_folder_synced_on_a_mac_is_shared(world, tmp_path, monkeypatch):
    import shared_changes

    monkeypatch.setattr(shared_changes, "_sync_mounts", lambda: [])
    folder = tmp_path / "Library" / "CloudStorage" / "OneDrive-SharedLibraries-Contoso" / "Sales - Documents"
    folder.mkdir(parents=True)

    res = await _run(world, "write_file", {"path": str(_notes(folder)), "content": "x"})

    assert res["error"] == "saved_for_approval" and world.calls == []


@pytest.mark.parametrize("theirs, left, outcome", [
    (b"Owner: Priya (on leave)\n", b"Owner: Priya (on leave)\n", ta.FAILED),
    (b"Owner: Priya\nTheirs\n", b"Owner: Sam\nTheirs\n", ta.APPROVED),
])
async def test_an_edit_never_changes_a_line_its_card_did_not_show(world, synced, monkeypatch, theirs, left, outcome):
    _file_tools_really_run(world, monkeypatch)
    notes = _notes(synced.team)
    await _run(world, "edit_file", _writes(notes)["edit_file"])
    notes.write_bytes(theirs)

    assert await _approve(await _only_saved()) == outcome
    assert notes.read_bytes().replace(b"\r\n", b"\n") == left


async def test_adding_to_a_file_that_was_renamed_does_not_make_a_second_one(world, synced, monkeypatch):
    _file_tools_really_run(world, monkeypatch)
    notes = _notes(synced.team)
    await _run(world, "append_file", _writes(notes)["append_file"])
    notes.rename(synced.team / "notes-2026.md")

    assert await _approve(await _only_saved()) == ta.FAILED
    assert not notes.exists() and world.calls == []


async def test_an_argument_the_tool_does_not_take_still_gets_a_card(world, synced):
    res = await _run(world, "write_file", {**_writes(_notes(synced.team))["write_file"], "reason": "weekly"})

    assert res["error"] == "saved_for_approval"


async def test_the_removed_lines_are_readable_whatever_encoding_the_call_names(world, synced):
    notes = synced.team / "notes.md"
    notes.write_bytes("Owner: Zoë\n".encode("utf-8"))

    await _run(world, "write_file", {"path": str(notes), "content": "Owner: Sam\n", "encoding": "latin-1"})

    assert _changes(await _only_saved(), "remove") == ["Owner: Zoë"]


async def test_two_text_changes_of_one_file_approved_together_are_written_in_turn(world, synced, monkeypatch):
    running = []

    async def execute_tool(name, inputs, **kwargs):
        assert not running, "two writes of one file at once lose one of them"
        running.append(name)
        await asyncio.sleep(0.05)
        running.pop()
        return {"ok": True}

    monkeypatch.setattr(app, "execute_tool", execute_tool)
    notes = _notes(synced.team)
    for line in ("one", "two"):
        await _run(world, "append_file", {"path": str(notes), "content": line})

    outcomes = await asyncio.gather(*map(_approve, await ta.list_for_task("task-1")))

    assert outcomes == [ta.APPROVED, ta.APPROVED]


def test_the_synced_folders_are_read_from_the_onedrive_registry_keys(monkeypatch):
    import shared_changes

    keys = {"a": {"MountPoint": "C:/One","UrlNamespace": "https://one/"}, "broken": {}}

    class Key:
        def __init__(self, values):
            self.values = values

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def query(key, name):
        if name not in key.values:
            raise FileNotFoundError(name)
        return key.values[name], 1

    fake = SimpleNamespace(
        HKEY_CURRENT_USER=object(), QueryValueEx=query,
        OpenKey=lambda parent, name: Key(keys.get(name, {})),
        QueryInfoKey=lambda root: (len(keys), 0, 0), EnumKey=lambda root, i: list(keys)[i])
    monkeypatch.setitem(sys.modules, "winreg", fake)

    assert shared_changes._sync_mounts() == [("C:/One","https://one/")]


def test_one_file_named_with_and_without_url_escapes_is_one_file():
    import shared_changes

    assert shared_changes._address(TEAM_URL) == shared_changes._address(TEAM_URL.replace("%20", " "))


def test_a_personal_onedrive_address_is_ones_own(world):
    import shared_changes

    assert not shared_changes.needs_approval("update_pptx", {"file_path": "https://d.docs.live.net/abc/x.pptx"})


def test_an_address_that_cannot_be_read_back_is_left_empty(world, monkeypatch):
    import shared_changes

    def fail(*_, **__):
        raise RuntimeError("offline")

    monkeypatch.setattr(world.graph, "get", fail)

    assert shared_changes._item_address({"drive_id": "team", "id": TEAM_ITEM}) == ""


@pytest.mark.parametrize("name, data", [
    ("Report.docx", b"PK\x03\x04words"), ("Budget.xlsx", b"PK\x03\x04"), ("Brief.pdf", b"%PDF-1.7 text"),
    ("data.bin", b"ab\x00cd"),
])
async def test_a_file_whose_text_cannot_be_shown_is_not_offered_for_a_rewrite(world, synced, name, data):
    target = synced.team / name
    target.write_bytes(data)

    res = await _run(world, "write_file", {"path": str(target), "content": "Status: done"})

    assert "error" in res and await ta.list_for_task("task-1") == []
    assert target.read_bytes() == data and world.calls == []


async def test_a_utf16_text_file_still_gets_a_card(world, synced):
    notes = synced.team / "notes.txt"
    notes.write_bytes("Owner: Priya\n".encode("utf-16"))

    await _run(world, "write_file", {"path": str(notes), "content": "Owner: Sam\n", "encoding": "utf-16"})

    assert _changes(await _only_saved(), "remove") == ["Owner: Priya"]


async def test_a_one_line_edit_of_a_long_file_is_shown_as_one_line(world, synced):
    log = synced.team / "checklist.md"
    log.write_bytes(b"Owner: Priya\n" + b"- [ ] sign off\n" * 300)

    await _run(world, "edit_file", {"path": str(log), "old_str": "Priya", "new_str": "Sam"})

    row = await _only_saved()
    assert (_changes(row, "remove"), _changes(row, "add")) == (["Owner: Priya"], ["Owner: Sam"])


async def test_a_file_that_cannot_be_read_at_approval_keeps_the_request_open(world, synced, monkeypatch):
    import shared_changes
    from fastapi import HTTPException

    _file_tools_really_run(world, monkeypatch)
    await _run(world, "write_file", _writes(_notes(synced.team))["write_file"])

    def locked(path):
        raise PermissionError(path)

    monkeypatch.setattr(shared_changes, "_digest", locked)
    with pytest.raises(HTTPException) as refused:
        await _approve(await _only_saved())

    assert refused.value.status_code == 503
    assert (await _only_saved())["status"] == ta.PENDING and world.calls == []


async def _warned_for_a_synced_deck(world, synced, monkeypatch):
    """A run that named a team deck by its synced path. OneDrive records the library as ".../Documents/",
    without any folder the sync is limited to; Microsoft 365 says ".../Shared Documents/<folder>/"."""
    import shared_changes

    monkeypatch.setattr(shared_changes, "_sync_mounts", lambda: [
        (str(synced.own), OWN_LIBRARY), (str(synced.team), "https://contoso.sharepoint.test/sites/Sales/Documents/")])
    refused = {}
    run_outcome.refused_in_run.set(refused)
    deck = synced.team / "Status.pptx"
    deck.write_bytes(b"x")
    await _run(world, "update_pptx", _deck(str(deck)))
    assert refused
    return refused


def _saved_at(url):
    import shared_changes

    saved = {"error": "saved_for_approval", "address": shared_changes._address(url)}
    run_outcome.note_tool_result("update_pptx", saved, _deck("onedrive://x"))


@pytest.mark.parametrize("url", [TEAM_URL, TEAM_LIBRARY + "Plans/Status.pptx"])  # whole library, one folder of it
async def test_saving_a_deck_named_by_its_synced_path_clears_the_warning(world, synced, monkeypatch, url):
    refused = await _warned_for_a_synced_deck(world, synced, monkeypatch)

    _saved_at(url)

    assert refused == {}


@pytest.mark.parametrize("url", [
    TEAM_LIBRARY + "OldStatus.pptx",
    TEAM_URL.replace("/sites/Sales/", "/sites/Marketing/"),
])
async def test_saving_another_deck_keeps_the_synced_path_warning(world, synced, monkeypatch, url):
    refused = await _warned_for_a_synced_deck(world, synced, monkeypatch)

    _saved_at(url)

    assert refused


async def test_adding_to_a_long_journal_does_not_hold_the_app_up(world, synced):
    journal = synced.team / "journal.md"
    journal.write_bytes(b"".join(b"\n" if i % 3 == 0 else b"entry %d\n" % (i % 50) for i in range(40_000)))

    started = time.monotonic()
    await _run(world, "append_file", {"path": str(journal), "content": "Done today"})

    assert time.monotonic() - started < 10  # 39 s when every line is compared with every other
    assert _changes(await _only_saved(), "add") == ["Done today"]


async def test_rewriting_a_long_repetitive_file_shows_every_line_without_holding_the_app_up(world, synced):
    journal = synced.team / "journal.md"
    journal.write_bytes(b"".join(b"\n" if i % 3 == 0 else b"entry %d\n" % (i % 50) for i in range(40_000)))
    rewritten = "".join("\n" if i % 3 == 0 else f"note {i % 7}\n" for i in range(3_000))

    started = time.monotonic()
    await _run(world, "write_file", {"path": str(journal), "content": rewritten})

    assert time.monotonic() - started < 15  # minutes when the lines are matched one against another
    card = await _only_saved()
    removed = [f"entry {i % 50}" for i in range(40_000) if i % 3]
    assert _changes(card, "remove") == removed[:200]
    assert card["details"]["more_changes"] == len(removed) + 2_000 - 200  # nothing left uncounted
    assert card["details"]["source"].count("note ") == 2_000


async def test_changing_both_ends_of_a_big_page_shows_only_the_two_changes(world, synced):
    page = synced.team / "dashboard.html"
    lines = ["updated Monday", *(f"<td>{i}</td>" for i in range(3_000)), "sent Monday"]
    page.write_text("\n".join(lines), encoding="utf-8")
    new = "\n".join(["updated Friday", *lines[1:-1], "sent Friday"])

    await _run(world, "write_file", {"path": str(page), "content": new})

    card = await _only_saved()
    assert _changes(card, "remove") == ["updated Monday", "sent Monday"]
    assert _changes(card, "add") == ["updated Friday", "sent Friday"]


async def test_the_warning_for_a_file_named_by_path_does_not_say_it_is_open(world, synced):
    refused = {}
    run_outcome.refused_in_run.set(refused)

    await _run(world, "update_pptx", _deck(str(synced.team / "Status.pptx")))

    (message,) = refused.values()
    assert "open in Office" not in message and "shared" in message
