"""The plan list polls only while a check is running and the Settings drawer is open."""

from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "static"


def test_the_poll_is_scheduled_only_while_the_drawer_is_open():
    script = (STATIC / "byos.js").read_text(encoding="utf-8")

    assert "drawerOpen() && view.plans.some((plan) => plan.checking)" in script
    assert "if (drawerOpen()) refresh();" in script
