"""What the last plan request on a ChatGPT account ended with: usage limits pause it, not-eligible stays marked."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

from llm.subscriptions import outcomes


@pytest.fixture(autouse=True)
def fresh_outcomes():
    outcomes.reset()
    yield
    outcomes.reset()


def test_a_usage_limit_pauses_the_plan(monkeypatch):
    monkeypatch.setattr(outcomes, "USAGE_PAUSE_SECONDS", 3600)

    outcomes.record("acct-1", "usage_limit")

    assert outcomes.current("acct-1") == "usage_limit"


def test_a_usage_limit_pause_ends_after_its_window(monkeypatch):
    monkeypatch.setattr(outcomes, "USAGE_PAUSE_SECONDS", 0)
    outcomes.record("acct-1", "usage_limit")

    assert outcomes.current("acct-1") is None


def test_not_eligible_stays_marked_after_the_usage_pause_would_have_ended(monkeypatch):
    monkeypatch.setattr(outcomes, "USAGE_PAUSE_SECONDS", 0)
    outcomes.record("acct-1", "not_eligible")

    assert outcomes.current("acct-1") == "not_eligible"


def test_a_successful_request_clears_the_mark(monkeypatch):
    outcomes.record("acct-1", "not_eligible")

    outcomes.clear("acct-1")

    assert outcomes.current("acct-1") is None


def test_other_failures_do_not_mark_the_plan():
    outcomes.record("acct-1", "unavailable")

    assert outcomes.current("acct-1") is None


def test_each_account_keeps_its_own_mark():
    outcomes.record("acct-1", "not_eligible")

    assert outcomes.current("acct-2") is None
