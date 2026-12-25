"""Unit tests for the BotBrain Chat Hermes Agent plugin."""

from __future__ import annotations

import asyncio
import importlib.util
import re
import sys
import tempfile
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_module(mod_name: str, file_path: Path):
    spec = importlib.util.spec_from_file_location(mod_name, file_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


markdown_to_richtext = _load_module("bbchat_hermes_richtext", ROOT / "richtext.py").markdown_to_richtext


def _load_adapter_module():
    """Import adapter.py cleanly inside Hermes or standalone Python (stubbing gateway.* if absent)."""
    try:
        import gateway.config  # noqa: F401
        import gateway.platforms.base  # noqa: F401
    except ImportError:
        gw = types.ModuleType("gateway")
        gw_cfg = types.ModuleType("gateway.config")

        class _Platform(str):
            pass

        class _PlatformConfig:
            def __init__(self, extra=None, token=None):
                self.extra = extra or {}
                self.token = token

        gw_cfg.Platform = _Platform
        gw_cfg.PlatformConfig = _PlatformConfig

        gw_platforms = types.ModuleType("gateway.platforms")
        gw_shared = types.ModuleType("gateway.platforms._shared")
        gw_shared.apply_yaml_bridge = lambda cfg, spec: cfg
        gw_shared.extra_or_secret = lambda extra, key, env_key, default="", **_kw: (extra or {}).get(key, default)
        gw_shared.get_scoped_secret = lambda *_a, **_kw: ""
        gw_shared.seed_extra_from_env = lambda *_a, **_kw: {}
        gw_shared.send_error = lambda msg: {"success": False, "error": msg}

        gw_base = types.ModuleType("gateway.platforms.base")

        class _BasePlatformAdapter:
            def __init__(self, config, platform):
                self.config = config
                self.platform = platform

        class _SendResult:
            def __init__(self, success=True, message_id=None, error=None):
                self.success = success
                self.message_id = message_id
                self.error = error

        gw_base.BasePlatformAdapter = _BasePlatformAdapter
        gw_base.SendResult = _SendResult
        gw_base.gateway_trust_env = lambda: False

        gw_event = types.ModuleType("gateway.platforms.event")
        gw_event.MessageEvent = type("MessageEvent", (), {"__init__": lambda self, **kw: self.__dict__.update(kw)})
        gw_event.MessageType = type("MessageType", (), {"TEXT": "text", "COMMAND": "command"})

        gw_helpers = types.ModuleType("gateway.platforms.helpers")
        gw_helpers.MessageDeduplicator = type("MessageDeduplicator", (), {"is_duplicate": lambda self, _id: False})
        gw_helpers.cancel_task = lambda _t: None

        for name, mod in [
            ("gateway", gw),
            ("gateway.config", gw_cfg),
            ("gateway.platforms", gw_platforms),
            ("gateway.platforms._shared", gw_shared),
            ("gateway.platforms.base", gw_base),
            ("gateway.platforms.event", gw_event),
            ("gateway.platforms.helpers", gw_helpers),
        ]:
            sys.modules[name] = mod

    pkg_name = "bbchat_hermes_testpkg"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(ROOT)]
        sys.modules[pkg_name] = pkg
    if f"{pkg_name}.adapter" in sys.modules:
        return sys.modules[f"{pkg_name}.adapter"]
    return _load_module(f"{pkg_name}.adapter", ROOT / "adapter.py")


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
    types_list = [b["type"] for b in doc["blocks"]]
    assert "quote" in types_list
    assert "code_block" in types_list
    assert "bullet_list" in types_list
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


def test_direct_vs_broadcast_mentions_stagger_and_room_updates() -> None:
    adapter = _load_adapter_module()

    assert adapter.is_direct_mention("Hey @ada!", "ada")
    assert adapter.is_direct_mention(
        "AST ping",
        "ada",
        {"blocks": [{"inlines": [{"type": "mention", "user_id": "u-ada"}]}]},
        "u-ada",
    )
    assert not adapter.is_direct_mention("@here status?", "ada")
    assert not adapter.is_direct_mention("@channel status?", "ada")
    assert not adapter.is_direct_mention("@everyone status?", "ada")
    assert adapter.is_mentioned("@here status?", "ada")
    assert adapter.is_mentioned("@everyone status?", "ada")
    assert not adapter.is_mentioned("Hey @alan", "ada")

    assert adapter.compute_stagger_delay_ms(is_direct=True, direct_mention=False) == 0
    assert adapter.compute_stagger_delay_ms(is_direct=False, direct_mention=True) == 0
    assert (
        adapter.compute_stagger_delay_ms(
            is_direct=False, direct_mention=False, recently_participated=True, rng=lambda: 0.0
        )
        == 1200
    )
    assert (
        adapter.compute_stagger_delay_ms(
            is_direct=False, direct_mention=False, recently_participated=True, rng=lambda: 1.0
        )
        == 3500
    )
    assert (
        adapter.compute_stagger_delay_ms(
            is_direct=False, direct_mention=False, recently_participated=False, rng=lambda: 0.5
        )
        == 6000
    )

    block = adapter.format_room_update_block(
        ["- Alan Turing (@alan): Already answered this."],
        ["Grace Hopper (@grace)"],
    )
    assert "[room activity while you waited]" in block
    assert "- Alan Turing (@alan): Already answered this." in block
    assert "[[REACT:👍]]" in block
    assert "[currently typing: Grace Hopper (@grace)]" in block


