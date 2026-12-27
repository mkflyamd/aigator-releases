"""Isolation for web/tests, which tests/conftest.py does not cover. Without
this a test that reads or migrates a token file reaches the real OS vault (on
macOS, a Keychain write that blocks a headless runner)."""
import pytest


@pytest.fixture(autouse=True)
def _isolated_secure_store(tmp_path, monkeypatch):
    import secure_store

    monkeypatch.setattr(secure_store, "_home", lambda: tmp_path / "home")
    monkeypatch.setattr(secure_store, "_protect", lambda b: b"FAKE:" + b[::-1])
    monkeypatch.setattr(secure_store, "_unprotect", lambda b: b[len(b"FAKE:"):][::-1])
    # A cached key keeps protection_level() off the OS vault; vault tests reset it to None.
    monkeypatch.setattr(secure_store, "_MASTER", bytes(32))
    monkeypatch.setattr(secure_store, "_LEVEL", "os-vault")
    yield


@pytest.fixture(autouse=True)
def _isolated_model_registry():
    """A test that loads a profile must not leave it active for the next one."""
    from llm import registry

    caches = (registry.MODEL_REGISTRY, registry._provider_cache, registry._fallback_provider_cache)
    contents = [dict(cache) for cache in caches]
    names = ("_active_model", "_active_profile", "_fallback_profile", "_fallback_model")
    values = {name: getattr(registry, name) for name in names}
    yield
    for cache, saved in zip(caches, contents):
        cache.clear()
        cache.update(saved)
    for name, value in values.items():
        setattr(registry, name, value)


@pytest.fixture(autouse=True)
def copilot_home(tmp_path, monkeypatch):
    from llm.subscriptions.copilot import signin

    folder = tmp_path / "copilot-home"
    monkeypatch.setattr(signin, "home", lambda: folder)
    return folder
