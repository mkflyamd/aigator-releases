"""Jira Cloud rich text: Markdown and @mentions become real ADF nodes."""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "web"))

from skills.jira.mutations import compare_jira_fields
from skills.jira.tools import _build_adf_comment, _build_adf_doc


def _first(text):
    return _build_adf_doc(text)["content"][0]


def _para_nodes(text):
    return _first(text)["content"]


def test_comment_and_doc_share_one_builder():
    assert _build_adf_doc is _build_adf_comment


def test_plain_lines_stay_one_paragraph_each():
    doc = _build_adf_doc("a\n\nb")
    assert [n["type"] for n in doc["content"]] == ["paragraph"] * 3


class TestInline:
    def test_bold_italic_code_and_link(self):
        nodes = _para_nodes("**Bold** and *soft* and _also_ and `x=1` and [doc](https://a.io/p)")
        marks = {n["text"]: [m["type"] for m in n.get("marks", [])] for n in nodes}
        assert marks["Bold"] == ["strong"]
        assert marks["soft"] == ["em"]
        assert marks["also"] == ["em"]
        assert marks["x=1"] == ["code"]
        assert marks["doc"] == ["link"]
        assert [n for n in nodes if n["text"] == "doc"][0]["marks"][0]["attrs"] == {"href": "https://a.io/p"}

    def test_snake_case_and_stray_stars_are_left_alone(self):
        nodes = _para_nodes("my_var_name costs 2 * 3 * 4")
        assert len(nodes) == 1 and "marks" not in nodes[0]

    def test_bold_can_hold_a_link(self):
        nodes = _para_nodes("**see [doc](https://a.io)**")
        assert [m["type"] for m in nodes[-1]["marks"]] == ["strong", "link"]


class TestMentions:
    def test_mention_with_a_name_stops_at_punctuation_or_a_lowercase_word(self):
        nodes = _para_nodes("@712020:abc|Eraj Zaidi please look, @b.c|Li ok")
        mentions = [n for n in nodes if n["type"] == "mention"]
        assert [m["attrs"]["text"] for m in mentions] == ["@Eraj Zaidi", "@Li"]
        assert [n["text"] for n in nodes if n["type"] == "text"] == [" please look, ", " ok"]

    def test_mention_without_a_name_falls_back_to_the_id(self):
        node = _para_nodes("ping @712020:abc-def")[1]
        assert node["attrs"] == {"id": "712020:abc-def", "text": "@712020:abc-def"}

    def test_wiki_markup_mention_still_converts(self):
        assert _para_nodes("[~accountid:712020:abc]")[0]["attrs"]["id"] == "712020:abc"

    def test_mention_inside_bold_is_still_a_mention(self):
        nodes = _para_nodes("**cc @712020:abc|Eraj Zaidi,**")
        assert any(n["type"] == "mention" for n in nodes)


class TestBlocks:
    def test_heading(self):
        node = _first("## Plan")
        assert node["type"] == "heading" and node["attrs"]["level"] == 2

    def test_bullets_and_numbers(self):
        doc = _build_adf_doc("- one\n- two\n1. a\n2. b")
        assert [n["type"] for n in doc["content"]] == ["bulletList", "orderedList"]
        assert len(doc["content"][0]["content"]) == 2
        item = doc["content"][1]["content"][0]
        assert item["type"] == "listItem" and item["content"][0]["content"][0]["text"] == "a"

    def test_a_star_bullet_is_a_list_but_star_italic_is_not(self):
        assert _first("* item")["type"] == "bulletList"
        assert _first("*item* here")["type"] == "paragraph"

    def test_quote(self):
        node = _first("> one\n> two")
        assert node["type"] == "blockquote" and len(node["content"]) == 2

    def test_code_block_keeps_text_verbatim(self):
        node = _first("```py\n**not bold**\nx = 1\n```")
        assert node["type"] == "codeBlock" and node["attrs"] == {"language": "py"}
        assert node["content"][0]["text"] == "**not bold**\nx = 1"

    def test_unclosed_code_fence_does_not_crash(self):
        assert _first("```\nx")["type"] == "codeBlock"

    def test_table_has_a_header_row_and_pads_short_rows(self):
        node = _first("| A | B |\n|---|:--:|\n| 1 | **2** |\n| 3 |")
        assert node["type"] == "table"
        rows = node["content"]
        assert [c["type"] for c in rows[0]["content"]] == ["tableHeader", "tableHeader"]
        assert [c["type"] for c in rows[1]["content"]] == ["tableCell", "tableCell"]
        assert len(rows[2]["content"]) == 2
        assert rows[1]["content"][1]["content"][0]["content"][0]["marks"] == [{"type": "strong"}]

    def test_a_pipe_line_without_a_separator_is_just_text(self):
        assert _first("| not a table")["type"] == "paragraph"

    def test_mixed_document_keeps_order(self):
        doc = _build_adf_doc("# T\n**Findings**:\n- x\n\n| a |\n|---|\n| 1 |")
        assert [n["type"] for n in doc["content"]] == ["heading", "paragraph", "bulletList", "paragraph", "table"]


class TestHardening:
    def test_emails_and_urls_are_not_mentions(self):
        for text in ("mail john@example.com", "see https://medium.com/@foo"):
            assert all(n["type"] == "text" for n in _para_nodes(text))

    def test_sentence_punctuation_stays_out_of_the_mention_id(self):
        nodes = _para_nodes("ping @712020:abc_def.")
        assert nodes[1]["attrs"]["id"] == "712020:abc_def"
        assert nodes[2]["text"] == "."
        assert _para_nodes("@a|Jane.")[0]["attrs"]["text"] == "@Jane"

    def test_empty_cells_quotes_and_code_never_make_empty_text_nodes(self):
        def texts(node):
            if node.get("type") == "text":
                yield node["text"]
            for child in node.get("content", []):
                yield from texts(child)
        doc = _build_adf_doc("| a | |\n|---|---|\n| | b |\n> \n```\n\n```")
        assert "" not in list(texts(doc))

    def test_inline_triple_backticks_do_not_open_a_code_block(self):
        doc = _build_adf_doc("```x``` done\nmore")
        assert [n["type"] for n in doc["content"]] == ["paragraph", "paragraph"]

    def test_long_rows_are_not_truncated_and_years_are_not_lists(self):
        table = _first("| a |\n|---|\n| 1 | 2 | 3 |")
        assert len(table["content"][0]["content"]) == 3
        assert _first("2020. The year")["type"] == "paragraph"


def test_blank_line_is_the_empty_paragraph_jira_stores():
    built = _build_adf_doc("a\n\nb")
    assert built["content"][1] == {"type": "paragraph"}
    stored = {"type": "doc", "version": 1, "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": "a"}]},
        {"type": "paragraph"},
        {"type": "paragraph", "content": [{"type": "text", "text": "b"}]},
    ]}
    confirmed, rejected = compare_jira_fields({"description": built}, {"description": stored})
    assert "description" in confirmed and not rejected
