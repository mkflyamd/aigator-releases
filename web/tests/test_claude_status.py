"""The Claude sign-in probe accepts a subscription login and nothing else:
an API key, a gateway or an unreadable answer must never count as signed in."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from llm.subscriptions.claude_status import parse_claude_status


def _status(**fields):
    return json.dumps({"loggedIn": True, "apiProvider": "firstParty", **fields})


def test_claude_ai_login_is_signed_in():
    status = parse_claude_status(_status(authMethod="claude.ai", email="someone@example.com", subscriptionType="max"))
    assert status.state == "signed_in"
    assert status.account == "someone@example.com"
    assert status.plan == "max"


def test_oauth_token_login_is_signed_in():
    assert parse_claude_status(_status(authMethod="oauth_token")).state == "signed_in"


def test_signed_out_answer():
    status = parse_claude_status(json.dumps({"loggedIn": False, "authMethod": "none"}))
    assert status.state == "signed_out"


def test_api_key_login_is_not_a_subscription():
    status = parse_claude_status(_status(authMethod="api_key", apiKeySource="ANTHROPIC_API_KEY"))
    assert status.state == "not_subscription"
    assert status.account is None


def test_a_third_party_provider_is_not_a_subscription():
    status = parse_claude_status(_status(authMethod="claude.ai", apiProvider="bedrock"))
    assert status.state == "not_subscription"


def test_logged_in_false_wins_over_a_subscription_method():
    status = parse_claude_status(json.dumps({"loggedIn": False, "authMethod": "claude.ai"}))
    assert status.state == "signed_out"


def test_unknown_method_is_not_signed_in():
    assert parse_claude_status(_status(authMethod="something-new")).state == "not_subscription"


def test_garbage_output_is_unreadable():
    assert parse_claude_status("not json").state == "unreadable"
    assert parse_claude_status("").state == "unreadable"
    assert parse_claude_status("[]").state == "unreadable"


def test_missing_fields_are_unreadable_not_signed_in():
    assert parse_claude_status("{}").state == "unreadable"
