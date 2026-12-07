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


def test_cmd_set_lines_have_no_trailing_space_in_the_value():
    # cmd keeps the space in `set X=value && ...` (or before a line break) — a 64-char key becomes 65 and the backend
    # rejects every request with "Shell key missing or invalid". A key must be followed immediately by `&&`, a line
    # break, or the closing quote.
    import re

    for name in ("dev-workbench.ps1", "dev.ps1"):
        lines = [ln for ln in (ROOT / name).read_text(encoding="utf-8").splitlines()
                 if "set AIGATOR_SHELL_KEY=" in ln or "set AIGATOR_CONSENT_KEY=" in ln]
        assert lines, name
        for ln in lines:
            # Take the text after each `set NAME=` up to the first delimiter, and require it ends at a delimiter that is
            # NOT a space (a space means the value swallowed it).
            for piece in re.split(r"set AIGATOR_(?:SHELL|CONSENT)_KEY=", ln)[1:]:
                value = re.split(r"[&`\"\s]", piece, maxsplit=1)[0]
                assert value, (name, ln)
                rest = piece[len(value):len(value) + 1]
                assert rest != " ", (name, ln)
