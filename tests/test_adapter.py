"""Unit tests for the BotBrain Chat Hermes Agent plugin."""

from __future__ import annotations

import re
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


def test_no_reply_sentinel_patterns() -> None:
    pat = re.compile(
        r"^\s*(?:[`*_~]*)(?:\[\[\s*NO_REPLY\s*\]\]|\[\s*NO_REPLY\s*\]|<\s*no_reply\s*/?>)(?:[`*_~]*)\s*$",
        flags=re.IGNORECASE,
    )
    for silent in ("[[NO_REPLY]]", "  [[no_reply]]  ", "`[[NO_REPLY]]`", "[NO_REPLY]", "<no_reply/>"):
        assert pat.match(silent), f"Expected {silent!r} to match silent sentinel"
    for spoken in ("Good morning!", "I think [[NO_REPLY]] is cool", "No reply needed."):
        assert not pat.match(spoken), f"Did not expect {spoken!r} to match silent sentinel"


def test_bundled_skill_present() -> None:
    skill = Path(__file__).resolve().parent.parent / "skills" / "bbchat-hermes-skill" / "SKILL.md"
    assert skill.is_file()
    text = skill.read_text(encoding="utf-8")
    assert "name: bbchat-hermes-skill" in text
    assert "[[NO_REPLY]]" in text
    assert "bbchat_react" in text
