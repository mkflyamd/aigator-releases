import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

import pytest

import app  # noqa: F401  (builds the tool registry)
import data_sources
import secure_store
from permissions import actions, auto_approve, registry
from sandbox.policy import Policy

TAB = "tab-1"
DEFAULT_ALLOW = ["read", "private", "websites", "python", "shell", "failover"]
DEFAULT_ASK = ["shared", "access", "each_time", "notifying", "schedule"]
LOCKED = ["messages", "jira", "mcp_other", "browser", "host", "setup"]


@pytest.fixture(autouse=True)
def _fresh():
    data_sources._reset()
    auto_approve._reset()
    yield
    data_sources._reset()
    auto_approve._reset()


def _policy(monkeypatch, **kwargs):
    monkeypatch.setattr(auto_approve, "load_policy", lambda: Policy(**kwargs))


def test_the_list_and_its_defaults():
    assert [k.id for k in auto_approve.KINDS] == DEFAULT_ALLOW + DEFAULT_ASK + LOCKED
    assert [auto_approve.setting(k) for k in DEFAULT_ALLOW] == ["allow"] * len(DEFAULT_ALLOW)
    assert [auto_approve.setting(k) for k in DEFAULT_ASK + LOCKED] == ["ask"] * len(DEFAULT_ASK + LOCKED)
    assert [k.id for k in auto_approve.KINDS if k.locked] == LOCKED


def test_an_unknown_kind_asks():
    assert auto_approve.setting("something_new") == "ask"
    assert auto_approve.setting(None) == "ask"


def test_the_user_can_change_an_entry_and_it_is_kept():
    auto_approve.set_setting("shared", "allow")
    auto_approve.set_setting("read", "ask")
    assert auto_approve.setting("shared") == "allow"
    assert auto_approve.setting("read") == "ask"
    assert secure_store.exists("permissions/auto-approve")


@pytest.mark.parametrize("kind", LOCKED)
def test_a_locked_entry_cannot_be_allowed(kind):
    with pytest.raises(ValueError):
        auto_approve.set_setting(kind, "allow")
    secure_store.set_json("permissions/auto-approve", {"version": 1, "settings": {kind: "allow"}})
    assert auto_approve.setting(kind) == "ask"


@pytest.mark.parametrize("kind,value", [("nope", "allow"), ("read", "yes")])
def test_a_bad_change_is_refused(kind, value):
    with pytest.raises(ValueError):
        auto_approve.set_setting(kind, value)


def test_unreadable_settings_make_everything_ask(monkeypatch):
    def broken(name):
        raise OSError("vault")

    monkeypatch.setattr(secure_store, "get_json", broken)
    assert auto_approve.setting("read") == "ask"
    with pytest.raises(RuntimeError):
        auto_approve.set_setting("read", "allow")


def test_admin_without_saved_permissions_keeps_the_defaults(monkeypatch):
    auto_approve.set_setting("shared", "allow")
    auto_approve.set_setting("read", "ask")
    _policy(monkeypatch, persistent_permissions="deny")
    assert auto_approve.setting("shared") == "ask"
    assert auto_approve.setting("read") == "ask"
    with pytest.raises(ValueError):
        auto_approve.set_setting("shared", "allow")


def test_off_by_default_and_per_chat():
    assert not auto_approve.is_on(TAB)
    assert not auto_approve.covers(TAB, "read")
    auto_approve.turn_on(TAB)
    assert auto_approve.covers(TAB, "read")
    assert not auto_approve.covers(TAB, "shared")
    assert not auto_approve.covers("tab-2", "read")
    auto_approve.turn_off(TAB)
    assert not auto_approve.covers(TAB, "read")


@pytest.mark.parametrize("context_id", [None, ""])
def test_an_unattended_run_is_never_covered(context_id):
    with pytest.raises(ValueError):
        auto_approve.turn_on(context_id)
    assert not auto_approve.covers(context_id, "read")


def test_admin_can_turn_the_mode_off(monkeypatch):
    auto_approve.turn_on(TAB)
    _policy(monkeypatch, auto_approve="deny")
    assert not auto_approve.available()
    assert not auto_approve.is_on(TAB)
    assert not auto_approve.covers(TAB, "read")
    with pytest.raises(ValueError):
        auto_approve.turn_on("tab-2")


def test_closing_the_chat_ends_the_mode():
    auto_approve.turn_on(TAB)
    auto_approve.end_for_tab(TAB)
    assert not auto_approve.is_on(TAB)


def test_websites_ask_again_once_the_chat_read_private_data():
    auto_approve.turn_on(TAB)
    assert auto_approve.covers(TAB, "websites")
    auto_approve.note_private_read(TAB)
    assert not auto_approve.covers(TAB, "websites")
    assert auto_approve.covers(TAB, "read")
    auto_approve.turn_off(TAB)
    auto_approve.turn_on(TAB)
    assert not auto_approve.covers(TAB, "websites")


@pytest.mark.parametrize("kind", ["python", "shell"])
def test_runners_ask_while_the_sandbox_is_off(monkeypatch, kind):
    auto_approve.turn_on(TAB)
    monkeypatch.setattr(auto_approve, "_sandbox_on", lambda: True)
    assert auto_approve.covers(TAB, kind)
    monkeypatch.setattr(auto_approve, "_sandbox_on", lambda: False)
    assert not auto_approve.covers(TAB, kind)


# A new kind of approval must be added to the list: these fail when one is missing.

def test_every_permission_category_is_in_the_list():
    ids = [c.id for c in registry.known()] + ["mcp:x:read", "mcp:x:write_private", "web"]
    listed = {k.id for k in auto_approve.KINDS}
    assert [i for i in ids if auto_approve.kind_for_category(i) not in listed] == []


def test_every_setup_tool_is_listed():
    for tool in data_sources.PER_CALL_TOOLS:
        assert auto_approve.kind_for_source(data_sources.source_for_call(tool, {}), tool) == "setup", tool


def test_every_ask_every_time_tool_is_listed():
    assert set(auto_approve.EACH_CALL_KINDS) == set(actions._ASK_EVERY_TIME_TOOLS)
    listed = {k.id for k in auto_approve.KINDS}
    assert set(auto_approve.EACH_CALL_KINDS.values()) <= listed


@pytest.mark.parametrize("tool", ["add_calendar_attendees", "update_calendar_event", "delete_calendar_event",
                                  "respond_calendar_event", "create_ooo_event"])
def test_calendar_tools_that_notify_count_as_messages(tool):
    source = data_sources.source_for_call(tool, {"notify": "team@example.com"})
    assert auto_approve.kind_for_source(source, tool) == "messages"


@pytest.mark.parametrize("key,per_call,expected", [
    ("data:Jira:irreversible", True, None),
    ("mcp:x:irreversible", True, "mcp_other"),
    ("mcp:x:read", False, "read"),
    ("mcp:x:write_private", False, "private"),
    ("data:OneNote:write_public", False, "shared"),
])
def test_kind_of_a_source(key, per_call, expected):
    source = data_sources.Source(key=key, label="x", kind="data", per_call=per_call)
    assert auto_approve.kind_for_source(source, "some_new_tool") == expected


def test_kind_of_a_website():
    source = data_sources.source_for_call("fetch_webpage", {"url": "https://example.com/a"})
    assert auto_approve.kind_for_source(source, "fetch_webpage") == "websites"
