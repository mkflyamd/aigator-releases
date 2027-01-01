"""Skills are added from a message's text. An unattended run keeps every one of them and the builder
draws a step for each, so a skill the text only brushes against (part of another word, the domain of
an email address) becomes a step that stops to ask what it is for."""
import pytest

import app  # noqa: F401  (builds the tool registry)
import shared
from routes import chat


@pytest.fixture
def skills(monkeypatch):
    for name in ("SKILL_PROMPTS", "SKILL_REQUIRES", "SKILL_DESCRIPTIONS", "SKILL_OUTPUT_FORMATS"):
        monkeypatch.setattr(shared, name, dict(getattr(shared, name)))
    monkeypatch.setattr(shared, "SKILL_NO_AUTO_INVOKE", set())

    def make(sid, manual_only=False):
        shared.SKILL_PROMPTS[sid] = "steps"
        if manual_only:
            shared.SKILL_NO_AUTO_INVOKE.add(sid)
        return sid
    return make


def test_an_email_address_does_not_add_the_browser_skill():
    found = chat._infer_skills_from_message("Read my unread mail and send it to some.one@example.com")
    assert "email" in found and "browser" not in found


def test_a_web_address_still_adds_the_browser_skill():
    assert "browser" in chat._infer_skills_from_message("read the price on example.com")


@pytest.mark.parametrize("text", [
    "show a preview of the file",
    "upload it to SharePoint",
    "list the peer-review notes",
])
def test_a_skill_name_inside_another_word_does_not_add_it(skills, text):
    skills("review")
    skills("share")
    assert chat._installed_skill_ids_from_message(text) == []


@pytest.mark.parametrize("sid,text", [
    ("review", "Review, then tell me."),
    ("local-ai-use", "use local ai use for this"),
    ("amd-skills__local-ai-use", "run local-ai-use."),
])
def test_a_skill_named_as_a_whole_word_is_added(skills, sid, text):
    skills(sid)
    assert sid in chat._installed_skill_ids_from_message(text)


def test_a_manual_only_skill_needs_its_slash_name(skills):
    skills("review", manual_only=True)
    assert chat._installed_skill_ids_from_message("review my unread mail") == []
    assert chat._installed_skill_ids_from_message("then run /review on it") == ["review"]


def test_the_loader_reads_disable_model_invocation(skills, monkeypatch, tmp_path):
    for sid, flag in (("by-hand", "true"), ("by-model", "false")):
        (tmp_path / sid).mkdir()
        (tmp_path / sid / "SKILL.md").write_text(
            f"---\nname: {sid}\ndisable-model-invocation: {flag}\n---\nsteps\n", encoding="utf-8")
    monkeypatch.setattr(shared, "_USER_SKILL_DIRS", [tmp_path])
    shared.load_installed_skill_prompts()
    assert shared.SKILL_NO_AUTO_INVOKE == {"by-hand"}


def test_a_manual_only_plugin_skill_is_added_by_the_short_slash_name_the_menu_shows(skills):
    skills("amd-skills__gator-demo", manual_only=True)
    assert chat._installed_skill_ids_from_message("/gator-demo summarise this") == ["amd-skills__gator-demo"]
