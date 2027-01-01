"""Chats and unattended runs are told the user's clock and time zone, not only a date and a Unix number."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import shared

_WEB = Path(__file__).resolve().parents[1]
_NOW = datetime(2026, 12, 31, 14, 31, tzinfo=timezone(timedelta(hours=5, minutes=30), "India Standard Time"))


def test_the_prompt_gives_the_local_time_and_zone():
    prompt = shared.get_system_prompt_now(_NOW)
    assert "December 31, 2026" in prompt
    assert "14:31 (India Standard Time, UTC+05:30)" in prompt
    assert str(int(_NOW.timestamp())) in prompt
    assert "{local_time}" not in prompt and "{date}" not in prompt


def test_without_a_time_it_uses_the_computer_clock_and_zone():
    offset = datetime.now().astimezone().strftime("%z")
    assert f"UTC{offset[:3]}:{offset[3:5]})" in shared.get_system_prompt_now()


def test_chat_and_background_runs_build_the_prompt_the_same_way():
    for name in ("app.py", "routes/chat.py"):
        source = (_WEB / name).read_text(encoding="utf-8")
        assert "get_system_prompt_now()" in source, name
        assert '"{date}"' not in source, name
