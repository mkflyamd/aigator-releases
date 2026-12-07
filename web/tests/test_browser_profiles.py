import browser_agent


def test_default_browser_engine_prefers_installed_os_default(monkeypatch):
    monkeypatch.setattr(
        browser_agent,
        "_native_browser_installed",
        lambda engine: engine == "edge",
    )
    monkeypatch.setattr(browser_agent, "_read_os_default_engine", lambda: "edge")

    assert browser_agent.default_browser_engine() == {
        "engine": "edge",
        "installed": {"chrome": False, "edge": True},
    }


def test_default_browser_engine_uses_playwright_when_no_native_browser(monkeypatch):
    monkeypatch.setattr(browser_agent, "_native_browser_installed", lambda engine: False)
    monkeypatch.setattr(browser_agent, "_read_os_default_engine", lambda: None)

    assert browser_agent.default_browser_engine() == {
        "engine": "pw",
        "installed": {"chrome": False, "edge": False},
    }
