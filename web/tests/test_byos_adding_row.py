"""While a ChatGPT plan is being added, its row says so and offers no second Sign in."""

from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "static"


def test_the_row_shows_setting_up_while_the_plan_is_being_added():
    script = (STATIC / "byos.js").read_text(encoding="utf-8")

    start = script.index("flow.phase === 'adding'")
    branch = script[start:script.index("} else {", start)]

    assert "chip('Setting up'" in branch
    assert "'Sign in'" not in branch