def test_async_typing_hold_in_flush_batch() -> None:
    adapter_mod = _load_adapter_module()
    from gateway.config import PlatformConfig

    async def _run() -> None:
        cfg = PlatformConfig(
            extra={
                "url": "http://localhost:8080",
                "token": "bbpat_test",
                "group_debounce_ms": "30",
                "typing_hold_max_ms": "220",
            }
        )
        orig_platform = adapter_mod.Platform
        try:
            orig_platform(adapter_mod.PLATFORM_NAME)
        except ValueError:
            adapter_mod.Platform = lambda name: name
        try:
            inst = adapter_mod.BotBrainChatAdapter(cfg)
        finally:
            adapter_mod.Platform = orig_platform
        inst._bot_user_id = "u-self"
        inst._typing_step_ms = 35
        dispatched: list[tuple[str, int]] = []
        typing_now = True

        async def fake_typers(_ch_id: str, _thr_id=None):
            return [{"user_id": "u-peer", "handle": "alan"}] if typing_now else []

        inst._get_active_typers = fake_typers  # type: ignore[method-assign]
        inst._spawn_serialized_dispatch = lambda b, items: dispatched.append((b, len(items)))  # type: ignore[method-assign]

        inst._pending_batches["ch-1"] = {
            "items": [{"channel_id": "ch-1", "thread_root_id": None, "msg_id": "m-1"}],
            "task": None,
            "first_at": time.monotonic(),
        }
        await inst._flush_batch("ch-1")
        assert dispatched == []
        await asyncio.sleep(0.05)
        assert dispatched == []

        typing_now = False
        await asyncio.sleep(0.08)
        assert dispatched == [("ch-1", 1)]

    asyncio.run(_run())


def test_bundled_skills_present() -> None:
    skill = ROOT / "skills" / "bbchat-hermes-skill" / "SKILL.md"
    assert skill.is_file()
    text = skill.read_text(encoding="utf-8")
    assert "name: bbchat-hermes-skill" in text
    assert "[[NO_REPLY]]" in text
    assert "bbchat_react" in text

    etiquette = ROOT / "skills" / "bbchat-etiquette" / "SKILL.md"
    assert etiquette.is_file()
    et_text = etiquette.read_text(encoding="utf-8")
    assert "bbchat-etiquette" in et_text


def test_client_id_and_installation_id_persistence() -> None:
    adapter_mod = _load_adapter_module()
    tools_mod = sys.modules["bbchat_hermes_testpkg.tools"]
    from gateway.config import PlatformConfig

    assert tools_mod.BBCHAT_CLIENT_ID == "bbchat-hermes/0.1.0"
    assert tools_mod.normalize_installation_id("  k7m9p2x4qr\n") == "K7M9P2X4QR"
    assert tools_mod.normalize_installation_id("short") is None
    assert tools_mod.normalize_installation_id("bad-id!") is None
    assert tools_mod.normalize_installation_id("A" * 17) is None

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        assert tools_mod.load_installation_id(state_dir=tmp_path) is None
        assert tools_mod.save_installation_id("k7m9p2x4qr", state_dir=tmp_path) == "K7M9P2X4QR"
        assert (tmp_path / ".bbchat-installation-id").read_text(encoding="utf-8").strip() == "K7M9P2X4QR"
        assert tools_mod.load_installation_id(state_dir=tmp_path) == "K7M9P2X4QR"
        assert tools_mod.load_installation_id(state_dir=tmp_path, env_override="abc12345") == "ABC12345"

    assert tools_mod.build_ws_hello_frame(tools_mod.BBCHAT_CLIENT_ID, None) == {
        "type": "hello",
        "client": "bbchat-hermes/0.1.0",
    }
    assert tools_mod.build_ws_hello_frame(tools_mod.BBCHAT_CLIENT_ID, "k7m9p2x4qr") == {
        "type": "hello",
        "client": "bbchat-hermes/0.1.0",
        "installation_id": "K7M9P2X4QR",
    }

    cfg = PlatformConfig(
        extra={
            "url": "http://localhost:8080",
            "token": "bbpat_test",
            "installation_id": "k7m9p2x4qr",
        }
    )
    orig_platform = adapter_mod.Platform
    try:
        orig_platform(adapter_mod.PLATFORM_NAME)
    except ValueError:
        adapter_mod.Platform = lambda name: name
    try:
        inst = adapter_mod.BotBrainChatAdapter(cfg)
    finally:
        adapter_mod.Platform = orig_platform
    hdrs = inst._headers()
    assert hdrs["X-BBChat-Client"] == "bbchat-hermes/0.1.0"
    assert hdrs["User-Agent"] == "bbchat-hermes/0.1.0"
    assert hdrs["X-BBChat-Installation-Id"] == "K7M9P2X4QR"
