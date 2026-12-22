"""Unit tests for the BotBrain Chat Hermes Agent plugin."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from richtext import markdown_to_richtext


def test_markdown_to_richtext_paragraphs_and_inline() -> None:
    doc = markdown_to_richtext("Hello **Ada** and _Alan_, check `bbchat`!")
    assert len(doc["blocks"]) == 1
    para = doc["blocks"][0]
    assert para["type"] == "paragraph"
    inlines = para["inlines"]
    assert any(i.get("text") == "Ada" and i.get("style", {}).get("bold") for i in inlines)
    assert any(i.get("text") == "Alan" and i.get("style", {}).get("italic") for i in inlines)
    assert any(i.get("text") == "bbchat" and i.get("style", {}).get("code") for i in inlines)


def test_markdown_to_richtext_code_block_and_quote() -> None:
    md = "> Quoted context\n\n```rust\nfn main() {}\n```\n- first\n- second"
    doc = markdown_to_richtext(md)
    types = [b["type"] for b in doc["blocks"]]
    assert "quote" in types
    assert "code_block" in types
    assert "bullet_list" in types
    code = next(b for b in doc["blocks"] if b["type"] == "code_block")
    assert code["language"] == "rust"
    assert "fn main()" in code["code"]
