"""The server runs as `web.app`, and request handlers say `from app import ...`."""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SCRIPT = """
import web.app
from llm import registry

second = {"id": "second", "type": "gateway", "name": "Second", "models": ["Claude-B"]}
registry.load_profile(second)
from app import execute_tool
print("ACTIVE=" + registry.get_active_profile()["id"])
"""


def test_switched_provider_survives_a_handler_importing_app(tmp_path):
    config_dir = tmp_path / ".gator"
    config_dir.mkdir()
    (config_dir / "config.json").write_text(json.dumps({
        "llm_active_profile": "first",
        "llm_profiles": [
            {"id": "first", "type": "gateway", "name": "First", "models": ["Claude-A"]},
            {"id": "second", "type": "gateway", "name": "Second", "models": ["Claude-B"]},
        ],
    }), encoding="utf-8")
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}

    result = subprocess.run(
        [sys.executable, "-c", SCRIPT], cwd=ROOT, env=env,
        capture_output=True, encoding="utf-8", errors="replace", timeout=120,
    )

    assert "ACTIVE=second" in result.stdout, result.stdout[-2000:] + result.stderr[-4000:]
