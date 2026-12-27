import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from llm.subscriptions import manager
from llm.subscriptions.chatgpt import oauth


def _wait_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_a_sign_in_cancelled_after_it_saved_its_account_discards_that_account():
    discarded = []
    release = threading.Event()

    def run(cancel):
        release.wait(5)
        return "acct-1"

    attempts = manager.SignInAttempts(run, discard=discarded.append)
    attempt_id = attempts.start()
    attempts.cancel(attempt_id)
    release.set()

    assert _wait_until(lambda: discarded == ["acct-1"])
    assert attempts.poll(attempt_id)["state"] == "cancelled"


def test_an_unclaimed_sign_in_is_discarded_only_once_it_is_stale():
    discarded = []
    clock = [1000.0]
    accounts = iter(["acct-1", "acct-2"])
    attempts = manager.SignInAttempts(lambda cancel: next(accounts), discard=discarded.append,
                                      clock=lambda: clock[0])
    first = attempts.start()
    second = attempts.start()
    assert _wait_until(lambda: attempts.poll(first)["state"] == "signed_in")
    assert _wait_until(lambda: attempts.poll(second)["state"] == "signed_in")
    assert discarded == []

    clock[0] += manager.KEEP_FINISHED_SECONDS + 1
    attempts.start()
    assert discarded == ["acct-1", "acct-2"]


def test_a_failed_sign_in_logs_why_without_any_token(caplog):
    def run(cancel):
        raise oauth.OAuthError("invalid_client", 401, "client is not registered")

    attempts = manager.SignInAttempts(run)
    attempt_id = attempts.start()

    assert _wait_until(lambda: attempts.poll(attempt_id)["state"] == "failed")
    assert attempts.poll(attempt_id)["error"] == "invalid_client"
    assert "invalid_client" in caplog.text
    assert "client is not registered" in caplog.text
