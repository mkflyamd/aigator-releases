"""What the Remote control panel is told about each chat: every channel reports its own link, a channel is
connected only after a poll that worked, and a sign-in problem is told apart from an outage."""

import urllib.error

import pytest

from remote import slack_channel, status
from remote.master import Master
from remote.state import State
from tests.test_remote_chat_window import opened
from tests.test_remote_restart import Restartable

BOTH = {"teams_remote_control_enabled": True, "slack_remote_control_enabled": True}
TEAMS_SIGNED_OUT = "Not authenticated. Sign in via Settings → Apps → Microsoft 365 first."


@pytest.fixture
def r(tmp_path, monkeypatch):
    monkeypatch.setattr(status.relay_settings, "admin_allows_self_chat_autosend", lambda: True)
    monkeypatch.setattr(status.relay_settings, "user_allows_self_chat_autosend", lambda: True)
    return Restartable(tmp_path)


def snapshot(r):
    return status.compute(r.state, r.clock, BOTH)


def links(snap):
    return {c["name"]: c["link"] for c in snap["channels"]}


def slack_down(r, signed_out):
    r.state.set_channel_value("slack", "connection", {"since": r.clock(), "reason": "x", "signed_out": signed_out})


def slack_up(r):
    r.state.set_channel_value("slack", "connected", snapshot(r)["armed_at"])


async def test_a_channel_is_checking_until_a_poll_worked(r):
    await opened(r)
    assert links(snapshot(r)) == {"teams": "checking", "slack": "checking"}
    await r.runner.connection_recovered()
    assert links(snapshot(r)) == {"teams": "ok", "slack": "checking"}
    r.clock.now += status.RECENT_POLL_SECONDS + 1
    Master(r.state, r.clock).restart()
    assert links(snapshot(r))["teams"] == "checking"


async def test_a_chat_that_answered_just_before_turning_on_is_already_connected(r):
    Master(r.state, r.clock).disarm()
    await r.runner.connection_recovered()
    r.clock.now += status.RECENT_POLL_SECONDS - 1
    Master(r.state, r.clock).arm()
    assert links(snapshot(r)) == {"teams": "ok", "slack": "checking"}
    r.clock.now += 2
    assert links(snapshot(r))["teams"] == "checking"


async def test_a_failure_wins_over_a_recent_good_poll(r):
    await opened(r)
    await r.runner.connection_recovered()
    r.runner.connection_failed(TimeoutError("timed out"))
    assert links(snapshot(r))["teams"] == "unreachable"


async def test_a_restart_or_a_switch_off_forgets_that_the_channel_was_connected(r):
    await opened(r)
    await r.runner.connection_recovered()
    r.restart()
    await r.runner.restore()
    assert links(snapshot(r))["teams"] == "checking"
    await r.runner.connection_recovered()
    r.runner.sync_enabled(False)
    r.runner.sync_enabled(True)
    assert links(snapshot(r))["teams"] == "checking"


async def test_every_down_channel_is_reported_not_only_the_first(r):
    await opened(r)
    r.runner.connection_failed(RuntimeError(TEAMS_SIGNED_OUT))
    slack_down(r, signed_out=True)
    snap = snapshot(r)
    assert links(snap) == {"teams": "signed_out", "slack": "signed_out"}
    assert snap["state"] == "connection_failed"
    assert snap["reason"] == "Messages from chat are not reaching this computer."


@pytest.mark.parametrize(
    "error, link, reason",
    [
        (RuntimeError(TEAMS_SIGNED_OUT), "signed_out", "Teams is signed out. Slack still works."),
        (RuntimeError("Slack history failed: invalid_auth"), "signed_out", "Teams is signed out. Slack still works."),
        (RuntimeError("Slack could not open the self-DM: not_authed"), "signed_out", "Teams is signed out. Slack still works."),
        (RuntimeError("No refresh token in cache. Re-authenticate via Settings."), "signed_out", "Teams is signed out. Slack still works."),
        (
            urllib.error.HTTPError("https://login.microsoftonline.com/t/oauth2/v2.0/token", 400, "Bad Request", {}, None),
            "signed_out",
            "Teams is signed out. Slack still works.",
        ),
        (TimeoutError("timed out"), "unreachable", "Gator can't reach Teams. Slack still works."),
    ],
)
async def test_a_down_channel_says_why_in_our_words(r, error, link, reason):
    await opened(r)
    slack_up(r)
    r.runner.connection_failed(error)
    snap = snapshot(r)
    assert links(snap) == {"teams": link, "slack": "ok"}
    assert snap["reason"] == reason


async def test_the_other_channel_is_not_said_to_work_before_it_answered(r):
    await opened(r)
    r.runner.connection_failed(TimeoutError("timed out"))
    assert snapshot(r)["reason"] == "Gator can't reach Teams."


def test_slack_that_is_not_signed_in_says_so_and_not_that_it_has_no_user_id(tmp_path, monkeypatch):
    from skills.slack import mcp_client

    monkeypatch.setattr(mcp_client, "_load_token", lambda: {})
    monkeypatch.setattr(slack_channel, "_api", lambda *a, **k: {"ok": False, "error": "not_authed"})
    with pytest.raises(RuntimeError, match="not_authed"):
        slack_channel.SlackSelfDM(state=State(tmp_path / "s.json")).poll()
