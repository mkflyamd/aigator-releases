"""Markdown + @mention text to Atlassian Document Format (Jira Cloud rich text)."""

import re

_MENTION_RE = re.compile(
    r"(?<![\w/.])@([A-Za-z0-9:\-_.]*[A-Za-z0-9])(?:\|([^\s@|\[\],;:!?().]+(?: (?-i:[A-Z])[^\s@|\[\],;:!?().]*){0,3}))?"
    r"|\[~accountid:([A-Za-z0-9:\-_.]+)\]",
    re.IGNORECASE,
)

_INLINE_RE = re.compile(
    r"\*\*(?P<bold>.+?)\*\*"
    r"|`(?P<code>[^`]+)`"
    r"|\[(?P<ltext>[^\]\n]+)\]\((?P<href>https?://[^)\s]+)\)"
    r"|(?<![\w*])\*(?![\s*])(?P<em>[^*\n]+?)(?<![\s*])\*(?![\w*])"
    r"|(?<![\w])_(?![\s_])(?P<em2>[^_\n]+?)(?<![\s_])_(?!\w)"
)

_HEADING_RE = re.compile(r"^(#{1,6})\s+(\S.*)$")
_BULLET_RE = re.compile(r"^\s*[-*•]\s+(\S.*)$")
_ORDERED_RE = re.compile(r"^\s*\d{1,2}[.)]\s+(\S.*)$")
_QUOTE_RE = re.compile(r"^>\s?(.*)$")
_FENCE_RE = re.compile(r"^\s*```[\w+#.-]*\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")


def _mention_nodes(text: str, marks: list) -> list:
    nodes, pos = [], 0
    for m in _MENTION_RE.finditer(text):
        if m.start() > pos:
            nodes.append(_text(text[pos:m.start()], marks))
        account_id = m.group(1) or m.group(3)
        name = (m.group(2) or "").strip()
        nodes.append({"type": "mention", "attrs": {"id": account_id, "text": f"@{name or account_id}"}})
        pos = m.end()
    if pos < len(text):
        nodes.append(_text(text[pos:], marks))
    return nodes


def _text(value: str, marks: list) -> dict:
    node = {"type": "text", "text": value}
    if marks:
        node["marks"] = [dict(mark) for mark in marks]
    return node


def _inline(text: str, marks: "list | None" = None) -> list:
    marks = marks or []
    nodes, pos = [], 0
    for m in _INLINE_RE.finditer(text):
        if m.start() > pos:
            nodes.extend(_mention_nodes(text[pos:m.start()], marks))
        if m.group("bold") is not None:
            nodes.extend(_inline(m.group("bold"), marks + [{"type": "strong"}]))
        elif m.group("code") is not None:
            nodes.append(_text(m.group("code"), [{"type": "code"}]))
        elif m.group("ltext") is not None:
            nodes.extend(_inline(m.group("ltext"), marks + [{"type": "link", "attrs": {"href": m.group("href")}}]))
        else:
            nodes.extend(_inline(m.group("em") or m.group("em2"), marks + [{"type": "em"}]))
        pos = m.end()
    if pos < len(text):
        nodes.extend(_mention_nodes(text[pos:], marks))
    return nodes


def _paragraph(line: str, blank_text: bool = False) -> dict:
    nodes = _inline(line)
    if not nodes:
        return {"type": "paragraph", "content": [{"type": "text", "text": ""}] if blank_text else []}
    return {"type": "paragraph", "content": nodes}


def _list(kind: str, items: list) -> dict:
    return {"type": kind, "content": [{"type": "listItem", "content": [_paragraph(i)]} for i in items]}


def _cells(row: str) -> list:
    row = row.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|"):
        row = row[:-1]
    return [c.strip() for c in row.split("|")]


def _table(rows: list) -> dict:
    width = max(len(r) for r in rows)
    out = []
    for index, row in enumerate(rows):
        row = (row + [""] * width)[:width]
        kind = "tableHeader" if index == 0 else "tableCell"
        out.append({"type": "tableRow", "content": [{"type": kind, "content": [_paragraph(c)]} for c in row]})
    return {"type": "table", "attrs": {"isNumberColumnEnabled": False, "layout": "default"}, "content": out}


def markdown_to_adf(text: str) -> dict:
    """Plain lines stay one paragraph each; Markdown blocks and inline marks become real ADF nodes."""
    lines = (text or "").split("\n")
    content, i = [], 0
    while i < len(lines):
        line = lines[i]
        if _FENCE_RE.match(line):
            language = line.strip()[3:].strip()
            body, i = [], i + 1
            while i < len(lines) and not _FENCE_RE.match(lines[i]):
                body.append(lines[i])
                i += 1
            i += 1
            code = "\n".join(body)
            node = {"type": "codeBlock", "content": [{"type": "text", "text": code}] if code else []}
            if language:
                node["attrs"] = {"language": language}
            content.append(node)
            continue
        if line.lstrip().startswith("|") and i + 1 < len(lines) and _TABLE_SEP_RE.match(lines[i + 1]) \
                and "|" in lines[i + 1]:
            rows = [_cells(line)]
            i += 2
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append(_cells(lines[i]))
                i += 1
            content.append(_table(rows))
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            content.append({"type": "heading", "attrs": {"level": len(heading.group(1))},
                            "content": _inline(heading.group(2))})
            i += 1
            continue
        for pattern, kind in ((_BULLET_RE, "bulletList"), (_ORDERED_RE, "orderedList")):
            if pattern.match(line):
                items = []
                while i < len(lines) and pattern.match(lines[i]):
                    items.append(pattern.match(lines[i]).group(1))
                    i += 1
                content.append(_list(kind, items))
                break
        else:
            if _QUOTE_RE.match(line):
                quoted = []
                while i < len(lines) and _QUOTE_RE.match(lines[i]):
                    quoted.append(_paragraph(_QUOTE_RE.match(lines[i]).group(1)))
                    i += 1
                content.append({"type": "blockquote", "content": quoted})
            else:
                content.append(_paragraph(line, blank_text=True))
                i += 1
    return {"version": 1, "type": "doc", "content": content}
