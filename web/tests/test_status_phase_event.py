"""A status line says when its phase began, so the page can show how long it has been running."""

import json
import pathlib

import agent_loop

APP_JS = (pathlib.Path(__file__).parent.parent / "static" / "app.js").read_text(encoding="utf-8")


def _payload(chunk: str) -> dict:
    assert chunk.startswith("data: ") and chunk.endswith("\n\n")
    return json.loads(chunk[len("data: "):])


def test_a_status_event_carries_the_time_its_phase_began():
    event = _payload(agent_loop._sse_status("Searching Jira...", started_at=1000.5))
    assert event == {"status": "Searching Jira...", "started_at": 1000.5}


def test_a_status_event_defaults_to_now():
    event = _payload(agent_loop._sse_status("Searching Jira..."))
    assert isinstance(event["started_at"], float)


def test_a_heartbeat_is_marked_so_the_page_keeps_the_phase_clock():
    # The liveness heartbeat is not a new phase: it must be flagged so the page does not reset the
    # running step's timer (otherwise a silent long tool never reaches "Taking longer than usual").
    event = _payload(agent_loop._sse_status("Still working... (45s)"))
    assert event.get("heartbeat") is True
    # A real phase event is not a heartbeat.
    assert "heartbeat" not in _payload(agent_loop._sse_status("Searching Jira..."))
    assert "heartbeat" not in _payload(agent_loop._sse_status("Running code...", started_at=1000.0))


def test_a_phase_event_from_a_loop_keeps_its_start_time_in_the_chat_frame():
    event = _payload(agent_loop._tool_event_sse({"kind": "status", "status": "Searching Jira...", "started_at": 1000.5}))
    assert event == {"status": "Searching Jira...", "started_at": 1000.5}


def test_the_page_times_the_running_phase_without_more_events():
    assert "Taking longer than usual" in APP_JS
    assert "msg.started_at" in APP_JS
