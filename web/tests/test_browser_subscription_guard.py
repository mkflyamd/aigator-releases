"""A browser task is refused in plain words when the active model is a subscription plan."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import asyncio

import browser_agent
from llm import registry

PLAN_MESSAGE = "Browser tasks need an API key model. Switch the model in Settings, then try again."


def test_a_browser_task_under_a_plan_is_refused_before_any_model_is_built(monkeypatch):
    monkeypatch.setattr(registry, "get_active_profile", lambda: {
        "id": "p1", "type": "subscription", "provider": "chatgpt", "account": "acct-1",
    })

    result = asyncio.run(browser_agent._browser_task_impl("find the price", "https://example.com", True))

    assert result == {"ok": False, "error": PLAN_MESSAGE}
