"""A restart re-launches uvicorn with the keys the process was started with.

`security._SHELL_KEY` and `mcp.consent._KEY` are popped from `os.environ` at import, so a child started from a plain
copy of the environment has no channel: the page would be served without its shell key and no host approval could ever
verify again. The restart must carry the keys this process holds.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "web"))

import pytest

import security
from mcp import consent
from routes import health


def test_restart_env_carries_the_keys_this_process_holds(monkeypatch):
    monkeypatch.setattr(security, "_SHELL_KEY", "aigator-fake-api-key", raising=False)
    monkeypatch.setattr(consent, "_KEY", "aigator-fake-api-key", raising=False)
    env = health._restart_env()
    assert env["AIGATOR_SHELL_KEY"] == "aigator-fake-api-key"
    assert env["AIGATOR_CONSENT_KEY"] == "aigator-fake-api-key"


@pytest.mark.parametrize("name", ["AIGATOR_SHELL_KEY", "AIGATOR_CONSENT_KEY"])
def test_restart_env_adds_no_key_when_none_is_configured(monkeypatch, name):
    monkeypatch.setattr(security, "_SHELL_KEY", None, raising=False)
    monkeypatch.setattr(consent, "_KEY", None, raising=False)
    env = health._restart_env()
    assert name not in env


def test_the_restart_spawn_uses_the_restart_env():
    # The helper is only useful if the spawn actually uses it; a plain subprocess inherits an environment the keys were
    # already popped from.
    source = Path(health.__file__).read_text(encoding="utf-8")
    start = source.index("async def _restart_process")
    end = source.index("@router.post(\"/api/server/restart\"", start)
    assert "env=_restart_env()" in source[start:end]
