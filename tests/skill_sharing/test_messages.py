import base64
import json

import pytest

from skills._sharing import messages
from skills._sharing.errors import ShareError

FOLDER = {"drive_id": "b!abc", "folder_id": "01XYZ", "web_url": "https://onedrive.example/f", "name": "weekly-report"}


def _link_with(payload: bytes) -> str:
    return "aigator://share?d=" + base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _new_link_with(payload: bytes) -> str:
    return "ai-gator-skill://onedrive/" + base64.urlsafe_b64encode(payload).decode().rstrip("=")


LEGACY_LINK = "aigator://share?d=eyJkcml2ZV9pZCI6ImIhYWJjIiwiZm9sZGVyX2lkIjoiMDFYWVoiLCJ2IjoxfQ"
WANT = {"kind": "onedrive", "drive_id": "b!abc", "folder_id": "01XYZ"}


def test_link_round_trips():
    link = messages.make_share_link(FOLDER)
    assert link.startswith("ai-gator-skill://onedrive/")
    assert "=" not in link.rsplit("/", 1)[1]
    assert messages.parse_share_link(link) == WANT


def test_a_link_made_by_the_onedrive_only_build_still_parses_as_onedrive():
    assert messages.parse_share_link(LEGACY_LINK) == WANT


def test_new_and_legacy_links_name_the_same_folder():
    assert messages.parse_share_link(messages.make_share_link(FOLDER)) == messages.parse_share_link(LEGACY_LINK)


def test_a_reserved_provider_is_unsupported_not_invalid():
    with pytest.raises(ShareError) as err:
        messages.parse_share_link("ai-gator-skill://gdrive/abc")
    assert err.value.code == "unsupported_provider"


def test_a_link_for_an_unbuilt_provider_cannot_be_made():
    with pytest.raises(ShareError) as err:
        messages.make_share_link(FOLDER, kind="gdrive")
    assert err.value.code == "unsupported_provider"


GITHUB = {"owner": "mkflyamd", "repo": "ai-gator-skill-weekly", "web_url": "https://github.com/x/y"}


def test_a_github_link_round_trips_with_only_the_owner_and_repo():
    link = messages.make_share_link(GITHUB, "github")
    assert link.startswith("ai-gator-skill://github/")
    assert messages.parse_share_link(link) == {"kind": "github", "owner": "mkflyamd", "repo": "ai-gator-skill-weekly"}


@pytest.mark.parametrize(
    "payload",
    [
        {"v": 1, "owner": "o", "repo": "not-a-skill-repo"},
        {"v": 1, "owner": "o/../x", "repo": "ai-gator-skill-a"},
        {"v": 1, "owner": "o", "repo": "ai-gator-skill-a", "host": "evil.example"},
        {"v": 1, "owner": "o"},
        {"v": 2, "owner": "o", "repo": "ai-gator-skill-a"},
    ],
)
def test_bad_github_payloads_are_refused(payload):
    link = "ai-gator-skill://github/" + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    with pytest.raises(ShareError) as err:
        messages.parse_share_link(link)
    assert err.value.code == "invalid_link"


def test_the_message_names_where_the_skill_lives():
    text = messages.share_message("Weekly", "Me", "", "ai-gator-skill://github/x", "https://github.com/o/r", where="GitHub")
    assert "the skill is in GitHub: https://github.com/o/r" in text


@pytest.mark.parametrize(
    "url",
    [
        "",
        "https://share?d=abc",
        "aigator://other?d=abc",
        "aigator://share",
        "aigator://share?d=",
        "aigator://share?d=%%%",
        "aigator://share?d=abc&d=def",
        "aigator://share?x=1",
        "aigator://[share?d=abc",
        "aigator://share]?d=abc",
        "ai-gator-skill://",
        "ai-gator-skill://onedrive",
        "ai-gator-skill://onedrive/",
        "ai-gator-skill://nowhere/abc",
        "ai-gator-skill://onedrive/abc?x=1",
        "ai-gator-skill://onedrive/abc#frag",
        "ai-gator-skill://onedrive/a/b",
        "ai-gator-skill://onedrive/a b",
        "ai-gator-skill://onedrive/%%%",
        "ai-gator-skill://[onedrive/abc",
    ],
)
def test_bad_links_are_refused(url):
    with pytest.raises(ShareError) as err:
        messages.parse_share_link(url)
    assert err.value.code == "invalid_link"


