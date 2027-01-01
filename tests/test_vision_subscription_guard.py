import asyncio

import anthropic
import httpx
import pytest

from skills._always_on import tools

PLAN = {"id": "p1", "type": "subscription", "provider": "chatgpt", "account": "acct-1"}


@pytest.fixture
def frame(tmp_path):
    p = tmp_path / "frame.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n")
    return str(p)


@pytest.fixture(autouse=True)
def _plan_with_a_legacy_key_around(monkeypatch):
    monkeypatch.setattr("llm.registry.get_active_profile", lambda: PLAN)
    monkeypatch.setattr("llm.registry.get_active_model", lambda: "test-model")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "aigator-fake-api-key")  # pragma: allowlist secret


def test_extract_fields_under_a_plan_never_reaches_a_client(monkeypatch, frame):
    built = []

    class _Client:
        def __init__(self, *a, **k):
            built.append(k)

    monkeypatch.setattr(anthropic, "Anthropic", _Client)

    assert tools._extract_structured_fields([frame], ["fee"]) is None
    assert built == []


def test_frame_sequence_under_a_plan_never_posts_to_the_gateway(monkeypatch, frame):
    posted = []

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            posted.append(url)
            return httpx.Response(500)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)

    assert asyncio.run(tools._analyze_frame_sequence([frame])) is None
    assert posted == []
