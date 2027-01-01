"""A background run cannot change a Confluence page alone. The change is saved with what it would
add and remove, and happens only when the user approves it."""

import asyncio
import pathlib
import sys
from types import SimpleNamespace

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

import pytest
from fastapi import HTTPException

import app  # noqa: F401  (builds the tool registry)
import data_sources as ds
import run_outcome
import task_approvals as ta
import task_queue
from agent_loop import _make_tool_runner
from routes import tasks as task_routes
from skills.confluence import tools as confluence

SITE = "https://wiki.example.test/wiki"
BODY = "<h1>Status</h1><p>Build is green.</p><p>Owner: Priya</p>"
APPEND = {"page_id": "101", "content": "<p>Week 52: shipped.</p>", "mode": "append"}


class FakeWiki:
    def __init__(self):
        self.body, self.version, self.title, self.writes, self.down = BODY, 4, "Team status", [], False

    def api(self, method, path, body=None):
        if self.down:
            raise RuntimeError("Confluence is unavailable")
        if method == "GET":
            return {
                "id": "101", "title": self.title, "version": {"number": self.version},
                "body": {"storage": {"value": self.body}}, "space": {"name": "Engineering"},
                "_links": {"webui": "/spaces/ENG/pages/101"},
            }
        self.writes.append((method, path, body))
        if method == "PUT":
            self.body, self.version = body["body"]["storage"]["value"], body["version"]["number"]
        return {
            "id": "101", "title": body["title"], "version": {"number": self.version},
            "_links": {"webui": "/spaces/ENG/pages/101"},
        }


@pytest.fixture(autouse=True)
def wiki(tmp_path, monkeypatch):
    fake = FakeWiki()
    ds._reset()
    monkeypatch.setattr(ta, "DB_PATH", tmp_path / "tasks.db")
    monkeypatch.setattr(task_queue, "DB_PATH", tmp_path / "tasks.db")
    monkeypatch.setattr(confluence, "confluence_api", fake.api)
    monkeypatch.setattr(confluence, "configured_sites", lambda: [SITE])
    monkeypatch.setattr(confluence, "confluence_browse_url", lambda: SITE)
    asyncio.run(task_queue.init_db())
    ta.current_task_id.set("task-1")
    yield fake
    ds._reset()
    ta.current_task_id.set(None)


def _run(tool, inputs):
    async def execute_tool(name, args):
        raise AssertionError("nothing runs in an unattended run")

    run, _, _ = _make_tool_runner(execute_tool, frozenset(), {}, lambda n, r: None, "safe", context_id=None)
    return run(SimpleNamespace(id="c1", name=tool, inputs=inputs), asyncio.Queue())


async def _only_saved():
    saved = await ta.list_for_task("task-1")
    assert len(saved) == 1
    return saved[0]


def _changes(row, op):
    return [c["text"] for c in row["details"]["changes"] if c["op"] == op]


async def test_an_added_entry_is_saved_with_what_it_adds_and_nothing_is_written(wiki):
    res = await _run("patch_confluence_page", APPEND)

    assert res["error"] == "saved_for_approval" and "page change" in res["hint"]
    assert wiki.writes == []
    row = await _only_saved()
    details = row["details"]
    assert (details["kind"], details["page_title"]) == ("page", "Team status")
    assert details["page_url"] == SITE + "/spaces/ENG/pages/101"
    assert _changes(row, "add") == ["Week 52: shipped."]
    assert _changes(row, "remove") == []
    assert _changes(row, "context") == ["Owner: Priya"]
    assert details["source"] == APPEND["content"]


async def test_a_rewrite_shows_what_it_removes_and_adds(wiki):
    body = "<h1>Status</h1><p>Build is red.</p><p>Owner: Priya</p>"

    res = await _run("update_confluence_page", {"page_id": "101", "body": body, "title": "Team status v2"})

    assert res["error"] == "saved_for_approval" and wiki.writes == []
    row = await _only_saved()
    assert _changes(row, "remove") == ["Build is green."]
    assert _changes(row, "add") == ["Build is red."]
    assert row["details"]["new_title"] == "Team status v2"


async def test_a_new_link_is_listed_because_its_address_is_not_in_the_text(wiki):
    content = '<p><a href="https://other.example.test/x?d=1">details</a></p>'

    await _run("patch_confluence_page", {**APPEND, "content": content})

    assert (await _only_saved())["details"]["links"] == ["https://other.example.test/x?d=1"]


async def test_a_rewrite_shows_the_images_and_macros_it_deletes(wiki):
    wiki.body = (
        BODY + '<p><ac:image ac:width="300"><ri:attachment ri:filename="chart.png" /></ac:image></p>'
        '<p><ac:structured-macro ac:name="toc" ac:schema-version="1" /></p>'
        '<p><ac:link><ri:user ri:account-id="abc123" /></ac:link></p>'
    )

    await _run("update_confluence_page", {"page_id": "101", "body": BODY, "title": "Team status"})

    assert _changes(await _only_saved(), "remove") == [
        "[image] [attachment chart.png]", "[toc macro]", "[user abc123]",
    ]


