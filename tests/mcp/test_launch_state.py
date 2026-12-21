"""One launch state per server, decided from facts — precedence, the four shapes, and the runtime finding that moves a
server to the host without a bandage for any one product."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "web"))

import pytest

from mcp import containment as ct
from mcp.containment import Containment, classify_failure, effective, launch_fields
from marketplace import mcp_service as svc
from marketplace.mcp_service import LaunchInputs, LaunchState, decide

ALL = sorted(svc.LAUNCH_PRECEDENCE)


def _inputs(**kw):
    base = dict(transport="stdio", approval_current=True)
    base.update(kw)
    return LaunchInputs(**base)


# ── The precedence: exactly one state, strongest refusal first ──────────────────────────────────────────

@pytest.mark.parametrize("inputs,expected", [
    # A policy block hides everything else, even a host reason and a live error.
    (_inputs(policy_blocked="blocked by administrator", host_reason="needs a port", error="boom"), "blocked"),
    # A server that must run on the host says so before any review/prepare talk applies to it.
    (_inputs(host_reason="it serves a port", approval_current=False, needs_prepare=True), "needs_host"),
    # ...unless its host consent is already stored, and then the sandbox review is irrelevant too.
    (_inputs(host_reason="it serves a port", host_approved=True, approval_current=False), "connected"),
    # A containable server needs its review before its packages are mentioned.
    (_inputs(approval_current=False, needs_prepare=True), "needs_review"),
    # Approved but not prepared.
    (_inputs(approval_current=True, needs_prepare=True), "needs_prepare"),
    # Running beats a stale error from an earlier attempt.
    (_inputs(connecting=True, error="old failure"), "connecting"),
    # Nothing wrong: connected.
    (_inputs(), "connected"),
    # A real failure shows only once nothing stronger applies.
    (_inputs(error="Could not list tools: timed out"), "failed"),
    # A server the user switched off is off, not a failure.
    (_inputs(enabled=False), "disabled"),
    # ...but a failure the server itself recorded outranks the switch: it was not the user who stopped it.
    (_inputs(enabled=False, error="Could not list tools: 401 Unauthorized"), "failed"),
])
def test_each_combination_has_one_state(inputs, expected):
    assert decide(inputs).state == expected


def test_every_state_has_a_place_in_the_precedence():
    reached = {
        decide(_inputs(policy_blocked="x")).state,
        decide(_inputs(host_reason="x")).state,
        decide(_inputs(approval_current=False)).state,
        decide(_inputs(needs_prepare=True)).state,
        decide(_inputs(connecting=True)).state,
        decide(_inputs()).state,
        decide(_inputs(error="x")).state,
        decide(_inputs(enabled=False)).state,
    }
    assert reached == set(svc.LAUNCH_PRECEDENCE)


def test_a_host_server_is_never_asked_to_store_a_sandbox_review():
    # Google Workspace: it serves a port, so it is host-only. Its row must offer the host step, not a review that
    # would be refused by `approve` anyway.
    state = decide(_inputs(host_reason="it runs a local server on a port", approval_current=False))
    assert state.state == "needs_host" and "port" in state.reason


def test_the_state_is_pure_same_facts_same_answer():
    first = decide(_inputs(approval_current=False))
    second = decide(_inputs(approval_current=False))
    assert first == second == LaunchState("needs_review", "This server needs your approval before it can start.")


# ── The four shapes, judged by what they are ────────────────────────────────────────────────────────────

SHAPES = {
    # browser-signin stdio python (a Snowflake-shaped server): containable
    "snowflake": {"transport": "stdio", "command": "uvx", "args": ["snowflake-mcp"], "env": {}},
    # npx package (an Adobe-shaped server): containable
    "adobe": {"transport": "stdio", "command": "npx", "args": ["-y", "@adobe/express-developer-mcp@1.0.0"]},
    # desktop/browser driver (open-computer-use-like): not containable, driver marker
    "driver": {"transport": "stdio", "command": "npx", "args": ["-y", "chrome-devtools-mcp@1.14.0"]},
    # uvx listener (Google-Workspace-shaped): not containable, listener
    "workspace": {"transport": "stdio", "preset": True, "command": "uvx",
                  "args": ["workspace-mcp", "--transport", "streamable-http"], "url": "http://127.0.0.1:8080/mcp"},
}


def _row_state(conn, **facts):
    """The state a stored row would show for this shape with the given stored facts, ignoring I/O."""
    verdict = effective(conn)
    return decide(LaunchInputs(
        transport="stdio",
        host_reason="" if verdict.contained else verdict.reason,
        host_approved=facts.get("host_approved", False),
        approval_current=facts.get("approval_current", True),
    )).state


def test_the_four_shapes_each_land_on_the_step_their_kind_needs():
    assert _row_state(SHAPES["snowflake"]) == "connected"
    assert _row_state(SHAPES["adobe"]) == "connected"
    assert _row_state(SHAPES["driver"]) == "needs_host"
    assert _row_state(SHAPES["workspace"]) == "needs_host"
    # A granted host consent moves the host-shaped servers to running, and only them.
    assert _row_state(SHAPES["driver"], host_approved=True) == "connected"
    assert _row_state(SHAPES["workspace"], host_approved=True) == "connected"


def test_a_containable_server_with_no_review_needs_the_review_not_the_host():
    assert _row_state(SHAPES["snowflake"], approval_current=False) == "needs_review"
    assert _row_state(SHAPES["adobe"], approval_current=False) == "needs_review"


# ── When a failed contained start means "try it on the host" ─────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "Access is denied.",
    "[WinError 5] Access is denied: 'C:\\\\Program Files\\\\Vendor'",
    "Error: spawn EPERM",
    "permission denied: /dev/input",
    "spawn blocked: the AI Gator sandbox cannot create piped stdio for child processes",
    "Could not open a browser automatically. Please copy and paste the URL above into your browser.",
    "'foo' is not recognized as an internal or external command",
    "The command 'uvx' for this MCP server wasn't found on PATH.",
    "The sandbox is unavailable: AppContainer cannot be created",
    "subprocess closed stdout (exit code 0xC0000142)",
    "STATUS_DLL_INIT_FAILED: a native module could not load",
    "The application was unable to start correctly (0xc0000142)",
])
def test_a_failure_the_sandbox_caused_points_to_the_host(text):
    assert classify_failure(text)


@pytest.mark.parametrize("text", [
    "",
    "ModuleNotFoundError: No module named 'mcp'",
    "Could not list tools: 401 Unauthorized",
    "The server exited during startup",
])
def test_a_failure_the_server_caused_writes_no_finding(text):
    assert classify_failure(text) == ""


# ── A runtime finding moves the server, and only while it still describes it ────────────────────────────

def _finding(conn, reason="Windows will not let the sandbox reach something this server needs."):
    return {**conn, "sandbox": {**conn.get("sandbox", {}), "runtime": {
        "host_reason": reason, "error": "Access is denied", "launch": launch_fields(conn), "at": "now",
    }}}


def test_a_runtime_finding_turns_a_containable_server_into_a_host_server():
    assert effective(SHAPES["adobe"]).contained
    assert not effective(_finding(SHAPES["adobe"])).contained
    assert _row_state(_finding(SHAPES["adobe"])) == "needs_host"


def test_a_finding_stops_applying_when_the_launch_changes():
    moved = _finding(SHAPES["adobe"])
    edited = {**moved, "args": ["-y", "@adobe/express-developer-mcp@2.0.0"]}
    assert effective(edited).contained  # the next start tries the sandbox again


def test_a_finding_ignores_environment_values_but_not_environment_names():
    moved = _finding(SHAPES["adobe"])
    value_changed = {**moved, "env": {"TOKEN": "aigator-fake-api-key"}}
    # The finding was taken before the env existed; adding a name is a different launch, so it is stale.
    assert effective(value_changed).contained
    same_names = {**moved, "env": {}}
    assert not effective(same_names).contained


def test_a_server_not_containable_by_kind_is_unchanged_by_a_finding():
    # A listener is already a host server; a finding cannot make it "more" host or clear the kind reason.
    assert not effective(_finding(SHAPES["workspace"])).contained
    assert "port" in effective(SHAPES["workspace"]).reason


def test_a_finding_on_a_script_server_is_seen_by_the_host_path_too(monkeypatch):
    # A script server's folder is resolved at start time; the host path must pass the same name or it judges the
    # finding stale and refuses the host start for the one server the sandbox provably cannot run.
    from mcp import consent

    conn = {"id": "s1", "transport": "stdio", "command": "python", "args": ["server.py"], "cwd": "/srv"}
    finding = {"host_reason": "Access is denied", "launch": launch_fields(conn, "/srv"), "at": "now"}
    moved = {**conn, "sandbox": {"runtime": finding}}
    monkeypatch.setattr(svc, "server_dir_name", lambda c: "/srv")
    monkeypatch.setattr(svc, "policy_error", lambda c: "")
    assert consent.needs_consent(moved)  # the host path offers the one step that can start it
    assert not consent.needs_consent(conn)


def test_a_failed_row_shows_the_cause_line_not_the_servers_stderr():
    """The stored error ends with the server's own output (banners, promotions, log lines). The row says the cause."""
    error = ("Could not list tools: snowflake-mcp: subprocess closed stdout\n"
             "Server stderr:\nsome banner with a promotional link\n INFO Starting MCP server")
    state = decide(LaunchInputs(transport="stdio", approval_current=True, error=error))
    assert state.state == "failed"
    assert state.reason == "Could not list tools: snowflake-mcp: subprocess closed stdout"
