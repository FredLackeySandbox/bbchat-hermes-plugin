"""Convert Markdown / Slack mrkdwn text into BotBrain Chat RichTextDocument JSON."""

from __future__ import annotations

import re
from typing import Any

_INLINE_TOKEN_RE = re.compile(
    r"(`[^`\n]+`)"                          # inline code
    r"|(\*\*[^*\n]+\*\*)"                   # markdown **bold**
    r"|(\*[^*\n]+\*)"                       # slack *bold*
    r"|(~~[^~\n]+~~)"                       # markdown ~~strike~~
    r"|(~[^~\n]+~)"                         # slack ~strike~
    r"|((?<!\w)_[^_\n]+_(?!\w))"            # _italic_
    r"|(\[([^\]]+)\]\((https?://[^)\s]+)\))"  # [label](url)
)


def _text_node(text: str, *, bold: bool = False, italic: bool = False,
               strike: bool = False, code: bool = False) -> dict[str, Any]:
    return {
        "type": "text",
        "text": text,
        "style": {
            "bold": bold,
            "italic": italic,
            "strike": strike,
            "code": code,
        },
    }


def parse_inlines(line: str) -> list[dict[str, Any]]:
    """Parse inline styles and links in a single line into BotBrain inline nodes."""
    nodes: list[dict[str, Any]] = []
    pos = 0
    for m in _INLINE_TOKEN_RE.finditer(line):
        if m.start() > pos:
            nodes.append(_text_node(line[pos : m.start()]))
        if m.group(1):  # `code`
            nodes.append(_text_node(m.group(1)[1:-1], code=True))
        elif m.group(2):  # **bold**
            nodes.append(_text_node(m.group(2)[2:-2], bold=True))
        elif m.group(3):  # *bold*
            nodes.append(_text_node(m.group(3)[1:-1], bold=True))
        elif m.group(4):  # ~~strike~~
            nodes.append(_text_node(m.group(4)[2:-2], strike=True))
        elif m.group(5):  # ~strike~
            nodes.append(_text_node(m.group(5)[1:-1], strike=True))
        elif m.group(6):  # _italic_
            nodes.append(_text_node(m.group(6)[1:-1], italic=True))
        elif m.group(7):  # [label](url)
            nodes.append({
                "type": "link",
                "url": m.group(9),
                "label": m.group(8),
            })
        pos = m.end()
    if pos < len(line):
        nodes.append(_text_node(line[pos:]))
    if not nodes:
        nodes.append(_text_node(""))
    return nodes


def markdown_to_richtext(text: str) -> dict[str, Any]:
    """Convert Markdown / Slack mrkdwn string into a BotBrain Chat RichTextDocument dict."""
    lines = (text or "").replace("\r\n", "\n").split("\n")
    blocks: list[dict[str, Any]] = []
    i = 0
    n = len(lines)

    while i < n:
        raw = lines[i]
        stripped = raw.strip()

        # Blank line separator
        if not stripped:
            i += 1
            continue

        # Fenced code block ```lang
        if stripped.startswith("```"):
            lang = stripped[3:].strip() or None
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1  # consume closing fence
            blocks.append({
                "type": "code_block",
                "language": lang,
                "code": "\n".join(code_lines),
            })
            continue

        # Blockquote > ...
        if stripped.startswith(">"):
            quote_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q = lines[i].strip()
                quote_lines.append(q[1:].lstrip() if q.startswith(">") else q)
                i += 1
            inlines: list[dict[str, Any]] = []
            for idx, ql in enumerate(quote_lines):
                if idx > 0:
                    inlines.append({"type": "line_break"})
                inlines.extend(parse_inlines(ql))
            blocks.append({"type": "quote", "inlines": inlines})
            continue

        # Bullet list (- item or * item)
        if re.match(r"^[-*•]\s+", stripped):
            items: list[list[dict[str, Any]]] = []
            while i < n and re.match(r"^[-*•]\s+", lines[i].strip()):
                item_text = re.sub(r"^[-*•]\s+", "", lines[i].strip(), count=1)
                items.append(parse_inlines(item_text))
                i += 1
            blocks.append({"type": "bullet_list", "items": items})
            continue

        # Ordered list (1. item)
        ord_match = re.match(r"^(\d+)[.)]\s+", stripped)
        if ord_match:
            start_num = int(ord_match.group(1))
            items = []
            while i < n and re.match(r"^\d+[.)]\s+", lines[i].strip()):
                item_text = re.sub(r"^\d+[.)]\s+", "", lines[i].strip(), count=1)
                items.append(parse_inlines(item_text))
                i += 1
            blocks.append({"type": "ordered_list", "start": start_num, "items": items})
            continue

        # Markdown headings -> bold paragraph
        heading_match = re.match(r"^#{1,6}\s+(.+)$", stripped)
        if heading_match:
            blocks.append({
                "type": "paragraph",
                "inlines": [_text_node(heading_match.group(1).strip(), bold=True)],
            })
            i += 1
            continue

        # Regular paragraph (group consecutive plain lines)
        para_lines: list[str] = []
        while i < n:
            cur = lines[i]
            cs = cur.strip()
            if (
                not cs
                or cs.startswith("```")
                or cs.startswith(">")
                or re.match(r"^[-*•]\s+", cs)
                or re.match(r"^\d+[.)]\s+", cs)
                or re.match(r"^#{1,6}\s+", cs)
            ):
                break
            para_lines.append(cur)
            i += 1
        inlines = []
        for idx, pl in enumerate(para_lines):
            if idx > 0:
                inlines.append({"type": "line_break"})
            inlines.extend(parse_inlines(pl))
        blocks.append({"type": "paragraph", "inlines": inlines})

    if not blocks:
        blocks.append({"type": "paragraph", "inlines": [_text_node("")]})

    return {"blocks": blocks}