async def test_a_new_page_is_saved_and_created_only_on_approval(wiki):
    inputs = {"space_key": "ENG", "title": "Release notes", "body": "<p>First.</p>"}

    res = await _run("create_confluence_page", inputs)

    assert res["error"] == "saved_for_approval" and wiki.writes == []
    row = await _only_saved()
    assert (row["details"]["page_title"], row["details"]["space"]) == ("Release notes", "ENG")

    out = await task_routes.approve_saved_action(row["approval_id"])

    assert out["status"] == "approved"
    assert [w[0] for w in wiki.writes] == ["POST"]
    assert out["result"]["dest_url"] == SITE + "/spaces/ENG/pages/101"


async def test_approving_makes_the_change_once(wiki):
    await _run("patch_confluence_page", APPEND)
    approval_id = (await _only_saved())["approval_id"]

    out = await task_routes.approve_saved_action(approval_id)

    assert out["status"] == "approved"
    assert wiki.body == BODY + APPEND["content"]
    assert out["result"]["dest_url"] == SITE + "/spaces/ENG/pages/101"
    with pytest.raises(HTTPException):
        await task_routes.approve_saved_action(approval_id)
    assert len(wiki.writes) == 1


async def test_a_rewrite_is_refused_when_the_page_changed_since(wiki):
    await _run("update_confluence_page", {"page_id": "101", "body": "<p>New.</p>"})
    approval_id = (await _only_saved())["approval_id"]
    wiki.body, wiki.version = BODY + "<p>Someone else wrote this.</p>", 5

    out = await task_routes.approve_saved_action(approval_id)

    assert out["status"] == "failed" and "changed since" in out["result"]["message"]
    assert wiki.writes == []


async def test_an_added_entry_still_applies_after_the_page_changed_elsewhere(wiki):
    await _run("patch_confluence_page", APPEND)
    approval_id = (await _only_saved())["approval_id"]
    wiki.body, wiki.version = BODY + "<p>Someone else wrote this.</p>", 5

    out = await task_routes.approve_saved_action(approval_id)

    assert out["status"] == "approved"
    assert wiki.body.endswith("<p>Someone else wrote this.</p>" + APPEND["content"])


async def test_a_replacement_is_refused_when_the_text_it_replaces_was_edited(wiki):
    inputs = {"page_id": "101", "mode": "replace", "find": "<p>Build is green.</p>", "content": "<p>Build is red.</p>"}
    await _run("patch_confluence_page", inputs)
    approval_id = (await _only_saved())["approval_id"]
    wiki.body, wiki.version = BODY.replace("green", "amber"), 5

    out = await task_routes.approve_saved_action(approval_id)

    assert out["status"] == "failed" and "changed since" in out["result"]["message"]
    assert wiki.writes == []


async def test_the_approval_stays_open_when_the_page_cannot_be_read(wiki):
    await _run("patch_confluence_page", APPEND)
    approval_id = (await _only_saved())["approval_id"]
    wiki.down = True

    with pytest.raises(HTTPException) as refused:
        await task_routes.approve_saved_action(approval_id)

    assert refused.value.status_code == 503 and "page" in refused.value.detail
    assert (await _only_saved())["status"] == "pending"


async def test_a_write_the_server_rejects_is_not_reported_as_done(wiki, monkeypatch):
    await _run("patch_confluence_page", APPEND)
    approval_id = (await _only_saved())["approval_id"]

    def rejecting(method, path, body=None):
        if method == "PUT":
            raise RuntimeError("You do not have permission to edit this page")
        return wiki.api(method, path, body)

    monkeypatch.setattr(confluence, "confluence_api", rejecting)

    out = await task_routes.approve_saved_action(approval_id)

    assert out["status"] == "failed" and "permission" in out["result"]["message"]


async def test_an_anchor_that_is_not_on_the_page_goes_back_to_the_model_unsaved(wiki):
    inputs = {"page_id": "101", "content": "<p>x</p>", "find": "<p>Nothing like this.</p>"}

    res = await _run("patch_confluence_page", inputs)

    assert "Could not find" in res["error"]
    assert await ta.list_for_task("task-1") == []


async def test_a_preview_writes_nothing_and_needs_no_approval(wiki):
    res = await _run("patch_confluence_page", {**APPEND, "dry_run": True})

    assert res["would_change"] and wiki.writes == []
    assert await ta.list_for_task("task-1") == []


async def test_a_new_title_the_card_cannot_show_as_it_is_is_not_saved(wiki):
    res = await _run("update_confluence_page", {"page_id": "101", "body": "<p>x</p>", "title": "a‮b"})

    assert res["error"] == "irreversible_not_allowed_unattended"
    assert await ta.list_for_task("task-1") == []


async def test_a_run_with_no_task_keeps_the_plain_refusal(wiki):
    ta.current_task_id.set(None)

    res = await _run("patch_confluence_page", APPEND)

    assert res["error"] == "irreversible_not_allowed_unattended" and wiki.writes == []


@pytest.mark.parametrize("row,reason", [
    ({"expired": True}, "PAGE_EXPIRED"),
    ({"status": "failed", "result": {}}, "PAGE_FAILED"),
    ({"status": "failed", "result": {"unconfirmed": True}}, "PAGE_UNCONFIRMED"),
])
def test_the_run_names_a_page_change_and_not_a_copy(row, reason):
    saved = {"expired": False, "status": "pending", "details": {"kind": "page"}, **row}

    assert task_queue._outcome_once_decided([saved], [], None) == ("failed", getattr(run_outcome, reason))