BAD_PAYLOADS = [
    b"not json",
    b"[]",
    json.dumps({"v": 2, "drive_id": "d", "folder_id": "f"}).encode(),
    json.dumps({"v": 1, "drive_id": "d"}).encode(),
    json.dumps({"v": 1, "drive_id": "d", "folder_id": 5}).encode(),
    json.dumps({"v": 1, "drive_id": "d", "folder_id": "f", "extra": "x"}).encode(),
    json.dumps({"v": 1, "drive_id": "", "folder_id": "f"}).encode(),
    json.dumps({"v": 1, "drive_id": "d" * 600, "folder_id": "f"}).encode(),
]


@pytest.mark.parametrize("payload", BAD_PAYLOADS)
@pytest.mark.parametrize("make", [_link_with, _new_link_with], ids=["legacy", "new"])
def test_bad_payloads_are_refused(payload, make):
    with pytest.raises(ShareError) as err:
        messages.parse_share_link(make(payload))
    assert err.value.code == "invalid_link"


def test_oversized_links_are_refused():
    with pytest.raises(ShareError):
        messages.parse_share_link("aigator://share?d=" + "A" * 5000)
    with pytest.raises(ShareError):
        messages.parse_share_link("ai-gator-skill://onedrive/" + "A" * 5000)


def test_message_has_title_author_link_and_fallback():
    text = messages.share_message(
        "Weekly Report", "Mayuresh Kulkarni", "Summarise the week", "aigator://share?d=abc", "https://onedrive.example/f"
    )
    assert "Mayuresh Kulkarni" in text
    assert '"Weekly Report"' in text
    assert "Summarise the week" in text
    assert "aigator://share?d=abc" in text
    assert "https://onedrive.example/f" in text
    assert "review" in text.lower()


def test_message_without_description_or_web_url_has_no_blank_gaps():
    text = messages.share_message("Weekly Report", "Mayuresh Kulkarni", "", "aigator://share?d=abc")
    assert "\n\n\n" not in text
    assert "OneDrive" not in text


def test_message_flattens_whitespace_in_user_text():
    text = messages.share_message("Weekly\nReport", "May\r\nur", "line one\nline two", "aigator://share?d=abc")
    assert '"Weekly Report"' in text
    assert "line one line two" in text


def test_message_lists_the_three_steps_with_the_link_under_step_one():
    text = messages.share_message("Weekly Report", "Mayuresh Kulkarni", "", "aigator-link", "https://onedrive.example/f")
    lines = text.splitlines()
    assert [l[:2] for l in lines if l[:1].isdigit()] == ["1.", "2.", "3."]
    assert lines[lines.index(next(l for l in lines if l.startswith("1."))) + 1].strip() == "aigator-link"
    for name in (
        '"Skill Marketplace"', "hammer-and-screwdriver", '"+ Add"', '"Import from URL"',
        '"Share link"', '"Review"', '"Install"',
    ):
        assert name in text


def test_html_message_has_three_steps_and_survives_the_draft_sanitizer():
    from skills import _rich_text as rich

    html = messages.share_message_html(
        "Weekly <b>Report</b>", "Ann & Bo", "Sums up\nthe week", "aigator://share?d=abc", "https://onedrive.example/f?a=1&b=2"
    )
    kept = rich.sanitize(html)
    assert kept == html
    assert kept.count("<h2") == 3
    assert "<table" not in kept and "<code" not in kept
    for name in ("Skill Marketplace", "+ Add", "Import from URL", "Share link", "Review", "Install"):
        assert f"<b>{name}</b>" in kept
    assert "aigator://share?d=abc" in kept
    assert "&lt;b&gt;Report&lt;/b&gt;" in kept
    assert "Ann &amp; Bo" in kept
    assert 'href="https://onedrive.example/f?a=1&amp;b=2"' in kept
    assert "<img" not in kept


def test_html_message_without_description_or_web_url_has_no_empty_paragraphs():
    html = messages.share_message_html("Weekly Report", "Ann", "", "aigator-link")
    assert "<p></p>" not in html
    assert "OneDrive" not in html
