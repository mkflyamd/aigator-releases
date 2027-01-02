"""The chat header says which plan the active model uses; only ChatGPT links to its usage page."""

from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "static"


def test_the_header_has_the_plan_label_and_its_usage_link():
    html = (STATIC / "index.html").read_text(encoding="utf-8")

    assert 'id="model-plan-label"' in html
    assert 'id="model-plan-text"' in html
    assert 'id="model-plan-usage"' in html


def test_the_label_names_each_plan():
    script = (STATIC / "byos.js").read_text(encoding="utf-8")

    assert "'Using ChatGPT plan'" in script
    assert "'Using GitHub Copilot plan'" in script


def test_only_the_chatgpt_label_offers_manage_usage():
    script = (STATIC / "byos.js").read_text(encoding="utf-8")

    assert "active.provider !== 'chatgpt'" in script
    assert "https://chatgpt.com/settings/usage" in script


def test_the_plan_line_stays_on_the_pill_row_and_the_model_name_truncates():
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    # .guide-controls shrinks at every width now (#320) — with or without a
    # plan line — but the strip stays one row: no flex-wrap.
    row = css.split(".guide-controls {", 1)[1].split("}", 1)[0]
    name = css.split("\n#model-selector-label {", 1)[1].split("}", 1)[0]

    assert "flex-wrap" not in row
    assert "text-overflow: ellipsis" in name


def test_a_narrow_composer_shortens_the_header_texts():
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    narrow = css.split("@container composer-top (max-width: 480px) {", 1)[1].split("\n}", 1)[0]
    hidden, shown = narrow.split("display: none;", 1)

    assert "container: composer-top / inline-size;" in css
    for selector in ("#aa-mode-label,", "#model-plan-text,", "#model-plan-usage"):
        assert selector in hidden
    assert "#aa-mode-label-short," in shown
    assert "#model-plan-text-short" in shown
    assert "display: inline;" in shown
