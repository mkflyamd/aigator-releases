"""ChatGPT reachability checks back off after failures so a poll cannot re-probe on every request."""

import logging
import time

import pytest

from llm.subscriptions import manager
from llm.subscriptions.chatgpt import models, tokens


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def _probe(reach, account):
    reach.status(account)
    deadline = time.monotonic() + 2
    while reach.status(account)["checking"] and time.monotonic() < deadline:
        time.sleep(0.01)


def _failing(calls):
    def check(account):
        calls.append(account)
        raise models.ModelListUnavailable()
    return check


def test_a_failed_check_is_not_repeated_on_the_next_poll():
    calls, clock = [], FakeClock()
    reach = manager.Reachability(_failing(calls), clock)

    _probe(reach, "acct")
    reach.status("acct")
    time.sleep(0.05)

    assert len(calls) == 1
    assert reach.status("acct")["reachable"] is False


def test_repeated_failures_wait_longer_before_the_next_check():
    calls, clock = [], FakeClock()
    reach = manager.Reachability(_failing(calls), clock)

    _probe(reach, "acct")
    clock.now = manager.RETRY_FIRST_SECONDS - 1
    _probe(reach, "acct")
    assert len(calls) == 1

    clock.now = manager.RETRY_FIRST_SECONDS
    _probe(reach, "acct")
    assert len(calls) == 2

    clock.now += manager.RETRY_FIRST_SECONDS * 2 - 1
    _probe(reach, "acct")
    assert len(calls) == 2

    clock.now += 1
    _probe(reach, "acct")
    assert len(calls) == 3


def test_the_retry_wait_stops_growing_at_its_cap():
    assert manager.retry_wait_seconds(20) == manager.RETRY_MAX_SECONDS


def test_a_sign_in_that_ended_is_not_logged_as_a_failed_check(caplog):
    clock = FakeClock()

    def ended(account):
        raise tokens.SignInRequired()

    reach = manager.Reachability(ended, clock)
    with caplog.at_level(logging.ERROR):
        _probe(reach, "acct")

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
