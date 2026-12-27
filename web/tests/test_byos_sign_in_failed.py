"""A sign-in that ends without an account says so, instead of claiming an earlier sign-in ended."""

from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "static"


def test_a_failed_sign_in_attempt_says_it_did_not_finish():
    script = (STATIC / "byos.js").read_text(encoding="utf-8")

    start = script.index("function signInRow(")
    row = script[start:script.index("function copilotSetupRow(", start)]
    last_branch = row[row.rindex("} else {"):]

    assert "SIGN_IN_FAILED_TEXT" in last_branch
    assert "SIGNED_OUT_TEXT" not in row
    assert "didn't finish" in script


def test_the_waiting_and_failed_cards_tell_an_admin_how_to_allow_the_app():
    script = (STATIC / "byos.js").read_text(encoding="utf-8")

    start = script.index("function signInRow(")
    row = script[start:script.index("function copilotSetupRow(", start)]
    waiting = row[row.index("'waiting'"):row.index("'adding'")]
    failed = row[row.rindex("} else {"):]

    assert "workspaceBlockedHelp(" in waiting
    assert "workspaceBlockedHelp(" in failed
    for step in ("3p_delegated_access_policy_denied", "global admin", "admin.openai.com",
                 "Tenant settings > External access", "Use ChatGPT plan", "request_id"):
        assert step in script
