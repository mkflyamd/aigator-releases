"""A dev shell that attaches to a workbench backend must have the same channel the shipped tray track has, so a
server that needs host approval can be tested in dev at all. These are source-shape assertions: the launchers are
PowerShell entry points whose only job is process wiring, and the keys they must forward are named literally."""
from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_workbench_passes_the_keys_to_uvicorn():
    text = (ROOT / "dev-workbench.ps1").read_text(encoding="utf-8")
    assert "AIGATOR_SHELL_KEY" in text and "AIGATOR_CONSENT_KEY" in text
    # The uvicorn process runs under cmd.exe, so the keys must be set in its command line.
    assert "set AIGATOR_SHELL_KEY=" in text


def test_dev_shell_passes_the_keys_to_electron():
    text = (ROOT / "dev-shell.ps1").read_text(encoding="utf-8")
    assert "$env:AIGATOR_SHELL_KEY" in text
    assert "$env:AIGATOR_CONSENT_KEY" in text


def test_stable_dev_passes_the_keys_to_uvicorn():
    text = (ROOT / "dev.ps1").read_text(encoding="utf-8")
    assert "set AIGATOR_SHELL_KEY=" in text
    assert "AIGATOR_CONSENT_KEY" in text
