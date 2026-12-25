"""The chat header says which plan the active model uses; only ChatGPT links to its usage page."""

from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "static"


def test_the_header_has_the_plan_label_and_its_usage_link():
    html = (STATIC / "index.html").read_text(encoding="utf-8")

    assert 'id="model-plan-label"' in html
    assert 'id="model-plan-text"' in html
    assert 'id="model-plan-usage"' in html


def test_the_label_names_each_plan():
    script = (STATIC / "byos.js").read_text(encoding="utf-8")

    assert "'Using ChatGPT plan'" in script
    assert "'Using GitHub Copilot plan'" in script


def test_only_the_chatgpt_label_offers_manage_usage():
    script = (STATIC / "byos.js").read_text(encoding="utf-8")

    assert "active.provider !== 'chatgpt'" in script
    assert "https://chatgpt.com/settings/usage" in script
