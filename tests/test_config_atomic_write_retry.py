import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "web"))

import pytest

import config


def test_replace_retries_a_transient_sharing_violation(tmp_path, monkeypatch):
    target = tmp_path / "config.json"
    target.write_text("{}", encoding="utf-8")
    real_replace = os.replace
    attempts = []

    def flaky(src, dst):
        attempts.append(1)
        if len(attempts) < 3:
            raise PermissionError(13, "Access is denied")
        return real_replace(src, dst)

    monkeypatch.setattr(config.os, "replace", flaky)
    monkeypatch.setattr(config.time, "sleep", lambda s: None)

    config._atomic_write_json({"a": 1}, target)

    assert len(attempts) == 3
    assert target.read_text(encoding="utf-8").strip().startswith("{")
    assert '"a": 1' in target.read_text(encoding="utf-8")
    assert list(tmp_path.glob("config.*.tmp")) == []


def test_replace_gives_up_after_the_retry_budget_and_cleans_up(tmp_path, monkeypatch):
    target = tmp_path / "config.json"
    target.write_text('{"keep": true}', encoding="utf-8")

    def always(src, dst):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(config.os, "replace", always)
    monkeypatch.setattr(config.time, "sleep", lambda s: None)

    with pytest.raises(PermissionError):
        config._atomic_write_json({"a": 1}, target)

    assert target.read_text(encoding="utf-8") == '{"keep": true}'
    assert list(tmp_path.glob("config.*.tmp")) == []
