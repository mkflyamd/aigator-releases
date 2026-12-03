"""PRIVACY.md's "Deleting all app data" list must name every location the code writes user data to."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _text(*parts: str) -> str:
    return (ROOT.joinpath(*parts)).read_text(encoding="utf-8")


def _section() -> str:
    privacy = _text("PRIVACY.md")
    start = privacy.index("## Deleting all app data")
    return privacy[start : privacy.index("\n## ", start + 1)]


def _constant(source: str, name: str) -> str:
    return re.search(rf'^{name} = "([^"]+)"', source, re.M).group(1)


def test_vault_entry_matches_secure_store():
    store = _text("web", "secure_store.py")
    section = _section()
    assert _constant(store, "_VAULT_SERVICE") in section
    assert _constant(store, "_VAULT_USER") in section


def test_migration_leftovers_match_migration_code():
    migration = _text("web", "migration.py")
    section = _section()
    assert 'Path.home() / ".config" / "teamspoc"' in migration
    assert 'f"teamspoc_backup_{timestamp}"' in migration
    assert "~/.config/teamspoc`" in section
    assert "teamspoc_backup_<date>" in section


def test_pinned_contexts_and_gator_dir_listed():
    section = _section()
    assert 'Path.home() / ".config" / "gator" / "pinned_contexts.json"' in _text("web", "skills", "context", "state.py")
    assert "~/.config/gator" in section
    assert "~/.gator" in section


def test_legacy_windows_state_listed():
    assert 'Path.home() / "AppData" / "Roaming" / "AIGator"' in _text("web", "config.py")
    assert r"%APPDATA%\AIGator" in _section()


def test_browser_profile_folder_matches_shell():
    assert "`gator-shell-${GATOR_PORT_FOR_PROFILE}`" in _text("shell", "main.js")
    assert "gator-shell-<port>" in _section()
