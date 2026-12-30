"""On a subscription plan the skill classifier would start a Copilot CLI (or a ChatGPT request) for every message."""

import asyncio

import app  # noqa: F401 — populates registries
import httpx
from llm import registry
from routes import chat


def _post_chat(message: str, context_id: str):
    async def run():
        transport = httpx.ASGITransport(app=app.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(
                "/api/chat",
                json={"message": message, "history": [], "context_id": context_id, "active_skills": []},
            )

    return asyncio.run(run())


def test_a_subscription_plan_sends_no_classifier_call_per_message(monkeypatch):
    calls = []
    monkeypatch.setattr(chat, "_classify_skills_via_llm", lambda *a, **k: calls.append(a) or [])
    monkeypatch.setattr(registry, "get_active_profile", lambda: {"type": "subscription", "provider": "copilot"})

    response = _post_chat("hi", "subscription-no-classifier")

    assert response.status_code == 200
    assert calls == []


def test_an_api_key_plan_still_classifies(monkeypatch):
    calls = []
    monkeypatch.setattr(chat, "_classify_skills_via_llm", lambda *a, **k: calls.append(a) or [])
    monkeypatch.setattr(registry, "get_active_profile", lambda: {"type": "api_key"})

    _post_chat("hi", "api-key-classifier")

    assert calls
